"""The call page's socket, /v1/calls/{id}/ws: the join (spec section 7.1), the lines of a call, and the phone session.

No API key here: the page proves itself with the open ticket, the join secret, a move ticket or a resume secret in its
first message. A call has at most two lines: the holder's, which runs the phone session, and a waiting one, which hears
only take and hangup. A newer connection of the same page (or, before the answer, any join) stops the line it replaces
and closes its socket with 4409; a move makes the holder the waiting line and closes the earlier waiting line with 4409.
Every grant and line change happens under one lock. Logs carry the call id, kinds and outcomes; never a secret, a
ticket, a grant or the caller and reason.
"""
import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import segno
from fastapi import WebSocket
from starlette.websockets import WebSocketState

from mvc_server import budgets, session
from mvc_server.budgets import PendingSlots, SocketBudget
from mvc_server.call import Call
from mvc_server.config import Settings, parse_public_url
from mvc_server.credentials import MOVE_TICKET_TTL_S, CallCredentials
from mvc_server.guard import FailureGate
from mvc_server.session import MAX_CONTROL_CHARS, PhoneSession
from mvc_server.speech import Stt, Tts, Vad
from mvc_server.voices import VoiceCatalog

log = logging.getLogger(__name__)

JOIN_TIMEOUT_S = budgets.JOIN_TIMEOUT_S  # read at each socket, so tests can shorten it
MAX_HELLO_CHARS = 1024  # a first message is a type and one 43-character token
OLD_SOCKET_CLOSE_WAIT_S = 1.0  # a replaced page's socket is often dead: wait this long for its close, then go on
CLOSE_POLICY = 1008
CLOSE_TRY_LATER = 1013
CLOSE_REFUSED = 4401
CLOSE_TAKEN_OVER = 4409
_TOKEN_FIELD = {"open": "ticket", "join": "secret", "resume": "secret", "move": "ticket"}


class SocketPhone:
    """The session's Phone over a Starlette WebSocket.

    Sends go out one after another, each in its own task: a sender that is cancelled (an interrupted say) stops
    waiting, but the message it started still goes out whole and in order. `on_first` runs once, at the first message
    the page sends, before the session sees it.
    """

    def __init__(self, ws: WebSocket, call_id: str, on_first: Callable[[], None]):
        self._ws = ws
        self._ids = {"call_id": call_id}
        self._on_first: Callable[[], None] | None = on_first
        self._last: asyncio.Task | None = None
        self._tasks: set = set()

    async def receive(self) -> "bytes | str | None":
        try:
            message = await self._ws.receive()
        except RuntimeError:  # Starlette refuses a receive once the disconnect was seen
            return None
        if message["type"] == "websocket.disconnect":
            return None
        if self._on_first is not None:
            first, self._on_first = self._on_first, None
            first()
        if message.get("bytes") is not None:
            return message["bytes"]
        return message.get("text") or ""

    async def send_bytes(self, b: bytes) -> None:
        await asyncio.shield(self._then(lambda: self._ws.send_bytes(b)))

    async def send_json(self, m: dict) -> None:
        await asyncio.shield(self._then(lambda: self._ws.send_json(m)))

    def post(self, m: dict) -> None:
        """Queue a message behind every send already started, without waiting for it: a slow page holds up no one."""
        self._then(lambda: self._ws.send_json(m))

    async def close(self, code: int) -> None:
        """Close after every send already started; a socket that is gone or closed is left alone."""
        if WebSocketState.DISCONNECTED in (self._ws.client_state, self._ws.application_state):
            return
        try:
            await asyncio.shield(self._then(lambda: self._ws.close(code)))
        except Exception as e:  # noqa: BLE001 - the socket went away in between; there is nothing left to close
            log.debug("page socket close %d not sent: %s", code, type(e).__name__, extra=self._ids)

    def _then(self, make: Callable) -> asyncio.Task:
        before = self._last

        async def run():
            if before is not None:
                await asyncio.wait({before})
            await make()

        task = self._last = asyncio.create_task(run())
        self._tasks.add(task)
        task.add_done_callback(self._settled)
        return task

    def _settled(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled():
            task.exception()  # read here: a send whose sender was cancelled has nobody else to read it


@dataclass
class _Line:
    """One granted page connection of a call. Its task is the phone session while it holds the call, else the
    waiting loop; a role change swaps the task under the lock and the socket stays open."""
    phone: SocketPhone
    connection: int
    page: int
    budget: SocketBudget  # the socket's own, across role changes: swapping roles must not refill it
    voices: list
    task: "asyncio.Task | None" = None
    replaced: bool = False
    farewell: str = "taken_over"  # the error code the page gets when it is replaced
    closing: "asyncio.Task | None" = None  # the 4409 close, started by the connection that replaced this one


@dataclass
class _CallLink:
    call: Call
    credentials: CallCredentials
    line: "_Line | None" = None  # the holder's socket
    waiting: "_Line | None" = None  # the other page's socket, quiet
    # the page in each role, kept while its socket is away so that a resume brings it back to that role
    holder_page: "int | None" = None
    waiting_page: "int | None" = None

    def sync(self) -> None:
        """Bring the credentials up to the call's status. They are read only through present() and answered(), and
        this runs right before each of those, so they never act on a status the call has left."""
        if self.call.status != "ringing":
            self.credentials.stop_ringing()
        if self.call.status == "ended":
            self.credentials.end()


class Phones:
    """The page sockets of every call of this process. Use from the event loop."""

    def __init__(self, *, settings: Settings, stt: Stt, tts: Tts, vad_factory: Callable[[], Vad],
                 clock: Callable[[], float], failures: FailureGate, sleep: Callable[[float], Awaitable],
                 catalog: VoiceCatalog):
        self._failures = failures
        self._sleep = sleep
        self._settings = settings
        self._stt = stt
        self._tts = tts
        self._catalog = catalog
        self._vad_factory = vad_factory
        self._clock = clock
        self._links: dict[str, _CallLink] = {}
        self._connecting = asyncio.Lock()  # grants and line changes of all calls, one at a time
        self.slots = PendingSlots()
        self._public_origin = parse_public_url(settings.public_url)[0] if settings.public_url else None
        self._tasks: set = set()  # line changes (take, give, move ticket, a socket's release) waiting for the lock

    def add(self, call: Call, ring_timeout_s: int) -> tuple[str, str]:
        """Credentials for a new call; returns (join secret, open ticket)."""
        for id, link in list(self._links.items()):  # links of ended calls without a socket are no longer needed
            if link.call.status == "ended" and link.line is None and link.waiting is None:
                del self._links[id]
        credentials = CallCredentials(self._clock, ringing_until=self._clock() + ring_timeout_s)
        self._links[call.id] = _CallLink(call, credentials)
        return credentials.issue()

    async def close_all(self) -> None:
        tasks = [line.task for link in self._links.values() for line in (link.line, link.waiting)
                 if line is not None and line.task] + list(self._tasks)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.wait(tasks)

    # --- one socket ---------------------------------------------------------------

    async def _refuse_guess(self, ws: WebSocket, public: bool) -> None:
        """Answer a wrong secret (or an unknown call): from the network it counts against the whole server and waits."""
        if public:
            self._failures.record_failure()
            await self._sleep(self._failures.delay_s())
        await _refuse(ws, "bad_secret")

    async def serve(self, ws: WebSocket, id: str, public: bool = False) -> None:
        """`public`: the page came through the network address, so its failed guesses are counted and slowed."""
        await ws.accept()
        link = self._links.get(id)
        if link is None:  # the id is the client's own text: not logged
            await self._refuse_guess(ws, public)
            return
        ids = {"call_id": id}
        link.sync()
        if link.call.status == "ended":
            log.info("call %s: page socket refused, the call has ended", id, extra=ids)
            await _refuse(ws, "closed")
            return
        if not self.slots.try_take():
            log.warning("call %s: page socket refused, too many sockets waiting to join", id, extra=ids)
            await _refuse(ws, "busy", CLOSE_TRY_LATER)
            return
        held, line = True, None
        try:
            hello = await _read_hello(ws)
            if hello is None:
                log.info("call %s: page socket closed before a join", id, extra=ids)
                return
            kind, token = hello
            await self._catalog.load()
            refused = None
            async with self._connecting:
                link.sync()
                outcome = link.credentials.present(kind, token)
                self.slots.release()  # the join decision: a granted socket holds no slot
                held = False
                if isinstance(outcome, str):
                    log.info("call %s: page %s refused: %s", id, kind, outcome, extra=ids)
                    refused = outcome
                else:
                    connection, resume = outcome.connection, outcome.resume_secret
                    voices = self._catalog.offered(link.call.speakable)
                    line = _Line(SocketPhone(ws, id, lambda: link.credentials.confirmed(connection)), connection,
                                 outcome.page, SocketBudget(self._clock), voices)
                    role = await self._place(link, line, kind)
                    call = link.call
                    await line.phone.send_json({"type": "joined", "caller": call.caller, "reason": call.reason,
                                                "resume": resume, "voices": voices, "voice_by_language": dict(call.voices),
                                                "speech": call.speech.as_dict(), "answered": call.answered_at is not None,
                                                "can_move": self._public_origin is not None})
                    self._post_lines(link)
                    self._start(link, line, role)
            if refused is not None:  # outside the lock: a slow refusal must not hold up a right secret
                if refused == "bad_secret":
                    await self._refuse_guess(ws, public)
                else:
                    await _refuse(ws, refused)
                return
            log.info("call %s: page joined (%s) as %s", id, kind, role, extra=ids)
            while True:  # until the socket is done: a role change replaces the line's task and this waits on
                task = line.task
                await asyncio.wait({task})
                async with self._connecting:  # a replacement or role change in progress finishes first
                    if line.replaced:
                        break
                    if line.task is task:
                        self._drop(link, line)
                        break
            if line.replaced:  # the replacing connection closes this socket; returning first could close it 1000
                if line.closing is None:
                    await _send_off(line.phone, line.farewell)
                else:
                    await asyncio.wait({line.closing})
                return
            await line.phone.close(1000)
        finally:
            if held:
                self.slots.release()
            if line is not None:  # also when this handler was cancelled: the release still runs, under the lock
                self._spawn(self._release(link, line))

    async def _release(self, link: _CallLink, line: _Line) -> None:
        """The end of a granted socket, whichever way it ended: free its role (once) and stop its task."""
        async with self._connecting:
            self._drop(link, line)
            if line.task is not None and not line.task.done():
                line.task.cancel()  # its handler was cancelled: the session follows

    # --- the lines of a call (each under the lock) -------------------------------------

    async def _place(self, link: _CallLink, line: _Line, kind: str) -> str:
        """Put a granted connection in its role, retiring or demoting what was there; returns the role."""
        ids = {"call_id": link.call.id}
        if kind == "move":  # the new page holds; the holder waits; the earlier waiting page is closed for good
            held, gone = link.line, link.waiting
            if link.waiting_page is not None:
                link.credentials.forget(link.waiting_page)
            link.line, link.waiting = line, held
            link.holder_page, link.waiting_page = line.page, link.holder_page
            if gone is not None:
                await self._retire(gone, "moved")
                log.info("call %s: earlier waiting page closed %d", link.call.id, CLOSE_TAKEN_OVER, extra=ids)
            if held is not None:
                await _stop(held)
                self._start(link, held, "waiting")
            return "holder"
        if kind == "resume" and line.page == link.waiting_page:
            old, link.waiting = link.waiting, line
            role = "waiting"
        else:  # a join or open (before the answer, so no other page) or the holder's resume
            old, link.line = link.line, line
            link.holder_page, role = line.page, "holder"
        if old is not None:
            await self._retire(old)
            log.info("call %s: page taken over, older socket closed %d", link.call.id, CLOSE_TAKEN_OVER, extra=ids)
        return role

    def _start(self, link: _CallLink, line: _Line, role: str) -> None:
        """Start the line's task for its role: the phone session for the holder, the waiting loop otherwise."""
        if role == "holder":
            phone_session = PhoneSession(
                link.call, line.phone, vad=self._vad_factory(), stt=self._stt, tts=self._tts, settings=self._settings,
                voices=frozenset(v["id"] for v in line.voices), budget=line.budget,
                on_answer=lambda: _answer(link, line.connection), clock=self._clock,
                on_request=lambda kind: self._request(link, line, kind))
            line.task = asyncio.create_task(phone_session.run())
        else:
            line.task = asyncio.create_task(self._wait_quietly(link, line))
        line.task.add_done_callback(lambda t: _session_over(t, link.call.id))

    async def _swap(self, link: _CallLink, taker: _Line) -> None:
        """`taker`, the waiting line, holds the call; the holder's line, if it is attached, waits."""
        held = link.line
        await _stop(taker)
        if held is not None:
            await _stop(held)
        link.line, link.waiting = taker, held
        link.holder_page, link.waiting_page = taker.page, link.holder_page
        self._post_lines(link)
        self._start(link, taker, "holder")
        if held is not None:
            self._start(link, held, "waiting")

    def _drop(self, link: _CallLink, line: _Line) -> None:
        """The line's socket is done: free its role, and tell the other page it is alone."""
        link.credentials.dropped(line.connection)
        if link.line is line:
            link.line, role = None, "holding"
        elif link.waiting is line:
            link.waiting, role = None, "waiting"
        else:
            return
        if link.call.status != "ended" and link.waiting_page is not None:
            log.info("call %s: the %s page left", link.call.id, role, extra={"call_id": link.call.id})
            self._post_lines(link)

    @staticmethod
    def _post_lines(link: _CallLink) -> None:
        """Tell each attached page its role and whether the other page is there; a call that never moved says nothing.
        The holder also gets the call's speech choices and voices: a page that takes the call back missed changes made meanwhile."""
        if link.waiting_page is None:
            return
        if link.line is not None:
            link.line.phone.post({"type": "line", "role": "holder", "peer": link.waiting is not None,
                                  "speech": link.call.speech.as_dict(), "voice_by_language": dict(link.call.voices)})
        if link.waiting is not None:
            link.waiting.phone.post({"type": "line", "role": "waiting", "peer": link.line is not None})

    async def _retire(self, old: _Line, farewell: str = "taken_over") -> None:
        """Stop the line of a replaced connection, then tell its page and close its socket with 4409."""
        old.replaced, old.farewell = True, farewell
        await _stop(old)
        old.closing = asyncio.create_task(_send_off(old.phone, farewell))
        await asyncio.wait({old.closing}, timeout=OLD_SOCKET_CLOSE_WAIT_S)

    # --- what a page asks of its line -------------------------------------------------

    def _request(self, link: _CallLink, line: _Line, kind: str) -> None:
        """A line request from a page; run in its own task, as it may stop the very session that read it."""
        if kind == "take":
            self._spawn(self._take(link, line))
        elif kind == "give":
            self._spawn(self._give(link, line))
        elif kind == "move_ticket":
            self._spawn(self._offer_move(link, line))

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._spawned_over)

    def _spawned_over(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("line change failed: %s", type(task.exception()).__name__)

    async def _take(self, link: _CallLink, line: _Line) -> None:
        async with self._connecting:
            if link.waiting is line and not line.replaced and link.call.status == "active":
                await self._swap(link, line)
                log.info("call %s: the waiting page took the call", link.call.id, extra={"call_id": link.call.id})

    async def _give(self, link: _CallLink, line: _Line) -> None:
        async with self._connecting:
            if link.line is line and link.waiting is not None and link.call.status == "active":
                await self._swap(link, link.waiting)
                log.info("call %s: the holder gave the call to the waiting page", link.call.id,
                         extra={"call_id": link.call.id})

    async def _offer_move(self, link: _CallLink, line: _Line) -> None:
        """A move ticket for the holder, as a link on the public URL and its QR code; only for an answered call."""
        async with self._connecting:
            if link.line is not line:
                return
            if self._public_origin is None or link.call.status != "active":
                line.phone.post({"type": "notice", "code": "move_unavailable"})
                return
            ticket = link.credentials.issue_move()
        log.info("call %s: move ticket issued", link.call.id, extra={"call_id": link.call.id})
        url = f"{self._public_origin}/call/#move.{link.call.id}.{ticket}"
        line.phone.post({"type": "move_ticket", "url": url, "qr": qr_rows(url), "expires_s": int(MOVE_TICKET_TTL_S)})

    async def _wait_quietly(self, link: _CallLink, line: _Line) -> None:
        """The waiting line's task: it hears only take and hangup, gets the pings, and closes with the call."""
        call = link.call
        if call.status == "active":  # a page that reloads into the wait must show an answered call, not a ringing one
            with contextlib.suppress(Exception):
                await line.phone.send_json({"type": "state", "state": "listening"})
        tasks = {asyncio.create_task(self._read_waiting(link, line)), asyncio.create_task(_until_ended(call)),
                 asyncio.create_task(_ping(line.phone))}
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if call.status == "ended":
                with contextlib.suppress(Exception):
                    await line.phone.send_json({"type": "state", "state": "ended", "reason": call.ended_reason})
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _read_waiting(self, link: _CallLink, line: _Line) -> None:
        while True:
            msg = await line.phone.receive()
            if msg is None:
                return
            if isinstance(msg, bytes):  # audio still on its way from before the switch: charged, never heard
                verdict = line.budget.audio(len(msg))
            else:
                verdict = line.budget.text(len(msg.encode("utf-8", "replace")))
            if verdict == "close":
                log.warning("call %s: closing the waiting socket, over budget", link.call.id,
                            extra={"call_id": link.call.id})
                await line.phone.close(CLOSE_POLICY)
                return
            kind = _control_type(msg) if isinstance(msg, str) else None
            if kind == "hangup":
                link.call.end("user_left")
            elif kind == "take":
                self._request(link, line, "take")


async def _stop(line: _Line) -> None:
    """Stop the line's task and wait for it; the socket stays open."""
    if line.task is not None and not line.task.done():
        line.task.cancel()
        await asyncio.wait({line.task})


async def _until_ended(call: Call) -> None:
    while call.status != "ended":
        await call.wait_status(call.status, 3600)


async def _ping(phone: SocketPhone) -> None:
    """The phone session's ping, for the waiting line; a failed send ends it, as the socket is gone."""
    while True:
        await asyncio.sleep(session.PING_EVERY_S)
        await phone.send_json({"type": "ping"})


def _control_type(text: str) -> "str | None":
    if len(text) > MAX_CONTROL_CHARS:
        return None
    try:
        m = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return m.get("type") if isinstance(m, dict) else None


def qr_rows(text: str) -> list[str]:
    """The QR code of `text` as rows of "0" (light) and "1" (dark), without the quiet zone."""
    qr = segno.make(text, error="m", micro=False)
    return ["".join("1" if dark else "0" for dark in row) for row in qr.matrix_iter(scale=1, border=0)]


def _answer(link: _CallLink, connection: int) -> bool:
    """The session's on_answer: only the call's current line may answer, and then the join is final."""
    link.sync()
    if not link.credentials.answered(connection):
        return False
    link.credentials.stop_ringing()
    return True


async def _read_hello(ws: WebSocket) -> "tuple[str, object] | None":
    """The first message: (kind, token). None when the page left, or after closing a socket that sent no join."""
    try:
        message = await asyncio.wait_for(ws.receive(), JOIN_TIMEOUT_S)
    except asyncio.TimeoutError:
        await _close(ws, CLOSE_POLICY)
        return None
    if message["type"] == "websocket.disconnect":
        return None
    hello = _parse_hello(message.get("text"))
    if hello is None:
        await _close(ws, CLOSE_POLICY)
    return hello


def _parse_hello(text) -> "tuple[str, object] | None":
    """{"type": "open" | "move", "ticket": …} or {"type": "join" | "resume", "secret": …}. The token is passed on as sent:
    the credentials count anything but a string as a failed attempt."""
    if not isinstance(text, str) or len(text) > MAX_HELLO_CHARS:
        return None
    try:
        m = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(m, dict) or m.get("type") not in _TOKEN_FIELD:
        return None
    return m["type"], m.get(_TOKEN_FIELD[m["type"]])


async def _refuse(ws: WebSocket, code: str, close: int = CLOSE_REFUSED) -> None:
    with contextlib.suppress(Exception):  # the page may already be gone
        await ws.send_json({"type": "error", "code": code})
    await _close(ws, close)


async def _close(ws: WebSocket, code: int) -> None:
    with contextlib.suppress(Exception):
        await ws.close(code)


async def _send_off(phone: SocketPhone, code: str) -> None:
    """A replaced page: taken_over (a newer connection of the call) or moved (a third page took it)."""
    with contextlib.suppress(Exception):
        await phone.send_json({"type": "error", "code": code})
    await phone.close(CLOSE_TAKEN_OVER)


def _session_over(task: asyncio.Task, id: str) -> None:
    if not task.cancelled() and task.exception() is not None:
        log.error("call %s: page line failed: %s", id, type(task.exception()).__name__, extra={"call_id": id})
