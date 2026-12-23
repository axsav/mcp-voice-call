import io
import json
import re
from pathlib import Path

import pytest
from mcp_voice_call import hook
from mcp_voice_call.api import ServerError
from mcp_voice_call.hook import call_id_from
from mcp_voice_call.texts import wake_text

ITEMS = [{"seq": 1, "text": "use sqlite, ça marche", "language": "en", "before_escape": False}]
RESPONSE = [{"type": "text", "text": json.dumps({"call": "ringing", "call_id": "C1"})}]


class Out:
    """A stderr with a binary buffer, like the real one."""

    def __init__(self):
        self.buffer = io.BytesIO()

    def text(self):
        return self.buffer.getvalue().decode("utf-8")

    def write(self, s):  # pragma: no cover - the hook must use the buffer
        raise AssertionError("text write")

    def flush(self):
        pass


def stdin_of(obj):
    raw = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return type("In", (), {"buffer": io.BytesIO(raw)})()


class Waits:
    """Wraps the ScriptedServer: answers wakes from a list, then advances the clock by the wait."""

    def __init__(self, gw, clock, replies):
        self.gw, self.clock, self.replies = gw, clock, list(replies)

    def __getattr__(self, name):
        return getattr(self.gw, name)

    def adopt(self, session_id, owner_pid, timeout_s=3.0):
        if self.replies and isinstance(self.replies[0], Exception):
            raise self.replies.pop(0)
        self.gw.adopt(session_id, owner_pid, timeout_s)

    def wake(self, session_id, wait_s):
        self.gw.wakes.append((session_id, wait_s))
        if self.replies:
            r = self.replies.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        self.clock.advance(wait_s)
        return {"status": "none"}


@pytest.fixture
def run(gw, clock, key_file, capsys):
    sleeps = []

    def go(*argv, payload=None, replies=(), stdin=None, factory=None):
        err = Out()
        server = Waits(gw, clock, replies)
        rc = hook.main(
            list(argv),
            stdin=stdin if stdin is not None else stdin_of(payload),
            stderr=err,
            env={},
            client_factory=factory or (lambda *a, **k: server),
            clock=clock,
            sleep=lambda s: (sleeps.append(s), clock.advance(s)),
            owner_of=lambda: 4321,
        )
        return rc, err, sleeps

    go.capsys = capsys
    go.clock = clock
    return go


def args(cmd):
    return [cmd, "--key-file", "k"]


def test_watch_binds_and_exits_2_with_the_wake_text(run, gw):
    gw.call_id = "C1"
    gw.create("cp", "r", 60)
    rc, err, _ = run(*args("watch"), payload={"session_id": "s1", "tool_response": RESPONSE},
                     replies=[{"status": "wake", "items": ITEMS}])
    assert rc == 2
    assert gw.binds == [("C1", "s1")]
    assert err.text() == wake_text(ITEMS) + "\n"
    assert run.capsys.readouterr().out == ""


def test_watch_without_a_call_id_exits_0_and_binds_nothing(run, gw):
    rc, err, _ = run(*args("watch"), payload={"session_id": "s1", "tool_response": "nothing here"})
    assert rc == 0 and gw.binds == [] and gw.wakes == [] and err.text() == ""


def test_rearm_waits_without_binding(run, gw):
    rc, _, _ = run(*args("rearm"), payload={"session_id": "s1"}, replies=[{"status": "wake", "items": ITEMS}])
    assert rc == 2 and gw.binds == [] and gw.wakes == [("s1", 30)]


@pytest.mark.parametrize("reply", [{"status": "superseded"}, {"status": "ended"}, ServerError(404, "call_not_found", "")])
def test_superseded_ended_and_404_exit_0(run, reply):
    rc, err, _ = run(*args("rearm"), payload={"session_id": "s1"}, replies=[reply])
    assert rc == 0 and err.text() == ""


def test_none_polls_again(run, gw):
    rc, _, _ = run(*args("rearm"), payload={"session_id": "s1"},
                   replies=[{"status": "none"}, {"status": "none"}, {"status": "wake", "items": ITEMS}])
    assert rc == 2 and len(gw.wakes) == 3


def test_three_unreachable_in_a_row_exit_0_and_two_are_retried(run, gw):
    down = ServerError(0, "unreachable", "")
    rc, _, sleeps = run(*args("rearm"), payload={"session_id": "s1"}, replies=[down, down, down])
    assert rc == 0 and len(gw.wakes) == 3 and sleeps == [2, 2]


def test_an_unreachable_streak_is_broken_by_a_reply(run, gw):
    down = ServerError(None, "timeout", "")
    rc, _, _ = run(*args("rearm"), payload={"session_id": "s1"},
                   replies=[down, down, {"status": "none"}, down, down, {"status": "wake", "items": ITEMS}])
    assert rc == 2


def test_watch_stops_itself_at_1900_s(run, gw, clock):
    rc, err, _ = run(*args("rearm"), payload={"session_id": "s1"})
    assert rc == 0 and err.text() == ""
    assert 1900 <= clock.now < 1900 + 30
    assert len(gw.wakes) == 64  # ceil(1900 / 30)


def test_escape_sends_once_with_3_s(gw, clock, key_file):
    calls = []

    class C:
        def escape(self, sid, timeout_s=None):
            calls.append(("escape", sid, timeout_s))

        def typed(self, sid, timeout_s=None):
            calls.append(("typed", sid, timeout_s))

    rc = hook.main(["escape", "--key-file", key_file], stdin=stdin_of({"session_id": "s1"}), stderr=Out(), env={},
                   client_factory=lambda *a, **k: C(), clock=clock, sleep=lambda s: None)
    assert rc == 0
    assert calls == [("escape", "s1", 3.0)]


class Adopter:
    def __init__(self, error=None):
        self.calls, self.error = [], error

    def adopt(self, sid, pid, timeout_s=None):
        self.calls.append((sid, pid, timeout_s))
        if self.error:
            raise self.error


def run_adopt(client, owner, payload=None, clock=None):
    return hook.main(["adopt", "--key-file", "k"], stdin=stdin_of(payload or {"session_id": "s2"}), stderr=Out(),
                     env={}, client_factory=lambda *a, **k: client, clock=clock, sleep=lambda s: None,
                     owner_of=owner)


def test_adopt_sends_once_with_3_s(clock):
    c = Adopter()
    assert run_adopt(c, lambda: 4321, clock=clock) == 0
    assert c.calls == [("s2", 4321, 3.0)]


def test_adopt_then_a_wake_exits_2_with_the_wake_text(run, gw):
    rc, err, _ = run("adopt", payload={"session_id": "s2"}, replies=WAKE)
    assert rc == 2 and "use sqlite" in err.text()
    assert gw.adopts == [("s2", 4321)] and gw.wakes == [("s2", 30)]


def test_adopt_404_exits_0_without_polling(run, gw):
    rc, err, _ = run("adopt", payload={"session_id": "s2"}, replies=[ServerError(404, "call_not_found", "")])
    assert rc == 0 and gw.wakes == [] and err.text() == ""


@pytest.mark.parametrize("status", ["none", "superseded"])
def test_adopt_then_none_or_superseded_exits_0(run, gw, status):
    rc, _, _ = run("adopt", payload={"session_id": "s2"}, replies=[{"status": status}])
    assert rc == 0 and gw.wakes and gw.adopts == [("s2", 4321)]


@pytest.mark.parametrize("error", [ServerError(404, "call_not_found", ""), ServerError(0, "unreachable", ""),
                                   RuntimeError("boom")])
def test_adopt_exits_0_on_any_error(error, clock):
    assert run_adopt(Adopter(error), lambda: 4321, clock=clock) == 0


def test_adopt_without_an_owner_sends_nothing(clock):
    c = Adopter()
    assert run_adopt(c, lambda: None, clock=clock) == 0 and c.calls == []


def test_adopt_with_a_failing_owner_lookup_exits_0(clock):
    def boom():
        raise RuntimeError("x")

    assert run_adopt(Adopter(), boom, clock=clock) == 0


def test_key_file_and_server_come_from_the_environment(clock):
    seen = []

    class C:
        def escape(self, sid, timeout_s=None):
            pass

    hook.main(["escape"], stdin=stdin_of({"session_id": "s1"}), stderr=Out(),
              env={"CLAUDE_PLUGIN_OPTION_KEY_FILE": "kf", "CLAUDE_PLUGIN_OPTION_SERVER_URL": "http://h:1"},
              client_factory=lambda base, key_file: seen.append((base, key_file)) or C(), clock=clock)
    assert seen == [("http://h:1", "kf")]


@pytest.mark.parametrize("problem", ["server down", "key file missing", "empty stdin", "not json", "bad session id",
                                     "crash"])
@pytest.mark.parametrize("cmd", ["watch", "rearm", "escape", "prompt", "adopt"])
def test_hooks_exit_0_quietly_when_anything_is_wrong(problem, cmd, run, gw):
    payload, stdin, factory = {"session_id": "s1", "tool_response": RESPONSE}, None, None
    if problem == "server down":
        rc, err, _ = run(*args(cmd), payload=payload, replies=[ServerError(0, "unreachable", "")] * 3)
    else:
        if problem == "key file missing":
            def factory(*a, **k):
                raise ServerError(None, "key_file", "missing")
        elif problem == "empty stdin":
            stdin = stdin_of(b"")
        elif problem == "not json":
            stdin = stdin_of(b"{nope")
        elif problem == "bad session id":
            payload = {"session_id": "../x y", "tool_response": RESPONSE}
        elif problem == "crash":
            def factory(*a, **k):
                raise RuntimeError("boom")
        rc, err, _ = run(*args(cmd), payload=payload, stdin=stdin, factory=factory)
    assert rc == 0
    assert run.capsys.readouterr().out == ""
    assert "Traceback" not in err.text() and err.text() == ""


WAKE = [{"status": "wake", "items": ITEMS}]


def test_a_typed_prompt_sends_typed_then_waits_and_wakes(run, gw):
    rc, err, _ = run(*args("prompt"), payload={"session_id": "s1", "prompt": "fix the bug"}, replies=WAKE)
    assert rc == 2 and gw.typeds == ["s1"] and gw.wakes == [("s1", 30)] and err.text() == wake_text(ITEMS) + "\n"


def test_a_task_notification_prompt_sends_no_typed_but_still_rearms(run, gw):
    rc, _, _ = run(*args("prompt"), payload={"session_id": "s1", "prompt": "  \n<task-notification>x</task-notification>"},
                   replies=WAKE)
    assert rc == 2 and gw.typeds == [] and len(gw.wakes) == 1


def test_a_prompt_that_is_not_a_string_sends_no_typed(run, gw):
    rc, _, _ = run(*args("prompt"), payload={"session_id": "s1"}, replies=[{"status": "ended"}])
    assert rc == 0 and gw.typeds == []


def test_a_prompt_without_a_bound_call_exits_0_at_once(run, gw, clock):
    rc, err, _ = run(*args("prompt"), payload={"session_id": "s1", "prompt": "hi"},
                     replies=[ServerError(404, "call_not_found", "")])
    assert rc == 0 and err.text() == "" and len(gw.wakes) == 1 and clock.now == 0


def test_a_failing_typed_notice_does_not_stop_the_wait(run, gw):
    class Broken(Waits):
        def typed(self, sid, timeout_s=3.0):
            raise ServerError(0, "unreachable", "")

    server = Broken(gw, run.clock, WAKE)
    rc, _, _ = run(*args("prompt"), payload={"session_id": "s1", "prompt": "hi"}, factory=lambda *a, **k: server)
    assert rc == 2


def test_the_tool_response_of_an_mcp_tool_is_a_text_content_list():
    assert call_id_from([{"type": "text", "text": '{"call":"ringing","seconds_left":60,"call_id":"C9"}'}]) == "C9"


def test_unknown_command_exits_0(run):
    rc, _, _ = run("frobnicate", payload={"session_id": "s1"})
    assert rc == 0


def test_non_ascii_words_reach_stderr_as_utf_8(run):
    _, err, _ = run(*args("rearm"), payload={"session_id": "s1"}, replies=[{"status": "wake", "items": ITEMS}])
    assert "ça marche" in err.text()


def test_stderr_without_a_buffer_still_gets_the_text(gw, clock):
    class Plain(io.StringIO):
        pass

    err = Plain()
    server = Waits(gw, clock, [{"status": "wake", "items": ITEMS}])
    rc = hook.main(["rearm", "--key-file", "k"], stdin=stdin_of({"session_id": "s1"}), stderr=err, env={},
                   client_factory=lambda *a, **k: server, clock=clock, sleep=lambda s: None)
    assert rc == 2 and "ça marche" in err.getvalue()


CALL = json.dumps({"call": "ringing", "call_id": "C1"})


@pytest.mark.parametrize("response", [
    [{"type": "text", "text": CALL}],
    CALL,
    {"content": [{"type": "text", "text": CALL}]},
    {"call_id": "C1", "call": "ringing"},
    {"structuredContent": {"call_id": "C1"}},
    {"result": {"content": [{"type": "text", "text": CALL}]}},
])
def test_call_id_from_finds_the_id_in_any_shape(response):
    assert call_id_from(response) == "C1"


@pytest.mark.parametrize("response", [None, "", "plain text", [], {}, {"call_id": "bad id!"}, {"call_id": 5},
                                      {"call_id": "x" * 65}, 7])
def test_call_id_from_returns_none_when_there_is_none(response):
    assert call_id_from(response) is None


def test_the_hook_script_is_installed():
    text = (Path(__file__).parent.parent / "pyproject.toml").read_text(encoding="utf-8")
    assert re.search(r'^mcp-voice-call-hook\s*=\s*"mcp_voice_call\.hook:main"', text, re.MULTILINE)


def test_ca_file_comes_from_the_environment_or_the_flag(clock):
    seen = []

    class C:
        def escape(self, sid, timeout_s=None):
            pass

    def factory(base, key_file, **options):
        seen.append(options)
        return C()

    env = {"CLAUDE_PLUGIN_OPTION_KEY_FILE": "kf", "CLAUDE_PLUGIN_OPTION_CA_FILE": "root-env.crt"}
    hook.main(["escape"], stdin=stdin_of({"session_id": "s1"}), stderr=Out(), env=env, client_factory=factory,
              clock=clock)
    hook.main(["escape", "--ca-file", "root-flag.crt"], stdin=stdin_of({"session_id": "s1"}), stderr=Out(), env=env,
              client_factory=factory, clock=clock)
    hook.main(["escape"], stdin=stdin_of({"session_id": "s1"}), stderr=Out(),
              env={"CLAUDE_PLUGIN_OPTION_CA_FILE": ""}, client_factory=factory, clock=clock)
    assert seen == [{"ca_file": "root-env.crt"}, {"ca_file": "root-flag.crt"}, {}]


def test_an_unresolved_ca_file_placeholder_is_unset(clock):
    seen = []

    class C:
        def escape(self, sid, timeout_s=None):
            pass

    def factory(base, key_file, **options):
        seen.append(options)
        return C()

    placeholder = "${user_config.ca_file}"
    hook.main(["escape", "--ca-file", placeholder], stdin=stdin_of({"session_id": "s1"}), stderr=Out(),
              env={"CLAUDE_PLUGIN_OPTION_CA_FILE": placeholder}, client_factory=factory, clock=clock)
    hook.main(["escape"], stdin=stdin_of({"session_id": "s1"}), stderr=Out(),
              env={"CLAUDE_PLUGIN_OPTION_CA_FILE": placeholder}, client_factory=factory, clock=clock)
    assert seen == [{}, {}]
