"""The server's HTTP face: the REST API for the agent's client, the call page, its socket, /health and /setup.

Every /v1 route needs the API key (Authorization: Bearer) except the page's socket, which needs a join credential
(phone_socket). Every request must name this server in its Host header (against DNS rebinding); no CORS headers are
sent. Nothing here logs a key, a secret, the text of a say or an utterance, the caller or the reason: only call ids,
statuses, sizes and timings.
"""
import asyncio
import hashlib
import importlib.metadata
import logging
import time
import unicodedata
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal, TypeVar

import httpx
from fastapi import FastAPI, Query, Request, WebSocket
from fastapi import Path as PathParam
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field, StrictInt, StrictStr
from starlette.exceptions import HTTPException

from mvc_server.call import (
    BlankText,
    Call,
    CallNotActive,
    LanguageNotSpeakable,
    SayRateLimited,
    TextTooLong,
    UnknownSetting,
)
from mvc_server.config import Settings, parse_public_url, split_bind
from mvc_server.credentials import new_call_id
from mvc_server.guard import FailureGate
from mvc_server.keys import KeyStore
from mvc_server.languages import PREVIEW_TEXT
from mvc_server.languages import speakable as speakable_languages
from mvc_server.phone_socket import Phones
from mvc_server.registry import CallRegistry, TooManyCalls
from mvc_server.setup_page import read_fingerprint
from mvc_server.setup_page import render as render_setup
from mvc_server.speech import Stt, Tts, Vad
from mvc_server.voices import VoiceCatalog

log = logging.getLogger(__name__)
T = TypeVar("T")

MAX_BODY_BYTES = 16 * 1024  # the largest valid body, a say of 1000 characters, is a few KB
HEALTH_CACHE_S = 5.0  # the speech services are probed at most this often, for GET /health and POST /v1/calls alike
PAGE_DIR = Path(__file__).parent / "page"
PAGE_HEADERS = {
    "content-security-policy": "default-src 'self'; frame-ancestors 'none'",
    "permissions-policy": "microphone=(self)",
    "referrer-policy": "no-referrer",
    "x-content-type-options": "nosniff",
    "cache-control": "no-store",
}
CONTENT_TYPES = {".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
                 ".ico": "image/x-icon", ".json": "application/json"}
CLOSE_BAD_HOST = 4400
_UNSAFE_CATEGORIES = {"Cc", "Cf", "Cs", "Zl", "Zp"}  # controls, invisible format characters, lone surrogates, breaks


# --- request bodies --------------------------------------------------------------

class CreateCall(BaseModel):
    caller: StrictStr = Field(min_length=1, max_length=80)
    reason: StrictStr | None = Field(default=None, max_length=200)
    languages: list[StrictStr] | None = Field(default=None, min_length=1, max_length=16)
    ring_timeout_s: Annotated[StrictInt, Field(ge=1)] | None = None
    quiet_timeout_s: Annotated[StrictInt, Field(ge=1)] | None = None
    owner_pid: Annotated[StrictInt, Field(ge=1, le=2**32)] | None = None


class AdoptSession(BaseModel):
    owner_pid: StrictInt = Field(ge=1, le=2**32)


SESSION_ID_PATTERN = r"^[A-Za-z0-9_-]{1,128}$"
SessionId = Annotated[str, PathParam(pattern=SESSION_ID_PATTERN)]  # a bad one is 400 and is never echoed


class BindSession(BaseModel):
    session_id: StrictStr = Field(pattern=SESSION_ID_PATTERN)


class Ack(BaseModel):
    through: StrictInt = Field(ge=0)


class Say(BaseModel):
    text: StrictStr
    wait: bool = True
    language: StrictStr | None = None


class SetSpeech(BaseModel):
    setting: StrictStr = Field(max_length=32)
    value: StrictStr = Field(max_length=32)


# --- errors: every one leaves as {"error": {"type", "message"}} -------------------

class CallNotFound(Exception): ...
class InvalidRequest(Exception): ...
class CallerGone(Exception):
    """The HTTP caller went away while waiting; the answer can no longer reach anyone."""
class VoiceUnavailable(Exception):
    """Listening or speaking is down: a user who answered could not hear the agent, or not be heard."""


_ERRORS: dict = {
    CallNotFound: (404, "call_not_found", "no such call"),
    TooManyCalls: (409, "call_in_progress", "another call is in progress"),
    CallNotActive: (409, "call_not_active", "the call is not active"),
    UnknownSetting: (400, "unknown_setting", "no such speech setting or value"),
    SayRateLimited: (429, "say_rate_limited", "too many says in the last minute"),
    BlankText: (400, "invalid_request_error", "text is blank"),
    TextTooLong: (400, "invalid_request_error", "text is over the say length limit"),
    InvalidRequest: (400, "invalid_request_error", None),
    LanguageNotSpeakable: (400, "invalid_request_error", None),
    CallerGone: (499, "caller_gone", "the caller went away"),  # never delivered: the connection is gone
    VoiceUnavailable: (503, "voice_unavailable", "a voice dependency is down"),
}


def _error(status: int, kind: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"type": kind, "message": message}}, status_code=status)


async def _on_domain_error(request: Request, exc: Exception) -> JSONResponse:
    status, kind, message = _ERRORS[next(c for c in type(exc).__mro__ if c in _ERRORS)]
    return _error(status, kind, message or str(exc))


async def _on_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    first = exc.errors()[0] if exc.errors() else {}
    where = ".".join(str(p) for p in first.get("loc", ()))
    return _error(400, "invalid_request_error", f"{where}: {first.get('msg', 'invalid request')}")


async def _on_http_error(request: Request, exc: HTTPException) -> JSONResponse:
    kind = {404: "not_found", 405: "method_not_allowed", 413: "request_too_large"}.get(exc.status_code)
    if kind is None:
        kind = "invalid_request_error" if exc.status_code < 500 else "server_error"
    return _error(exc.status_code, kind, str(exc.detail))


# --- middleware --------------------------------------------------------------------

class _PageHeaders:
    """The page's security headers on every HTTP response, the API's and the errors' included."""

    def __init__(self, app):
        self.app = app
        self._headers = [(k.encode(), v.encode()) for k, v in PAGE_HEADERS.items()]

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def with_headers(message):
            if message["type"] == "http.response.start":
                kept = [(k, v) for k, v in message.get("headers", []) if k.decode("latin-1").lower() not in PAGE_HEADERS]
                message = {**message, "headers": kept + self._headers}
            await send(message)

        await self.app(scope, receive, with_headers)


class _HostCheck:
    """Refuse a request whose Host is not this server (421; a socket is closed with 4400): a page from another site
    that re-points its own name at 127.0.0.1 still sends its own name."""

    def __init__(self, app, allowed: frozenset):
        self.app = app
        self._allowed = allowed

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        host = next((v for k, v in scope["headers"] if k == b"host"), b"").decode("latin-1").lower()
        if host in self._allowed:
            return await self.app(scope, receive, send)
        log.info("%s refused: the Host header does not name this server", scope.get("method", "WEBSOCKET"))
        if scope["type"] == "http":
            return await _error(421, "misdirected_request", "This server answers only to its own address.")(
                scope, receive, send)
        if (await receive())["type"] == "websocket.connect":
            await send({"type": "websocket.accept"})
            await send({"type": "websocket.close", "code": CLOSE_BAD_HOST})


class _KeyCheck:
    """Let a /v1 HTTP request through only with a valid key. Checked before routing, so a refused request never
    reaches a handler or the registry. The page's socket has its own credentials."""

    def __init__(self, app, keys: KeyStore, public_host: frozenset | None, gate: FailureGate):
        self.app = app
        self._keys = keys
        self._public_host = public_host
        self._gate = gate

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/v1/") or self._authorised(scope):
            return await self.app(scope, receive, send)
        log.info("%s refused: missing or invalid API key", scope["method"])
        if is_public_request(scope, self._public_host):  # a guess from the network: it waits, more the more there are
            self._gate.record_failure()
            await scope["app"].state.sleep(self._gate.delay_s())
        await _error(401, "invalid_api_key", "Missing or invalid API key.")(scope, receive, send)

    def _authorised(self, scope) -> bool:
        given = next((v for k, v in scope["headers"] if k == b"authorization"), b"")
        if not given.startswith(b"Bearer "):
            return False
        try:
            token = given[len(b"Bearer "):].decode("ascii")
        except UnicodeDecodeError:
            return False
        name = self._keys.identify(token)
        if name is not None:
            scope.setdefault("state", {})["key_name"] = name  # read as request.state.key_name
        return name is not None


class _BodyCap:
    """Refuse a request body over MAX_BODY_BYTES while it is read, whatever its Content-Length says."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        total = 0

        async def capped():
            nonlocal total
            message = await receive()
            total += len(message.get("body", b""))
            if total > MAX_BODY_BYTES:
                raise HTTPException(413, f"request body over {MAX_BODY_BYTES} bytes")
            return message

        await self.app(scope, capped, send)


def is_public_request(scope, public_hosts: frozenset | None) -> bool:
    """True when the request came in through the network address: its Host header is one of the public hosts
    (host:port, plus the bare host for port 443; compared without regard to case). The proxy forwards that Host; a
    local request carries the loopback one."""
    if not public_hosts:
        return False
    host = next((v for k, v in scope["headers"] if k == b"host"), b"").decode("latin-1").lower()
    return host in public_hosts


# --- speech service health -----------------------------------------------------------

class _DependencyHealth:
    """The speech services' health, probed at most once per HEALTH_CACHE_S and shared by GET /health and
    POST /v1/calls; readers that arrive while a probe runs wait for it instead of probing again."""

    def __init__(self, deps: dict, clock: Callable[[], float]):
        self._deps = deps
        self._clock = clock
        self._lock = asyncio.Lock()
        self._result: dict | None = None
        self._at = 0.0

    async def read(self) -> dict:
        async with self._lock:
            if self._result is None or self._clock() - self._at >= HEALTH_CACHE_S:
                probed = await asyncio.gather(*(_probe(dep) for dep in self._deps.values()))
                self._result, self._at = dict(zip(self._deps, probed)), self._clock()
            return self._result


async def _probe(dep: "Stt | Tts") -> dict:
    start = time.monotonic()
    up = await dep.healthy()
    return {"status": "up" if up else "down", "latency_ms": int((time.monotonic() - start) * 1000)}


def _all_up(deps: dict) -> bool:
    return all(d["status"] == "up" for d in deps.values())


# --- the app -----------------------------------------------------------------------------

def create_app(settings: Settings, *, registry: CallRegistry, stt: Stt, tts: Tts, vad_factory: Callable[[], Vad],
               key_store: KeyStore, clock: Callable[[], float] = time.monotonic, page_dir: Path = PAGE_DIR,
               sleep: Callable[[float], Awaitable] = asyncio.sleep,
               caddy_transport: "httpx.AsyncBaseTransport | None" = None) -> FastAPI:
    """`clock` (monotonic seconds) times the health cache, the page credentials, the socket budgets and the failure
    count; `sleep` is how a failed guess from the network waits (tests pass a fake); `caddy_transport` is how the setup
    page reaches the proxy (tests pass a fake)."""
    host, port = split_bind(settings.bind)
    url_host = f"127.0.0.1:{port}" if host in ("0.0.0.0", "::", "[::]") else f"{host}:{port}"
    hosts = [f"127.0.0.1:{port}", f"localhost:{port}", f"{host}:{port}"]
    public_origin = public_host = public_name = None
    if settings.public_url:
        public_origin, public_name, public_port = parse_public_url(settings.public_url)
        public_host = frozenset({f"{public_name}:{public_port}"})
        if public_port == 443:
            public_host = public_host | {public_name}
        hosts.extend(public_host)
    allowed_hosts = frozenset(h.lower() for h in hosts)
    allowed_origins = frozenset(o for o in (public_origin, f"http://127.0.0.1:{port}", f"http://localhost:{port}",
                                            f"http://{host}:{port}") if o)  # the last: a page served on MVC_BIND itself
    deps = _DependencyHealth({"stt": stt, "tts": tts}, clock)
    failures = FailureGate(clock)
    catalog = VoiceCatalog(tts, settings)
    version = _version()

    async def _watch_keys(interval: float = 1.0) -> None:
        """Pick up keys revoked by the mvc-keys command, and end the calls those keys made."""
        while True:
            await asyncio.sleep(interval)
            try:
                for name in key_store.reload_if_changed():
                    for call_id in registry.end_for_key(name, "key_revoked"):
                        log.info("call %s: ended (key %s revoked)", call_id, name, extra={"call_id": call_id})
            except Exception as e:  # noqa: BLE001 - the watcher must outlive one bad pass
                log.error("key reload failed: %s", type(e).__name__)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        reaper = asyncio.create_task(registry.run_reaper())
        watcher = asyncio.create_task(_watch_keys())
        try:
            yield
        finally:
            reaper.cancel()
            watcher.cancel()
            await phones.close_all()
            await asyncio.wait([reaper, watcher])

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    app.state.failures = failures
    app.state.sleep = sleep
    phones = app.state.phones = Phones(settings=settings, stt=stt, tts=tts, catalog=catalog, vad_factory=vad_factory, clock=clock,
                                       failures=failures, sleep=lambda s: app.state.sleep(s))
    app.add_middleware(_BodyCap)
    app.add_middleware(_KeyCheck, keys=key_store, public_host=public_host, gate=failures)
    app.add_middleware(_HostCheck, allowed=allowed_hosts)
    app.add_middleware(_PageHeaders)  # added last: the outermost layer
    for exc in _ERRORS:
        app.add_exception_handler(exc, _on_domain_error)
    app.add_exception_handler(RequestValidationError, _on_validation_error)
    app.add_exception_handler(HTTPException, _on_http_error)

    async def on_unexpected(request: Request, exc: Exception) -> JSONResponse:
        call_id = request.path_params.get("id")
        known = call_id is not None and registry.get(call_id) is not None  # anything else in the path is client text
        log.error("%s request failed: %s", request.method, type(exc).__name__, extra={"call_id": call_id} if known else {})
        return _error(500, "server_error", "internal error")

    app.add_exception_handler(Exception, on_unexpected)

    wait_s = Query(0.0, ge=0, le=settings.listen_wait_max_s)

    def find(id: str, request: Request) -> Call:
        """The call, if the presenting key made it; another key's call is as good as absent."""
        call = registry.get(id, request.state.key_name)
        if call is None:
            raise CallNotFound()
        return call

    @app.post("/v1/calls", status_code=201)
    async def create_call(body: CreateCall, request: Request):
        languages, ring, quiet = _checked(body, settings)
        if not _all_up(await deps.read()):  # a user who answered could not hear the agent, or not be heard
            log.warning("call refused: a voice dependency is down")
            raise VoiceUnavailable()
        await catalog.load()
        speakable = speakable_languages(languages, catalog.available() & PREVIEW_TEXT.keys())
        defaults = catalog.defaults()
        voices = {code: defaults.get(code, defaults.get("en", "af_heart")) for code in speakable}
        try:
            call = registry.create(new_call_id(), caller=body.caller, reason=body.reason, languages=languages,
                                   ring_timeout_s=ring, quiet_timeout_s=quiet, owner_pid=body.owner_pid,
                                   key_name=request.state.key_name, speakable=speakable, voices=voices)
        except TooManyCalls:
            log.info("call refused: another call is in progress")
            raise
        join, ticket = phones.add(call, ring)
        expires = datetime.now(timezone.utc) + timedelta(seconds=ring)
        log.info("call %s: created (ring %d s, quiet %d s, %d languages)", call.id, ring, quiet, len(languages),
                 extra={"call_id": call.id})
        origin = public_origin if is_public_request(request.scope, public_host) else f"http://{url_host}"
        # Both credentials ride in the fragment, which the browser never sends in a request line.
        return {"id": call.id, "status": call.status,
                "join_url": f"{origin}/call/#{call.id}.{join}",
                "open_url": f"{origin}/call/#open.{call.id}.{ticket}",
                "join_expires_at": expires.strftime("%Y-%m-%dT%H:%M:%SZ")}

    @app.get("/v1/calls/{id}")
    async def call_status(id: str, request: Request, known: str | None = Query(None, max_length=16),
                          wait: float = wait_s):
        call = find(id, request)
        # Without `known`, a wait holds only while the call rings: agents wait for the answer, and the end of a call
        # reaches them through listen.
        await call.wait_status(known if known is not None or wait == 0 else "ringing", wait)
        return {"id": call.id, "status": call.status, "ended_reason": call.ended_reason,
                "answered_at": _iso_utc(call.answered_wall_at)}

    @app.post("/v1/calls/{id}/say")
    async def say(id: str, body: Say, request: Request):
        call = find(id, request)
        try:
            r = await _unless_caller_leaves(request, call.say(body.text, body.wait, body.language))
        except CallerGone:
            log.info("call %s: the say's caller went away", id, extra={"call_id": id})
            raise
        return {"status": r.status, "spoken_text": r.spoken_text, "first_audio_ms": r.first_audio_ms,
                "reply_language": call.reply_language}

    @app.post("/v1/calls/{id}/speech")
    async def speech(id: str, body: SetSpeech, request: Request):
        call = find(id, request)
        call.agent_set_speech(body.setting, body.value)
        return {"speech": call.speech.as_dict()}

    @app.get("/v1/calls/{id}/listen")
    async def listen(id: str, request: Request, after: int = Query(0, ge=0), wait: float = wait_s,
                     background: int = Query(0, ge=0, le=1), fresh: int = Query(0, ge=0, le=1)):
        # background=1: a poll of a background listen; fresh=1 with it: the listen's first poll, the agent acting
        call = find(id, request)
        r = await call.listen(after, wait, background=bool(background), fresh=bool(fresh))
        if r.status == "utterance":
            items = [{"seq": u.seq, "text": u.text, "language": u.language, "duration_ms": u.duration_ms,
                      "stt_ms": u.stt_ms, "endpoint_ms": u.endpoint_ms,
                      "over_speech": u.over_speech} for u in r.items]
            return {"status": "utterance", "items": items, "dropped": r.dropped, "reply_language": call.reply_language}
        if r.status == "ended":
            return {"status": "ended", "reason": r.reason, "reply_language": call.reply_language}
        return {"status": "silence", "reply_language": call.reply_language}

    @app.delete("/v1/calls/{id}", status_code=204)
    async def end_call(id: str, request: Request, reason: Literal["hangup", "agent_gone"] = "hangup"):
        # agent_gone: the client is shutting down because its agent session closed
        call = find(id, request)
        if call.status != "ended":
            call.end(reason)
            log.info("call %s: ended by the agent (%s)", id, reason, extra={"call_id": id})
        return Response(status_code=204)

    @app.post("/v1/calls/{id}/heartbeat", status_code=204)
    async def heartbeat(id: str, request: Request):
        call = find(id, request)
        if call.status == "ended":
            raise CallNotFound()
        call.heartbeat()
        return Response(status_code=204)

    @app.post("/v1/calls/{id}/paused", status_code=204)
    async def paused(id: str, request: Request):
        call = find(id, request)
        if call.status == "ended":
            raise CallNotFound()
        call.pause()  # ignored unless the call is active
        return Response(status_code=204)

    @app.post("/v1/calls/{id}/session", status_code=204)
    async def bind_session(id: str, body: BindSession, request: Request):
        call = _live(find(id, request))
        if call.bind(body.session_id):
            log.info("call %s: session %s bound", id, _short(body.session_id), extra={"call_id": id})
        return Response(status_code=204)

    @app.post("/v1/calls/{id}/ack", status_code=204)
    async def ack(id: str, body: Ack, request: Request):
        _live(find(id, request)).ack(body.through)
        return Response(status_code=204)

    @app.get("/v1/sessions/{sid}/wake")
    async def wake(sid: SessionId, request: Request, wait: float = wait_s):
        call = _bound(registry, sid, request.state.key_name)
        r = await call.wait_wake(wait)
        if r.status != "wake":
            return {"status": r.status}
        log.info("call %s: session %s woke the session", call.id, _short(sid), extra={"call_id": call.id})
        return {"status": "wake", "items": [{"seq": u.seq, "text": u.text, "language": u.language,
                                             "before_escape": before,
                                             "over_speech": u.over_speech} for u, before in r.items]}

    @app.post("/v1/sessions/{sid}/escape", status_code=204)
    async def escape(sid: SessionId, request: Request):
        call = _bound(registry, sid, request.state.key_name)
        call.escape()
        log.info("call %s: session %s escaped", call.id, _short(sid), extra={"call_id": call.id})
        return Response(status_code=204)

    @app.post("/v1/sessions/{sid}/typed", status_code=204)
    async def typed(sid: SessionId, request: Request):
        _bound(registry, sid, request.state.key_name).typed()
        return Response(status_code=204)

    @app.post("/v1/sessions/{sid}/adopt", status_code=204)
    async def adopt(sid: SessionId, body: AdoptSession, request: Request):
        call = registry.for_owner(request.state.key_name, body.owner_pid)  # never logged: only the session hash is
        if call is None:
            raise CallNotFound()
        if call.bind(sid):
            log.info("call %s: session %s adopted", call.id, _short(sid), extra={"call_id": call.id})
        return Response(status_code=204)

    @app.websocket("/v1/calls/{id}/ws")
    async def page_socket(ws: WebSocket, id: str):
        origin = ws.headers.get("origin")
        # A page's own origin is the one it was served from; a missing Origin is a non-browser client, allowed only
        # on loopback.
        if origin not in allowed_origins and not (origin is None and not is_public_request(ws.scope, public_host)):
            log.info("WEBSOCKET refused: the Origin header does not name this server")
            await ws.accept()
            await ws.close(CLOSE_BAD_HOST)
            return
        await phones.serve(ws, id, public=is_public_request(ws.scope, public_host))

    @app.get("/health")
    async def health(request: Request):
        state = await deps.read()
        up = _all_up(state)
        if is_public_request(request.scope, public_host):  # the network learns only that the server is up
            return JSONResponse({"status": "healthy" if up else "unhealthy"}, status_code=200 if up else 503)
        body = {"status": "healthy" if up else "unhealthy", "deps": state, "version": version,
                "live_calls": registry.live()}
        return JSONResponse(body, status_code=200 if up else 503)

    @app.get("/setup")
    async def setup(request: Request):
        """How to trust the certificate authority on a device: for the server's own computer only."""
        if not settings.public_url or is_public_request(request.scope, public_host):
            raise HTTPException(404, "not found")
        fingerprint = await read_fingerprint(settings.caddy_url, caddy_transport)
        html = render_setup(public_name, settings.cert_port, fingerprint)
        return Response(html, media_type="text/html; charset=utf-8")

    # --- the call page: picked by name from the files found at start, never by the request path -------------------
    index = page_dir / "index.html"
    if not index.is_file():
        raise RuntimeError(f"the call page is missing: {index}")
    assets = {p.name: p for p in page_dir.iterdir() if p.is_file() and p.suffix in CONTENT_TYPES}

    @app.get("/call")
    async def page_redirect():
        return RedirectResponse("/call/", status_code=308)

    @app.get("/call/")
    async def page():
        return Response(index.read_bytes(), media_type="text/html; charset=utf-8")

    @app.get("/call/{name}")
    async def page_asset(name: str):
        path = assets.get(name)
        if path is None:
            raise HTTPException(404, "not found")
        return Response(path.read_bytes(), media_type=CONTENT_TYPES[path.suffix])

    return app


def _live(call: Call) -> Call:
    if call.status == "ended":
        raise CallNotFound()
    return call


def _bound(registry: CallRegistry, sid: str, key_name: str) -> Call:
    call = registry.for_session(sid, key_name)
    if call is None:
        raise CallNotFound()
    return call


def _short(session_id: str) -> str:
    """What logs say instead of a session id."""
    return hashlib.sha256(session_id.encode()).hexdigest()[:8]


def _checked(body: CreateCall, settings: Settings) -> tuple[tuple, int, int]:
    """What the model cannot express: display-safe text, the listening languages, the configured maximums."""
    if not body.caller.strip() or not _display_safe(body.caller):
        raise InvalidRequest("caller: 1 to 80 characters, not blank, no control or invisible characters")
    if body.reason is not None and not _display_safe(body.reason):
        raise InvalidRequest("reason: at most 200 characters, no control or invisible characters")
    languages = tuple(dict.fromkeys(body.languages)) if body.languages is not None else settings.listen_languages
    if not set(languages) <= set(settings.listen_languages):
        raise InvalidRequest(f"languages: a subset of {', '.join(settings.listen_languages)}")
    ring = settings.ring_timeout_default_s if body.ring_timeout_s is None else body.ring_timeout_s
    quiet = settings.quiet_timeout_default_s if body.quiet_timeout_s is None else body.quiet_timeout_s
    if ring > settings.ring_timeout_max_s:
        raise InvalidRequest(f"ring_timeout_s is over {settings.ring_timeout_max_s}")
    if quiet > settings.quiet_timeout_max_s:
        raise InvalidRequest(f"quiet_timeout_s is over {settings.quiet_timeout_max_s}")
    return languages, ring, quiet


def _display_safe(text: str) -> bool:
    """False when a character would not show as itself on the page: a control or format character (bidi overrides,
    invisible tags, zero-width joiners), a line or paragraph separator, or a lone surrogate."""
    return not any(unicodedata.category(ch) in _UNSAFE_CATEGORIES for ch in text)


async def _unless_caller_leaves(request: Request, work: Awaitable[T]) -> T:
    """Await `work`, cancelling it if the HTTP caller disconnects first (then CallerGone).

    Neither Starlette nor uvicorn cancels a handler whose client went away. Without this, a say(wait=true) whose
    caller gave up stays queued and is spoken later, and the caller's retry is spoken twice. A say the session
    has already taken is still spoken to the end (Call.say).
    """
    task = asyncio.ensure_future(work)
    gone = asyncio.ensure_future(_disconnected(request))
    try:
        await asyncio.wait({task, gone}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in (task, gone):
            if not t.done():
                t.cancel()
        await asyncio.wait({task, gone})
        if not gone.cancelled():
            gone.exception()  # read it: a receive that raised counts as the caller gone
    if task.cancelled():
        raise CallerGone()
    return task.result()


async def _disconnected(request: Request) -> None:
    """Returns once the client has gone away; FastAPI has already read the body."""
    while (await request.receive())["type"] != "http.disconnect":
        pass


def _iso_utc(epoch_s: "float | None") -> "str | None":
    if epoch_s is None:
        return None
    return datetime.fromtimestamp(epoch_s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _version() -> str:
    try:
        return importlib.metadata.version("mvc-server")
    except importlib.metadata.PackageNotFoundError:
        return "dev"
