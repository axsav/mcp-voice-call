"""The app rig shared by the test_app_* files: the whole server on fakes, reached as 127.0.0.1:8765."""
import json
import re
import time
import types

import pytest
from fakes import SILENCE, SPEECH, FakeStt, FakeTts, FakeVad
from fastapi.testclient import TestClient
from mvc_server.app import create_app
from mvc_server.config import Settings
from mvc_server.keys import KeyStore
from mvc_server.registry import CallRegistry
from starlette.websockets import WebSocketDisconnect

HOST = "127.0.0.1:8765"
BODY = {"caller": "box · test", "reason": "one design question"}
UTTERANCE = [SPEECH] * 30 + [SILENCE] * 45  # FakeStt hears "hello"


class Clock:
    """Monotonic time plus an offset the test moves forward."""
    def __init__(self): self.offset = 0.0
    def __call__(self): return time.monotonic() + self.offset


def build(tmp_path, settings=None, page_dir=None, **app_kwargs):
    settings = settings or Settings()
    clock, stt, tts = Clock(), FakeStt(), FakeTts()
    keys = KeyStore(tmp_path / "keys.json")
    keys.ensure_first_key(tmp_path / "client.key")
    key = (tmp_path / "client.key").read_text().strip()
    registry = CallRegistry(settings, clock)
    extra = dict(app_kwargs, **({} if page_dir is None else {"page_dir": page_dir}))
    app = create_app(settings, registry=registry, stt=stt, tts=tts, vad_factory=FakeVad, key_store=keys, clock=clock,
                     **extra)
    client = TestClient(app, base_url=f"http://{HOST}", headers={"Authorization": f"Bearer {key}"})
    return types.SimpleNamespace(app=app, c=client, key=key, keys=keys, stt=stt, tts=tts, clock=clock, registry=registry,
                                 settings=settings)


@pytest.fixture
def api(tmp_path):
    rig = build(tmp_path)
    with rig.c:
        yield rig


def err(r): return r.json()["error"]["type"]


def link(created: dict) -> types.SimpleNamespace:
    """The call id, join secret and open ticket from a create answer's URLs."""
    j = re.fullmatch(r"http://127\.0\.0\.1:8765/call/#([A-Za-z0-9_-]{22})\.([A-Za-z0-9_-]{43})", created["join_url"])
    o = re.fullmatch(r"http://127\.0\.0\.1:8765/call/#open\.([A-Za-z0-9_-]{22})\.([A-Za-z0-9_-]{43})",
                     created["open_url"])
    assert j and o and j[1] == o[1] == created["id"]
    return types.SimpleNamespace(id=j[1], secret=j[2], ticket=o[2])


def new_call(api, **body) -> types.SimpleNamespace:
    r = api.c.post("/v1/calls", json={**BODY, **body})
    assert r.status_code == 201, r.text
    return link(r.json())


def hello(ws, kind: str, token) -> dict:
    """Send the first message and return the server's first answer."""
    ws.send_json({"type": kind, ("ticket" if kind in ("open", "move") else "secret"): token})
    return ws.receive_json()


def dial(api, call_id: str, **kw):
    """The page's socket. TestClient sends sockets to ws://testserver unless the URL names the host."""
    return api.c.websocket_connect(f"ws://{HOST}/v1/calls/{call_id}/ws", **kw)


class Opened:
    """A test socket already connected: `with` closes it but does not connect again, as entering the session would."""
    def __init__(self, session): self._session = session
    def __getattr__(self, name): return getattr(self._session, name)
    def __enter__(self): return self
    def __exit__(self, *exc): return self._session.__exit__(*exc)


def joined(api, call, kind="join", token=None):
    """A socket that joined `call`, with its joined message read and the session's first state. Use it in `with`."""
    ws = Opened(dial(api, call.id).__enter__())
    try:
        m = hello(ws, kind, token if token is not None else call.secret)
        assert m["type"] == "joined", m
        state = ws.receive_json()
        assert state["type"] == "state"
    except BaseException:
        ws.__exit__(None, None, None)  # an open test socket would hold the client's exit
        raise
    return ws, m, state


def answer(api, ws, call) -> None:
    ws.send_json({"type": "answer"})
    assert api.c.get(f"/v1/calls/{call.id}?wait=5").json()["status"] == "active"


def until(ws, kind: str) -> dict:
    """Read until a JSON message of type `kind` and return it; audio and other messages are skipped."""
    while True:
        m = ws.receive()
        if m["type"] == "websocket.close":
            raise AssertionError(f"closed {m.get('code')} before a {kind} message")
        if m.get("text") is not None and (parsed := json.loads(m["text"]))["type"] == kind:
            return parsed


def drain_to_close(ws) -> tuple[list, int]:
    """Read until the server closes; returns (the JSON messages read, the close code)."""
    got = []
    try:
        while True:
            m = ws.receive()
            if m["type"] == "websocket.close":
                return got, m["code"]
            if m.get("text") is not None:
                got.append(json.loads(m["text"]))
    except WebSocketDisconnect as e:
        return got, e.code
