import io
import json
import threading
import time

import pytest
from mcp_voice_call.__main__ import json_logger
from mcp_voice_call.api import ServerClient
from mcp_voice_call.calls import CallDesk
from mcp_voice_call.server import serve

from tests.conftest import ID, JOIN_SECRET, JOIN_URL, KEY, OPEN_URL, TICKET, page_urls

WAIT_S = 10  # the longest the scripted client waits for the server's answers


class _Out:
    """A binary stdout that counts the lines written to it."""

    def __init__(self):
        self._buf = io.BytesIO()
        self._lock = threading.Lock()

    def write(self, data):
        with self._lock:
            return self._buf.write(data)

    def flush(self):
        pass

    def getvalue(self):
        with self._lock:
            return self._buf.getvalue()

    def lines(self):
        return self.getvalue().count(b"\n")


class _Stdin:
    """Hands out the requests one line at a time, then reports EOF once every request has been answered."""

    def __init__(self, requests, out):
        self._lines = [json.dumps(r, ensure_ascii=False).encode("utf-8") + b"\n" for r in requests]
        self._expected = sum(1 for r in requests if "id" in r)
        self._out = out

    def readline(self, limit=-1):
        if self._lines:
            return self._lines.pop(0)
        deadline = time.monotonic() + WAIT_S
        while self._out.lines() < self._expected and time.monotonic() < deadline:
            time.sleep(0.01)
        return b""


def _call(name, arguments, n):
    return {"jsonrpc": "2.0", "id": n, "method": "tools/call", "params": {"name": name, "arguments": arguments}}


@pytest.fixture
def run_call(http):
    def run(*, opening, heard):
        http.reply("POST", "/v1/calls", 201, {"id": ID, "status": "ringing", "join_url": page_urls(http.url)[0],
                                        "open_url": page_urls(http.url)[1]})
        http.reply("GET", f"/v1/calls/{ID}", 200, {"id": ID, "status": "active"})
        http.reply("POST", f"/v1/calls/{ID}/say", 200, {"status": "spoken", "spoken_text": opening, "first_audio_ms": 90})
        http.reply("GET", f"/v1/calls/{ID}/listen", 200, {"status": "utterance", "dropped": 0, "items": [
            {"seq": 1, "text": heard, "language": "sr", "duration_ms": 900, "stt_ms": 200, "endpoint_ms": 500}]})
        http.reply("DELETE", f"/v1/calls/{ID}", 204)
        requests = [
            {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            _call("call_user", {"caller": "cp", "opening": opening, "reason": "a reason"}, 1),
            _call("listen", {"wait_s": 5}, 2),
            _call("hang_up", {}, 3),
        ]
        out, err = _Out(), io.StringIO()
        log = json_logger(err)
        desk = CallDesk(ServerClient(http.url, KEY), opener=lambda url: True, log=log)
        assert serve(_Stdin(requests, out), out, desk, version="test", log=log) == 0
        return out.getvalue().decode("utf-8"), err.getvalue(), http

    return run


def test_no_secret_in_logs_or_errors(run_call):
    out, err, gw = run_call(opening="Hello from the plan.", heard="tajna rečenica")
    # the call really happened: the link reached the agent, what was heard reached the agent
    assert '"page": "opened"' in out.replace('\\"', '"') and "tajna rečenica" in out
    for secret in (KEY, JOIN_SECRET, TICKET, JOIN_URL, OPEN_URL):
        assert secret not in out + err
    assert "Hello from the plan." not in err and "tajna rečenica" not in err
    assert "a reason" not in err
    assert gw.requests and all(r.headers["Authorization"] == "Bearer " + KEY for r in gw.requests)
    assert all(KEY not in r.path and KEY not in r.body.decode() for r in gw.requests)


def test_every_stderr_line_is_json_with_ts_level_and_event(run_call):
    _, err, _ = run_call(opening="Hello from the plan.", heard="tajna rečenica")
    lines = err.splitlines()
    assert lines, "a whole call must log something"
    for line in lines:
        entry = json.loads(line)
        assert {"ts", "level", "event", "service"} <= entry.keys()
    assert {json.loads(line)["event"] for line in lines} >= {"call.created", "call.ended"}
