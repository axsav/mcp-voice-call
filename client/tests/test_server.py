import contextlib
import json
import re
import socket
import threading

import pytest
from mcp_voice_call.calls import CallDesk, ToolInputError
from mcp_voice_call.server import (
    MAX_LINE_BYTES,
    MAX_QUEUED_CALLS,
    MODERN,
    SUPPORTED_PROTOCOLS,
    TASKS_EXT,
    UNPOLLED_S,
    serve,
)
from mcp_voice_call.tasks import TaskStore
from mcp_voice_call.texts import INSTRUCTIONS, INSTRUCTIONS_BACKGROUND, PROMPTS, TOOLS_BACKGROUND

from tests.fakes import FakeClock, ScriptedServer

WAIT_S = 3  # the longest any test waits for one message; nothing in this file should come close
TOOL_NAMES = ["call_user", "say", "listen", "hang_up", "set_speech"]


class StubDesk:
    """Records the operations it is asked for. An operation named in `gates` blocks until its gate is set."""

    def __init__(self):
        self.calls = []
        self.timeline = []
        self.cancelled = 0
        self.closed = 0
        self.gates = {}
        self.started = {name: threading.Event() for name in TOOL_NAMES}
        self.raises = {}
        self.call_user_result = {"call": "ringing", "seconds_left": 120, "page": "opened"}
        self.say_result = {"heard": None, "language": None, "interrupted": False, "call": "active"}
        self.listen_result = {"heard": None, "language": None, "interrupted": False, "call": "active"}
        self.hang_up_result = {"call": "ended"}
        self.set_speech_result = {"call": "active", "speech": {"speed": "fast", "pace": "normal", "listening": "accurate"}}
        self.background_result = {"call": "active", "heard": "hi", "language": "en"}
        self.background_gate = None  # when set, listen_background waits for it or for the cancel
        self.background_cancels = []
        self.commits = 0
        self.commit_raises = None
        self.ignore_cancel = False  # the body keeps running after a cancel until the gate opens
        self.background_mode = False  # set by the server when it starts a task listen

    def listen_background(self, cancel):
        self.background_cancels.append(cancel)
        if self.background_gate is not None:
            while not (self.background_gate.is_set() or (cancel.is_set() and not self.ignore_cancel)):
                cancel.wait(0.01)
        return dict(self.background_result), self._commit

    def _commit(self):
        self.commits += 1
        if self.commit_raises is not None:
            raise self.commit_raises

    def block(self, name):
        gate = self.gates[name] = threading.Event()
        return gate

    def _run(self, name, kwargs):
        self.calls.append((name, kwargs))
        self.timeline.append(("start", name))
        self.started[name].set()
        try:
            gate = self.gates.get(name)
            if gate is not None:
                assert gate.wait(WAIT_S), f"{name} was never released"
            if name in self.raises:
                raise self.raises[name]
            return dict(getattr(self, f"{name}_result"))
        finally:
            self.timeline.append(("end", name))

    def call_user(self, **kwargs):
        return self._run("call_user", kwargs)

    def say(self, **kwargs):
        return self._run("say", kwargs)

    def listen(self, **kwargs):
        return self._run("listen", kwargs)

    def hang_up(self, **kwargs):
        return self._run("hang_up", kwargs)

    def set_speech(self, **kwargs):
        return self._run("set_speech", kwargs)

    def cancel(self):
        self.cancelled += 1

    def close(self):
        self.closed += 1

    def release_all(self):
        for gate in self.gates.values():
            gate.set()
        if self.background_gate is not None:
            self.background_gate.set()


class Client:
    """The client side of a socket pair: sends lines to serve() and collects every line serve() writes."""

    def __init__(self, sock):
        self._sock = sock
        self._reader = sock.makefile("rb")
        self.raw = []  # every line written by the server, as bytes
        self.messages = []
        self._seen = threading.Condition()
        self._next_id = 1000
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()

    def _read(self):
        for line in self._reader:
            with self._seen:
                self.raw.append(line)
                try:
                    self.messages.append(json.loads(line))
                except ValueError:
                    self.messages.append(None)
                self._seen.notify_all()

    def send_raw(self, data: bytes):
        self._sock.sendall(data)

    def send(self, message):
        self.send_raw(json.dumps(message).encode("utf-8") + b"\n")

    def start(self, method, params=None, *, id=None):
        """Sends a request and returns its id without waiting for the response."""
        if id is None:
            self._next_id += 1
            id = self._next_id
        message = {"jsonrpc": "2.0", "id": id, "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)
        return id

    def response(self, id, timeout=WAIT_S):
        with self._seen:
            ok = self._seen.wait_for(lambda: self._find(id) is not None, timeout)
            assert ok, f"no response to {id!r}"
            return self._find(id)

    def _find(self, id):
        return next((m for m in self.messages if isinstance(m, dict) and "id" in m and m["id"] == id
                     and ("result" in m or "error" in m)), None)

    def request(self, method, params=None, *, id=None):
        return self.response(self.start(method, params, id=id))

    def notify(self, method, params=None):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)

    def sync(self):
        """Every message sent before this has been read by the server: a ping behind it was answered."""
        assert self.request("ping")["result"] == {}

    def call(self, name, arguments=None, *, id=None):
        params = {"name": name}
        if arguments is not None:
            params["arguments"] = arguments
        return self.request("tools/call", params, id=id)

    def ids_answered(self):
        with self._seen:
            return [m.get("id") for m in self.messages if isinstance(m, dict)]

    def close_input(self):
        self._sock.shutdown(socket.SHUT_WR)

    def join(self):
        self._thread.join(WAIT_S)
        self._reader.close()


class Served:
    def __init__(self, desk, log, tasks=None):
        self._server, client_sock = socket.socketpair()
        self._stdin = self._server.makefile("rb")
        self._stdout = self._server.makefile("wb")
        self.exit_code = None
        self.done = threading.Event()
        self.client = Client(client_sock)
        self._client_sock = client_sock
        self._thread = threading.Thread(target=self._run, args=(desk, log, tasks), daemon=True)
        self._thread.start()

    def _run(self, desk, log, tasks):
        try:
            self.exit_code = serve(self._stdin, self._stdout, desk, version="9.9.9", log=log, tasks=tasks)
        finally:
            self.done.set()

    def finish(self):
        """Ends the input, waits for serve() to return and closes everything."""
        try:
            self.client.close_input()
        except OSError:
            pass
        assert self.done.wait(WAIT_S), "serve() did not return after EOF"
        self._thread.join(WAIT_S)
        self._stdout.close()
        self._stdin.close()
        with contextlib.suppress(OSError):
            self._server.shutdown(socket.SHUT_RDWR)
        self._server.close()
        self.client.join()
        self._client_sock.close()


@pytest.fixture
def desk():
    stub = StubDesk()
    yield stub
    stub.release_all()


@pytest.fixture
def log():
    return []


@pytest.fixture
def task_clock():
    """The task store's clock: it decides when a task the host stopped polling gives way."""
    return FakeClock()


@pytest.fixture
def served(desk, log, task_clock):
    s = Served(desk, log.append, TaskStore(clock=task_clock))
    yield s
    desk.release_all()
    s.finish()


@pytest.fixture
def io(served):
    return served.client


def _text(response):
    content = response["result"]["content"]
    assert len(content) == 1 and content[0]["type"] == "text"
    return content[0]["text"]


# --- lifecycle --------------------------------------------------------------------------------------------------------

def test_initialize_then_tools_list(io):
    r = io.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                  "clientInfo": {"name": "t", "version": "0"}})
    assert r["jsonrpc"] == "2.0"
    assert r["result"] == {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}, "prompts": {}},
                           "serverInfo": {"name": "mcp-voice-call", "version": "9.9.9"}, "instructions": INSTRUCTIONS}
    io.notify("notifications/initialized")
    assert [t["name"] for t in io.request("tools/list")["result"]["tools"]] == TOOL_NAMES


@pytest.mark.parametrize("version", SUPPORTED_PROTOCOLS)
def test_a_supported_protocol_version_is_echoed(io, version):
    assert io.request("initialize", {"protocolVersion": version})["result"]["protocolVersion"] == version


def test_unknown_protocol_version_gets_our_newest(io):
    r = io.request("initialize", {"protocolVersion": "2099-01-01", "capabilities": {}})
    assert r["result"]["protocolVersion"] == "2025-06-18" == SUPPORTED_PROTOCOLS[0]
    assert io.request("initialize")["result"]["protocolVersion"] == "2025-06-18"


def test_a_request_before_initialize_is_answered(io):
    assert [t["name"] for t in io.request("tools/list")["result"]["tools"]] == TOOL_NAMES


def test_tools_list_carries_the_schemas(io):
    tools = io.request("tools/list")["result"]["tools"]
    assert all(set(t) == {"name", "description", "inputSchema"} for t in tools)


def test_ping(io):
    r = io.request("ping")
    assert r == {"jsonrpc": "2.0", "id": r["id"], "result": {}}


# --- tool calls -------------------------------------------------------------------------------------------------------

def test_tools_call_returns_the_desk_result_as_json_text(io, desk):
    desk.say_result = {"heard": "ok", "language": "en", "interrupted": False, "call": "active"}
    r = io.call("say", {"text": "Hi."})
    assert r["result"] == {"content": [{"type": "text", "text": json.dumps(desk.say_result)}], "isError": False}
    assert desk.calls == [("say", {"text": "Hi.", "listen_s": 30})]


def test_serbian_letters_reach_the_model_unescaped(io, desk, served):
    desk.listen_result = {"heard": "da, slušam", "language": "sr", "interrupted": False, "call": "active"}
    r = io.call("listen", {"wait_s": 5})
    text = _text(r)
    assert "da, slušam" in text and "\\u" not in text
    assert json.loads(text) == desk.listen_result
    line = next(raw for raw, m in zip(io.raw, io.messages) if m and m.get("id") == r["id"])
    assert "da, slušam".encode() in line


def test_missing_optional_arguments_get_the_schema_defaults(io, desk):
    io.call("call_user", {"caller": "cp", "opening": "Hello."})
    io.call("listen", {})
    io.call("hang_up", {})
    io.call("say", {"text": "Bye.", "listen_s": 0})
    assert desk.calls == [("call_user", {"caller": "cp", "opening": "Hello.", "ring_timeout_s": 120}),
                          ("listen", {"wait_s": 30}), ("hang_up", {}), ("say", {"text": "Bye.", "listen_s": 0})]


def test_given_arguments_are_passed_as_they_are(io, desk):
    args = {"caller": "cp", "opening": "Hello.", "reason": "Gate is green", "ring_timeout_s": 60}
    io.call("call_user", args)
    assert desk.calls == [("call_user", args)]


def test_tools_call_without_arguments_means_none(io, desk):
    r = io.call("listen")
    assert r["result"]["isError"] is False
    assert desk.calls == [("listen", {"wait_s": 30})]


def test_arguments_that_are_not_an_object_are_a_tool_error(io, desk):
    r = io.call("listen", [30])
    assert r["result"]["isError"] is True and "arguments" in _text(r)
    assert desk.calls == []


def test_bad_arguments_are_a_tool_error(io, desk):
    desk.raises["say"] = ToolInputError("text must be 1 to 1000 characters")
    r = io.call("say", {"text": ""})
    assert r["result"] == {"content": [{"type": "text", "text": "text must be 1 to 1000 characters"}], "isError": True}


def test_unknown_argument_is_a_tool_error(io, desk):
    r = io.call("say", {"text": "Hi.", "voice": "x"})
    assert r["result"]["isError"] is True and "voice" in _text(r)
    assert desk.calls == []


def test_unknown_argument_names_are_capped(io, desk):
    r = io.call("listen", {f"{'x' * 60}{n}": n for n in range(8)})
    text = _text(r)
    assert r["result"]["isError"] is True
    assert text.startswith("unknown argument: ") and text.endswith(" and 3 more")
    assert text.count("x" * 40) == 5 and "x" * 41 not in text
    assert desk.calls == []


def test_null_for_an_optional_argument_means_not_given(io, desk):
    io.call("say", {"text": "Hi.", "listen_s": None})
    io.call("listen", {"wait_s": None})
    io.call("call_user", {"caller": "cp", "opening": "Hello.", "reason": None, "ring_timeout_s": None})
    io.call("hang_up", {"farewell": None})
    assert desk.calls == [("say", {"text": "Hi.", "listen_s": 30}), ("listen", {"wait_s": 30}),
                          ("call_user", {"caller": "cp", "opening": "Hello.", "ring_timeout_s": 120}),
                          ("hang_up", {})]


def test_missing_required_argument_is_a_tool_error(io, desk):
    r = io.call("say", {"listen_s": 5})
    assert r["result"]["isError"] is True and "text" in _text(r)
    r = io.call("call_user", {"caller": "cp"})
    assert r["result"]["isError"] is True and "opening" in _text(r)
    assert desk.calls == []


def test_unknown_tool(io, desk):
    r = io.call("send_sms", {})
    assert r["error"]["code"] == -32602 and "result" not in r
    r = io.request("tools/call", {"arguments": {}})  # no name at all
    assert r["error"]["code"] == -32602
    r = io.request("tools/call", ["say"])
    assert r["error"]["code"] == -32602
    assert desk.calls == []


def test_desk_exception_is_an_internal_error_without_details(io, desk, log):
    desk.raises["listen"] = RuntimeError("boom https://x.example/j#k")
    r = io.call("listen", {})
    assert r["result"] == {"content": [{"type": "text", "text": "internal error"}], "isError": True}
    assert not any(b"boom" in line for line in io.raw)
    assert "boom" not in json.dumps(log)
    assert io.call("hang_up")["result"]["isError"] is False  # the server goes on


# --- protocol errors --------------------------------------------------------------------------------------------------

def test_unknown_method(io):
    r = io.request("resources/list")
    assert r["error"]["code"] == -32601 and "result" not in r


def test_invalid_json_line(io):
    io.send_raw(b'{"jsonrpc": "2.0", "id": 1, "method": \n')
    io.sync()
    errors = [m for m in io.messages if m and "error" in m]
    assert len(errors) == 1
    assert errors[0]["error"]["code"] == -32700 and errors[0]["id"] is None and errors[0]["jsonrpc"] == "2.0"


def test_invalid_utf8_is_a_parse_error(io):
    io.send_raw(b'{"jsonrpc": "2.0", "id": 1, "method": "ping\xff"}\n')
    io.sync()
    errors = [m for m in io.messages if m and "error" in m]
    assert [(e["error"]["code"], e["id"]) for e in errors] == [(-32700, None)]


def test_deeply_nested_json_is_a_parse_error(io):
    io.send_raw(b"[" * 200_000 + b"\n")
    io.sync()
    errors = [m for m in io.messages if m and "error" in m]
    assert [(e["error"]["code"], e["id"]) for e in errors] == [(-32700, None)]


def test_a_lone_surrogate_from_the_client_still_gets_an_answer(io, desk):
    io.send_raw(b'{"jsonrpc": "2.0", "id": 4, "method": "tools/call",'
                b' "params": {"name": "say", "arguments": {"text": "Hi.", "\\ud800": 1}}}\n')
    r = io.response(4)
    assert r["result"]["isError"] is True and "\ud800" in _text(r)
    assert desk.calls == []


def test_a_batch_is_refused(io):
    io.send_raw(b'[{"jsonrpc": "2.0", "id": 1, "method": "ping"}]\n')
    io.sync()
    errors = [m for m in io.messages if m and "error" in m]
    assert [(e["error"]["code"], e["id"]) for e in errors] == [(-32600, None)]
    assert io.ids_answered().count(1) == 0


@pytest.mark.parametrize("message", [
    {"id": 5, "method": "ping"},  # no jsonrpc
    {"jsonrpc": "1.0", "id": 5, "method": "ping"},
    {"jsonrpc": "2.0", "id": 5, "method": 7},
    {"jsonrpc": "2.0", "id": 5},
    "ping",
])
def test_an_invalid_request_is_refused(io, message):
    io.send(message)
    io.sync()
    errors = [m for m in io.messages if m and "error" in m]
    assert len(errors) == 1 and errors[0]["error"]["code"] == -32600


def test_blank_lines_are_ignored(io):
    io.send_raw(b"\n  \r\n")
    io.sync()
    assert len(io.messages) == 1


def test_line_over_the_cap_is_refused_and_the_server_goes_on(io, log):
    io.send_raw(b'{"jsonrpc": "2.0", "id": 1, "method": "ping", "x": "' + b"a" * MAX_LINE_BYTES + b'"}\n')
    io.sync()
    errors = [m for m in io.messages if m and "error" in m]
    assert [(e["error"]["code"], e["id"]) for e in errors] == [(-32600, None)]
    assert io.ids_answered().count(1) == 0
    assert all(len(json.dumps(entry)) < 1000 for entry in log)  # logged without the content


def test_a_line_at_the_cap_is_read(io):
    head = b'{"jsonrpc": "2.0", "id": 77, "method": "ping"}'
    io.send_raw(head + b" " * (MAX_LINE_BYTES - len(head)) + b"\n")
    assert io.response(77)["result"] == {}


def test_unknown_notifications_are_ignored(io):
    io.notify("notifications/roots/list_changed")
    io.notify("notifications/whatever", {"x": 1})
    io.notify("tools/call", {"name": "say", "arguments": {"text": "Hi."}})
    io.sync()
    assert len(io.messages) == 1


def test_responses_from_the_client_are_ignored(io):
    io.send({"jsonrpc": "2.0", "id": 3, "result": {}})
    io.sync()
    assert len(io.messages) == 1


# --- concurrency ------------------------------------------------------------------------------------------------------

def test_ping_is_answered_while_a_tool_call_runs(io, desk):
    gate = desk.block("listen")
    call = io.start("tools/call", {"name": "listen", "arguments": {}})
    assert desk.started["listen"].wait(WAIT_S)
    assert io.request("ping")["result"] == {}
    assert io.ids_answered().count(call) == 0  # still running
    gate.set()
    assert io.response(call)["result"]["isError"] is False


def test_cancelled_notification_reaches_the_desk(io, desk):
    gate = desk.block("listen")
    io.start("tools/call", {"name": "listen", "arguments": {}}, id=7)
    assert desk.started["listen"].wait(WAIT_S)
    io.notify("notifications/cancelled", {"requestId": 99, "reason": "x"})
    io.sync()
    assert desk.cancelled == 0
    io.notify("notifications/cancelled", {"requestId": 7})
    io.notify("notifications/cancelled", {"requestId": 7})
    io.sync()
    assert desk.cancelled == 1
    gate.set()
    assert io.call("say", {"text": "Next."})["result"]["isError"] is False  # the worker moved on, in order
    assert not any(m.get("id") == 7 for m in io.messages)  # the cancelled request is not answered
    io.notify("notifications/cancelled", {"requestId": 7})  # it has returned: nothing to cancel
    io.sync()
    assert desk.cancelled == 1


def test_a_cancel_after_the_call_returned_does_nothing(io, desk):
    assert io.call("listen", id=7)["result"]["isError"] is False
    io.notify("notifications/cancelled", {"requestId": 7})
    io.sync()
    assert desk.cancelled == 0


def test_cancelling_a_queued_call_removes_it(io, desk):
    gate = desk.block("listen")
    io.start("tools/call", {"name": "listen", "arguments": {}}, id=7)
    assert desk.started["listen"].wait(WAIT_S)
    io.start("tools/call", {"name": "say", "arguments": {"text": "Hi."}}, id=8)
    io.notify("notifications/cancelled", {"requestId": 8})
    io.sync()
    gate.set()
    assert io.response(7)["result"]["isError"] is False
    assert io.call("hang_up", id=9)["result"]["isError"] is False  # 8 would have run before 9
    assert io.ids_answered().count(8) == 0
    assert [name for name, _ in desk.calls] == ["listen", "hang_up"]
    assert desk.cancelled == 0


def _fill_the_queue(io, desk):
    """A running listen (blocked) and MAX_QUEUED_CALLS says waiting behind it. Returns the gate and the queued ids."""
    gate = desk.block("listen")
    io.start("tools/call", {"name": "listen", "arguments": {}}, id=100)
    assert desk.started["listen"].wait(WAIT_S)
    queued = [io.start("tools/call", {"name": "say", "arguments": {"text": f"t{n}"}}, id=100 + n)
              for n in range(1, MAX_QUEUED_CALLS + 1)]
    return gate, queued


def test_a_call_over_the_queue_cap_is_refused_at_once(io, desk):
    assert MAX_QUEUED_CALLS == 8
    gate, queued = _fill_the_queue(io, desk)
    r = io.call("hang_up", id=200)  # answered while the running call is still blocked
    assert r["result"] == {"content": [{"type": "text", "text": "busy: too many calls are waiting"}], "isError": True}
    assert io.ids_answered() == [200]
    gate.set()
    for msg_id in [100, *queued]:
        assert io.response(msg_id)["result"]["isError"] is False
    assert io.ids_answered() == [200, 100, *queued]  # the others in arrival order
    assert desk.calls == [("listen", {"wait_s": 30})] + [("say", {"text": f"t{n}", "listen_s": 30})
                                                          for n in range(1, MAX_QUEUED_CALLS + 1)]


def test_the_queue_cap_frees_up_when_a_queued_call_is_cancelled(io, desk):
    gate, queued = _fill_the_queue(io, desk)
    io.notify("notifications/cancelled", {"requestId": queued[0]})
    late = io.start("tools/call", {"name": "hang_up", "arguments": {}}, id=300)
    io.sync()
    assert io.ids_answered().count(late) == 0  # queued, not refused
    gate.set()
    assert io.response(late)["result"] == {"content": [{"type": "text", "text": '{"call": "ended"}'}], "isError": False}
    assert io.ids_answered().count(queued[0]) == 0


def test_two_tool_calls_run_one_after_another(io, desk):
    gate = desk.block("listen")
    first = io.start("tools/call", {"name": "listen", "arguments": {}})
    assert desk.started["listen"].wait(WAIT_S)
    second = io.start("tools/call", {"name": "say", "arguments": {"text": "Hi."}})
    io.sync()
    assert not desk.started["say"].is_set()
    gate.set()
    assert io.response(first)["result"]["isError"] is False
    assert io.response(second)["result"]["isError"] is False
    assert desk.timeline == [("start", "listen"), ("end", "listen"), ("start", "say"), ("end", "say")]


# --- the end ----------------------------------------------------------------------------------------------------------

def test_eof_closes_the_desk(served, desk):
    served.client.sync()
    served.client.close_input()
    assert served.done.wait(WAIT_S)
    assert served.exit_code == 0 and desk.closed == 1


def test_eof_does_not_wait_for_a_tool_call_in_flight(served, desk):
    desk.block("listen")  # close() of this stub does not release it
    served.client.start("tools/call", {"name": "listen", "arguments": {}})
    assert desk.started["listen"].wait(WAIT_S)
    served.client.close_input()
    assert served.done.wait(WAIT_S)
    assert served.exit_code == 0 and desk.closed == 1


def test_eof_without_a_final_newline_still_reads_the_last_message(served, desk):
    served.client.send_raw(b'{"jsonrpc": "2.0", "id": 5, "method": "ping"}')
    served.client.close_input()
    assert served.done.wait(WAIT_S)
    assert served.client.response(5)["result"] == {}


# --- what goes out ----------------------------------------------------------------------------------------------------

def test_stdout_carries_only_json_rpc(io, desk):
    io.request("initialize", {"protocolVersion": "2025-06-18"})
    io.notify("notifications/initialized")
    io.request("tools/list")
    io.call("say", {"text": "Hi."})
    io.call("say", {"voice": "x"})
    io.request("nope")
    io.send_raw(b"not json\n")
    io.sync()
    assert len(io.raw) == 7
    for line in io.raw:
        assert line.endswith(b"\n") and line.count(b"\n") == 1
        message = json.loads(line.decode("utf-8"))
        assert message["jsonrpc"] == "2.0" and "id" in message and ("result" in message) != ("error" in message)


def test_tool_calls_are_logged_by_name_duration_and_outcome_only(io, desk, log):
    desk.say_result = {"heard": "the secret answer", "language": "en", "interrupted": False, "call": "active"}
    io.call("say", {"text": "Hello there."})
    desk.raises["hang_up"] = ToolInputError("farewell must be text of at most 1000 characters")
    io.call("hang_up", {"farewell": "Bye now."})
    io.call("listen", {"wait_s": 3, "extra": "Sneaky words"})
    calls = [e for e in log if e["event"] == "tool.call"]
    assert [(e["tool"], e["outcome"]) for e in calls] == [("say", "ok"), ("hang_up", "input_error"),
                                                           ("listen", "input_error")]
    assert all(isinstance(e["duration_ms"], int) and e["duration_ms"] >= 0 for e in calls)
    assert all(set(e) == {"level", "event", "tool", "duration_ms", "outcome"} for e in calls)
    text = json.dumps(log)
    for secret in ("Hello there.", "the secret answer", "Bye now.", "Sneaky words", "extra"):
        assert secret not in text


def test_malformed_input_is_logged_without_its_content(io, log):
    io.send_raw(b'{"secret-ish": \n')
    io.send_raw(b'["also-secret"]\n')
    io.sync()
    assert [e["event"] for e in log if e["level"] == "warning"] == ["rpc.invalid", "rpc.invalid"]
    text = json.dumps(log)
    assert "secret-ish" not in text and "also-secret" not in text


def test_a_failing_log_does_not_stop_the_server(desk):
    def broken_log(entry):
        raise RuntimeError("log is broken")

    s = Served(desk, broken_log)
    try:
        assert s.client.call("listen")["result"]["isError"] is False
        s.client.send_raw(b"nope\n")
        s.client.sync()
    finally:
        s.finish()


# --- with the real desk -----------------------------------------------------------------------------------------------

@pytest.fixture
def real():
    """serve() over a real CallDesk and a ScriptedServer on a FakeClock: (client, server, log)."""
    clock = FakeClock()
    gw = ScriptedServer(clock)
    entries = []
    s = Served(CallDesk(gw, clock=clock, pause=clock.advance), entries.append)
    yield s.client, gw, entries
    s.finish()


def test_nulls_and_an_empty_reason_reach_the_real_desk_as_not_given(real):
    io, gw, _ = real
    r = io.call("call_user", {"caller": "cp", "opening": "Hello.", "reason": None, "ring_timeout_s": None})
    assert json.loads(_text(r))["seconds_left"] == 120 and gw.created["reason"] is None
    io.call("hang_up", {"farewell": None})
    r = io.call("call_user", {"caller": "cp", "opening": "Hello.", "reason": "  "})
    assert r["result"]["isError"] is False and gw.created["reason"] is None


@pytest.mark.parametrize("name,arguments,needle", [
    ("say", {"text": None}, "text"),
    ("call_user", {"caller": None, "opening": "Hello."}, "caller"),
    ("call_user", {"caller": "cp", "opening": None}, "opening"),
])
def test_null_for_a_required_argument_is_still_an_error(real, name, arguments, needle):
    io, gw, _ = real
    r = io.call(name, arguments)
    assert r["result"]["isError"] is True and needle in _text(r)
    assert gw.create_count == 0 and gw.said == []


def test_an_internal_error_is_logged_with_where_it_happened(real):
    io, gw, entries = real

    def broken(caller, reason, ring_timeout_s, owner_pid=None):
        raise RuntimeError("boom http://x.example/j#k")

    gw.create = broken
    r = io.call("call_user", {"caller": "cp", "opening": "Hello."})
    assert r["result"] == {"content": [{"type": "text", "text": "internal error"}], "isError": True}
    entry = next(e for e in entries if e["event"] == "tool.call")
    assert entry["outcome"] == "error" and entry["error"] == "RuntimeError"
    assert re.fullmatch(r"calls\.py:\d+", entry["where"])
    assert "boom" not in json.dumps(entries)


# --- the call-me prompt -----------------------------------------------------------------------------------------------

def test_prompt_call_me_listed_and_rendered(io):
    listed = io.request("prompts/list")["result"]["prompts"]
    assert listed == PROMPTS and [p["name"] for p in listed] == ["call-me"]
    assert listed[0]["arguments"] == [{"name": "topic", "description": "What the call is about (quote it if it has several words)", "required": False}]
    plain = io.request("prompts/get", {"name": "call-me"})["result"]
    assert plain["messages"] == [{"role": "user", "content": {
        "type": "text", "text": "Call me now using the voice tools. Follow the call instructions."}}]
    about = io.request("prompts/get", {"name": "call-me", "arguments": {"topic": "the release"}})["result"]
    assert about["messages"][0]["content"]["text"] == (
        "Call me now using the voice tools. The call is about: the release. "
        "If more words followed the command, they belong to the topic too. Follow the call instructions.")


def test_prompt_errors(io):
    assert io.request("prompts/get", {"name": "nope"})["error"]["code"] == -32602
    assert io.request("prompts/get", {"name": "call-me", "arguments": {"topic": 5}})["error"]["code"] == -32602
    assert io.request("prompts/get", {})["error"]["code"] == -32602


# --- the new revision (2026-07-28) and background tasks ---------------------------------------------------------------

_VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
_CAPS_KEY = "io.modelcontextprotocol/clientCapabilities"
M = {_VERSION_KEY: "2026-07-28", _CAPS_KEY: {"extensions": {"io.modelcontextprotocol/tasks": {}}}}
M_NO_TASKS = {_VERSION_KEY: "2026-07-28", _CAPS_KEY: {}}
ISO_UTC = r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$"


def _modern(io, method, params=None, *, meta=M):
    return io.request(method, {**(params or {}), "_meta": meta})


def _start_listen(io, meta=M):
    r = _modern(io, "tools/call", {"name": "listen", "arguments": {}}, meta=meta)
    assert r["result"]["resultType"] == "task"
    return r["result"]["taskId"]


def _until(io, task_id, status):
    for _ in range(300):
        r = _modern(io, "tasks/get", {"taskId": task_id})["result"]
        if r["status"] == status:
            return r
        threading.Event().wait(0.01)
    raise AssertionError(f"task never became {status}")


def test_constants():
    assert MODERN == "2026-07-28" and TASKS_EXT == "io.modelcontextprotocol/tasks"


def test_discover_advertises_the_new_revision_and_tasks(io):
    r = io.request("server/discover", {"_meta": M}, id="server-discover-probe-1")
    assert r["id"] == "server-discover-probe-1"
    result = r["result"]
    assert result["resultType"] == "complete"
    assert result["supportedVersions"] == ["2026-07-28"]
    assert TASKS_EXT in result["capabilities"]["extensions"]
    assert result["capabilities"]["tools"] == {} and result["capabilities"]["prompts"] == {}
    assert isinstance(result["ttlMs"], int) and result["cacheScope"] == "public"
    assert result["_meta"]["io.modelcontextprotocol/serverInfo"] == {"name": "mcp-voice-call", "version": "9.9.9"}
    assert result["instructions"] == INSTRUCTIONS_BACKGROUND


def test_new_revision_lists_carry_result_type_ttl_and_cache_scope(io):
    tools = _modern(io, "tools/list")["result"]
    assert tools["resultType"] == "complete" and tools["cacheScope"] == "public" and isinstance(tools["ttlMs"], int)
    assert tools["tools"] == TOOLS_BACKGROUND
    prompts = _modern(io, "prompts/list")["result"]
    assert prompts["resultType"] == "complete" and prompts["cacheScope"] == "public" and isinstance(prompts["ttlMs"], int)
    assert [p["name"] for p in prompts["prompts"]] == ["call-me"]
    got = _modern(io, "prompts/get", {"name": "call-me", "arguments": {"topic": "x"}})["result"]
    assert got["resultType"] == "complete" and got["messages"][0]["role"] == "user"


def test_new_revision_request_without_meta_capabilities_is_32602(io):
    r = io.request("tools/list", {"_meta": {_VERSION_KEY: "2026-07-28"}})
    assert r["error"]["code"] == -32602
    assert io.request("server/discover")["error"]["code"] == -32602  # discover is new-revision only


def test_other_revision_is_32022_with_supported_list(io):
    r = _modern(io, "tools/list", meta={_VERSION_KEY: "2099-01-01", _CAPS_KEY: {}})
    assert r["error"]["code"] == -32022
    assert r["error"]["data"] == {"supported": ["2026-07-28"], "requested": "2099-01-01"}


def test_ping_is_gone_on_the_new_revision(io):
    assert _modern(io, "ping")["error"]["code"] == -32601


def test_listen_with_tasks_offered_answers_a_task(io, desk):
    desk.background_gate = threading.Event()
    r = _modern(io, "tools/call", {"name": "listen", "arguments": {"wait_s": 5}})["result"]
    assert r["resultType"] == "task" and r["status"] == "working"
    assert r["taskId"].startswith("listen-") and r["pollIntervalMs"] == 1000 and r["ttlMs"] is None
    assert re.match(ISO_UTC, r["createdAt"]) and re.match(ISO_UTC, r["lastUpdatedAt"])
    assert desk.calls == []  # the task did not go through the worker's listen
    assert desk.background_mode is True  # from now on a say does not wait for a reply


def test_listen_without_tasks_offered_runs_as_today(io, desk):
    r = _modern(io, "tools/call", {"name": "listen", "arguments": {"wait_s": 5}}, meta=M_NO_TASKS)["result"]
    assert r["resultType"] == "complete" and r["isError"] is False
    assert json.loads(r["content"][0]["text"]) == desk.listen_result
    assert desk.calls == [("listen", {"wait_s": 5})]
    assert desk.background_mode is False


def test_say_is_never_a_task(io, desk):
    r = _modern(io, "tools/call", {"name": "say", "arguments": {"text": "hello"}})["result"]
    assert r["resultType"] == "complete" and r["isError"] is False
    assert desk.calls == [("say", {"text": "hello", "listen_s": 30})]


def test_new_revision_unknown_tool_is_32602(io):
    assert _modern(io, "tools/call", {"name": "nope"})["error"]["code"] == -32602


def test_tasks_get_returns_completed_result_and_commits_once(io, desk):
    task_id = _start_listen(io)
    first = _until(io, task_id, "completed")
    second = _modern(io, "tasks/get", {"taskId": task_id})["result"]
    assert desk.commits == 1
    for r in (first, second):
        assert r["resultType"] == "complete" and r["taskId"] == task_id and r["ttlMs"] is None
        assert r["result"]["resultType"] == "complete" and r["result"]["isError"] is False
        assert json.loads(r["result"]["content"][0]["text"]) == desk.background_result
        assert "hi" in r["result"]["content"][0]["text"]


def test_tasks_get_unknown_id_is_32602(io):
    assert _modern(io, "tasks/get", {"taskId": "listen-nope"})["error"]["code"] == -32602
    assert _modern(io, "tasks/get", {})["error"]["code"] == -32602
    assert _modern(io, "tasks/cancel", {"taskId": "listen-nope"})["error"]["code"] == -32602
    assert _modern(io, "tasks/update", {"taskId": "listen-nope"})["error"]["code"] == -32602


def test_tasks_cancel_sets_cancelled_and_never_commits(io, desk):
    desk.background_gate = threading.Event()
    task_id = _start_listen(io)
    assert _modern(io, "tasks/cancel", {"taskId": task_id})["result"] == {"resultType": "complete"}
    assert _modern(io, "tasks/cancel", {"taskId": task_id})["result"] == {"resultType": "complete"}  # sent twice
    got = _modern(io, "tasks/get", {"taskId": task_id})["result"]
    assert got["status"] == "cancelled" and "result" not in got
    assert desk.background_cancels[0].is_set()
    desk.background_gate.set()
    io.request("tasks/get", {"taskId": task_id, "_meta": M})
    assert desk.commits == 0


def test_tasks_update_is_acknowledged(io, desk):
    desk.background_gate = threading.Event()
    task_id = _start_listen(io)
    r = _modern(io, "tasks/update", {"taskId": task_id, "inputResponses": {"k": {"action": "accept"}}})
    assert r["result"] == {"resultType": "complete"}


def test_a_second_listen_while_one_runs_is_refused_plainly(io, desk):
    desk.background_gate = threading.Event()
    _start_listen(io)
    r = _modern(io, "tools/call", {"name": "listen", "arguments": {}})["result"]
    assert r["resultType"] == "complete" and r["isError"] is False
    assert r["content"][0]["text"] == "already listening in the background"
    assert desk.calls == []


def test_a_new_listen_is_possible_after_the_task_ends(io, desk):
    task_id = _start_listen(io)
    _until(io, task_id, "completed")
    assert _start_listen(io) != task_id


def test_old_revision_unchanged(io, desk):
    r = io.request("initialize", {"protocolVersion": "2025-06-18"})["result"]
    assert r["protocolVersion"] == "2025-06-18" and r["instructions"] == INSTRUCTIONS
    answered = io.call("listen", {"wait_s": 5})["result"]
    assert "resultType" not in answered and answered["isError"] is False
    assert desk.calls == [("listen", {"wait_s": 5})]
    assert io.request("tasks/get", {"taskId": "x"})["error"]["code"] == -32602  # modern-only method, no _meta


def test_reader_answers_tasks_get_while_a_tool_call_runs(io, desk):
    task_id = _start_listen(io)
    gate = desk.block("say")
    say_id = io.start("tools/call", {"name": "say", "arguments": {"text": "hello"}, "_meta": M})
    assert desk.started["say"].wait(WAIT_S)
    assert _until(io, task_id, "completed")["status"] == "completed"
    assert io.request("server/discover", {"_meta": M})["result"]["resultType"] == "complete"
    gate.set()
    assert io.response(say_id)["result"]["resultType"] == "complete"


def test_cancelled_notification_still_cancels_a_plain_call_on_the_new_revision(io, desk):
    desk.block("say")
    say_id = io.start("tools/call", {"name": "say", "arguments": {"text": "hello"}, "_meta": M})
    assert desk.started["say"].wait(WAIT_S)
    io.notify("notifications/cancelled", {"requestId": say_id})
    for _ in range(300):
        if desk.cancelled:
            break
        threading.Event().wait(0.01)
    assert desk.cancelled == 1


def test_a_commit_that_raises_does_not_stop_the_server(io, desk, log):
    desk.commit_raises = OSError("disk")
    task_id = _start_listen(io)
    got = _until(io, task_id, "completed")
    assert json.loads(got["result"]["content"][0]["text"]) == desk.background_result
    assert desk.commits == 1
    assert io.request("server/discover", {"_meta": M})["result"]["resultType"] == "complete"
    failed = [e for e in log if e["event"] == "task.commit_failed"]
    assert failed == [{"level": "error", "event": "task.commit_failed", "error": "OSError"}]


def test_a_listen_right_after_cancel_replaces_the_old_task_while_its_body_still_runs(io, desk):
    desk.background_gate = threading.Event()
    desk.ignore_cancel = True  # the old body is still in its poll
    task_id = _start_listen(io)
    _modern(io, "tasks/cancel", {"taskId": task_id})
    assert _modern(io, "tasks/get", {"taskId": task_id})["result"]["status"] == "cancelled"
    assert _start_listen(io) != task_id
    for _ in range(300):
        if len(desk.background_cancels) == 2:
            break
        threading.Event().wait(0.01)
    assert len(desk.background_cancels) == 2 and desk.background_cancels[0].is_set()
    desk.background_gate.set()
    assert desk.commits == 0  # the old body's result is dropped


def test_a_listen_replaces_a_task_the_host_stopped_polling(io, desk, task_clock):
    desk.background_gate = threading.Event()
    old = _start_listen(io)
    task_clock.advance(UNPOLLED_S + 0.5)  # the host left it behind (for example on /clear) without cancelling it
    new = _start_listen(io)
    assert new != old
    assert _modern(io, "tasks/get", {"taskId": old})["result"]["status"] == "cancelled"
    assert desk.background_cancels[0].is_set()
    assert _modern(io, "tasks/get", {"taskId": new})["result"]["status"] == "working"


def test_a_listen_while_a_task_is_still_polled_is_refused(io, desk, task_clock):
    desk.background_gate = threading.Event()
    task_id = _start_listen(io)
    task_clock.advance(UNPOLLED_S - 1)
    assert _modern(io, "tasks/get", {"taskId": task_id})["result"]["status"] == "working"
    task_clock.advance(UNPOLLED_S - 1)  # older than UNPOLLED_S, but polled since
    r = _modern(io, "tools/call", {"name": "listen", "arguments": {}})["result"]
    assert r["content"][0]["text"] == "already listening in the background"
    assert _modern(io, "tasks/get", {"taskId": task_id})["result"]["status"] == "working"


def test_a_task_listen_on_the_real_desk_delivers_words_once_fetched(real):
    io, gw, _ = real
    r = _modern(io, "tools/call", {"name": "call_user", "arguments": {"caller": "cp", "opening": "Hello."}})
    assert json.loads(r["result"]["content"][0]["text"])["call"] == "ringing"
    gw.answer_after(0)
    gw.hear(1, "hi there", "en")
    done = _until(io, _start_listen(io), "completed")
    assert json.loads(done["result"]["content"][0]["text"])["heard"] == "hi there"
    assert gw.ack_seen.wait(WAIT_S) and gw.acks == [(gw.call_id, 1)]  # acknowledged once fetched
    r = _modern(io, "tools/call", {"name": "say", "arguments": {"text": "Got it.", "listen_s": 30}})["result"]
    assert json.loads(r["content"][0]["text"])["heard"] is None and gw.said == ["Hello.", "Got it."]


def test_a_request_that_offers_tasks_puts_the_desk_in_background_mode(io, desk):
    _modern(io, "tools/call", {"name": "say", "arguments": {"text": "hello"}}, meta=M_NO_TASKS)
    assert desk.background_mode is False
    _modern(io, "tools/call", {"name": "say", "arguments": {"text": "hello"}})
    assert desk.background_mode is True


def test_a_say_that_offers_tasks_before_any_listen_does_not_wait_or_take_words(real):
    io, gw, _ = real
    _modern(io, "tools/call", {"name": "call_user", "arguments": {"caller": "cp", "opening": "Hello."}})
    gw.answer_after(0)
    real_say = gw.say

    def say_then_reply(call_id, text, *args, **kwargs):
        out = real_say(call_id, text, *args, **kwargs)
        if text == "Hi.":  # the user answers the say, after the opening was spoken
            gw.hear(1, "a reply for the listen", "en")
        return out

    gw.say = say_then_reply
    r = _modern(io, "tools/call", {"name": "say", "arguments": {"text": "Hi.", "listen_s": 30}})["result"]
    assert json.loads(r["content"][0]["text"])["heard"] is None and gw.said[-1] == "Hi."
    assert all(wait == 0 for _after, wait in gw.listen_calls) and gw.acks == []  # no wait, nothing taken
    gw.say = real_say
    done = _until(io, _start_listen(io), "completed")
    assert json.loads(done["result"]["content"][0]["text"])["heard"] == "a reply for the listen"


def test_set_speech_is_listed_with_its_choices_in_both_lists(io):
    expected = {"type": "object", "additionalProperties": False, "required": ["setting", "value"], "properties": {
        "setting": {"type": "string", "enum": ["speed", "pace", "listening"]},
        "value": {"type": "string", "enum": ["slow", "normal", "fast", "short", "long", "accurate"]}}}
    old = io.request("tools/list")["result"]["tools"]
    new = _modern(io, "tools/list")["result"]["tools"]
    for tools in (old, new):
        assert next(t for t in tools if t["name"] == "set_speech")["inputSchema"] == expected


def test_set_speech_reaches_the_desk_and_returns_its_result(io, desk):
    r = io.call("set_speech", {"setting": "speed", "value": "fast"})
    assert r["result"] == {"content": [{"type": "text", "text": json.dumps(desk.set_speech_result)}], "isError": False}
    assert desk.calls == [("set_speech", {"setting": "speed", "value": "fast"})]


def test_set_speech_needs_both_arguments_and_takes_no_others(io, desk):
    assert io.call("set_speech", {"setting": "speed"})["result"]["isError"] is True
    assert io.call("set_speech", {"setting": "speed", "value": "fast", "extra": 1})["result"]["isError"] is True
    assert desk.calls == []
