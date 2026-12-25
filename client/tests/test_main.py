import io
import json
import os
import signal
import subprocess
import sys
import threading
import time

import pytest
from mcp_voice_call import __main__, __version__
from mcp_voice_call.__main__ import json_logger, main

from tests.conftest import ID, KEY, page_urls

# The child never opens a real browser: its opener is replaced before the command is imported.
CHILD = ("import sys; import mcp_voice_call.opener as o; o.open_page = lambda url: False; "
         "from mcp_voice_call.__main__ import main; sys.exit(main(sys.argv[1:]))")
IS_WINDOWS = os.name == "nt"


def test_version(capsys):
    assert main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == __version__


def test_the_key_file_is_required(capsys):
    with pytest.raises(SystemExit) as exc:
        main([])
    assert exc.value.code == 2
    assert "--key-file" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["--key", "x"], ["--key=x"], ["--token", "x"]])
def test_no_option_takes_a_secret(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 2
    assert "x" not in capsys.readouterr().out


def test_the_logger_writes_one_json_object_per_event_with_ts_level_and_service():
    stream = io.StringIO()
    log = json_logger(stream)
    log({"level": "warning", "event": "server.error", "call_id": "abc", "kind": "timeout"})
    log({"event": "rpc.parse"})  # no level: info
    first, second = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert first["level"] == "warning" and first["call_id"] == "abc" and first["kind"] == "timeout"
    assert second["level"] == "info" and second["event"] == "rpc.parse"
    for entry in (first, second):
        assert entry["service"] == "mcp-voice-call"
        assert entry["ts"].endswith("Z") and len(entry["ts"]) == len("2026-11-27T10:00:00.000Z")


def test_the_logger_swallows_write_errors():
    stream = io.StringIO()
    stream.close()  # writing raises ValueError
    json_logger(stream)({"event": "call.created"})

    class Gone:
        def write(self, text):
            raise BrokenPipeError(32, "Broken pipe")

        def flush(self):
            raise BrokenPipeError(32, "Broken pipe")

    json_logger(Gone())({"event": "call.created"})


def test_closing_the_logger_waits_for_a_line_being_written_and_drops_later_lines():
    entered, release = threading.Event(), threading.Event()

    class Slow(io.StringIO):
        def write(self, text):
            entered.set()
            release.wait(5)
            return super().write(text)

    stream = Slow()
    log = json_logger(stream)
    writer = threading.Thread(target=log, args=({"event": "first"},))
    writer.start()
    assert entered.wait(5)
    closed = threading.Event()
    closer = threading.Thread(target=lambda: (log.close(), closed.set()))
    closer.start()
    assert not closed.wait(0.2)  # held up by the line in progress
    release.set()
    assert closed.wait(5)
    writer.join(5)
    closer.join(5)
    log({"event": "second"})
    assert [json.loads(line)["event"] for line in stream.getvalue().splitlines()] == ["first"]


def test_closing_the_logger_gives_up_on_a_stuck_line():
    log = json_logger(io.StringIO())
    log._lock.acquire()  # a writer that never finishes
    t0 = time.monotonic()
    log.close(wait_s=0.2)
    assert time.monotonic() - t0 < 2
    log._lock.release()
    log({"event": "late"})  # dropped, not raised


def test_shutdown_is_one_shot():
    stop = [signal.SIGTERM, signal.SIGINT]
    saved = {sig: signal.getsignal(sig) for sig in __main__._STOP_SIGNALS}
    try:
        with pytest.raises(SystemExit) as exc:
            __main__._stop_on_signal(signal.SIGTERM, None)
        assert exc.value.code == 0
        assert all(signal.getsignal(sig) == signal.SIG_IGN for sig in stop)  # a second signal is ignored
    finally:
        for sig, handler in saved.items():
            signal.signal(sig, handler)


# --- the real command in a child process ---------------------------------------------------------------------------

def _read_line(stream, proc, *, timeout_s):
    """One line from the child's stdout, or a test failure (after killing the child) when none arrives in time."""
    got = []
    reader = threading.Thread(target=lambda: got.append(stream.readline()), daemon=True)
    reader.start()
    reader.join(timeout_s)
    if reader.is_alive() or not got or not got[0]:
        proc.kill()
        proc.wait(timeout=10)
        reader.join(5)
        pytest.fail(f"the client wrote no line to stdout within {timeout_s} s")
    return got[0]


def _child_env():
    env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _start(tmp_path, server_url, key_file, *extra):
    err = open(tmp_path / "stderr.log", "wb")  # noqa: SIM115 - closed by _stop
    proc = subprocess.Popen([sys.executable, "-c", CHILD, "--key-file", key_file, "--server", server_url, *extra],
                            env=_child_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err)
    return proc, err


def _stop(proc, err):
    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=10)
    for stream in (proc.stdin, proc.stdout):
        stream.close()
    err.close()


def _send(proc, message):
    proc.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
    proc.stdin.flush()


def _call(n, name, **arguments):
    return {"jsonrpc": "2.0", "id": n, "method": "tools/call", "params": {"name": name, "arguments": arguments}}


def _tool_result(proc):
    reply = json.loads(_read_line(proc.stdout, proc, timeout_s=10))
    return json.loads(reply["result"]["content"][0]["text"])


def test_server_down_failed_plain_detail(tmp_path, key_file, closed_port):
    proc, err = _start(tmp_path, closed_port, key_file)
    try:
        _send(proc, _call(1, "call_user", caller="cp", opening="Hello."))
        assert _tool_result(proc) == {"call": "failed", "detail": f"the voice server is not running at {closed_port}"}
        proc.stdin.close()
        assert proc.wait(timeout=10) == 0
    finally:
        _stop(proc, err)


@pytest.mark.parametrize("problem", ["missing", "empty", "not a key"])
def test_a_bad_key_file_does_not_stop_start_up(tmp_path, closed_port, problem):
    path = tmp_path / "client.key"
    if problem == "empty":
        path.write_text("", encoding="utf-8")
    if problem == "not a key":
        path.write_text("private-words-in-the-file", encoding="utf-8")
    proc, err = _start(tmp_path, closed_port, str(path))
    try:
        _send(proc, {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
        assert json.loads(_read_line(proc.stdout, proc, timeout_s=10))["result"]["serverInfo"]["name"] == "mcp-voice-call"
        _send(proc, _call(1, "call_user", caller="cp", opening="Hello."))
        result = _tool_result(proc)
        assert result["call"] == "failed" and problem in result["detail"] and str(path) in result["detail"]
        assert "private-words" not in result["detail"]
        proc.stdin.close()
        assert proc.wait(timeout=10) == 0
        assert "private-words" not in (tmp_path / "stderr.log").read_text(encoding="utf-8", errors="replace")
    finally:
        _stop(proc, err)


def _wait_for(condition, timeout_s):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


def _script_call(http, state):
    http.reply("POST", "/v1/calls", 201, {"id": ID, "status": "ringing", "join_url": page_urls(http.url)[0],
                                        "open_url": page_urls(http.url)[1]})
    http.reply("DELETE", f"/v1/calls/{ID}", 204)
    http.reply("POST", f"/v1/calls/{ID}/heartbeat", 204)
    if state == "listening":  # answered at once; the listen long poll is held by the server
        http.reply("GET", f"/v1/calls/{ID}", 200, {"id": ID, "status": "active"})
        http.reply("POST", f"/v1/calls/{ID}/say", 200, {"status": "spoken", "first_audio_ms": 90})
        http.reply("GET", f"/v1/calls/{ID}/listen", 200, {"status": "silence"}, delay_s=8)


def _place_call(proc, http, state):
    _send(proc, _call(1, "call_user", caller="cp", opening="Hello."))
    result = _tool_result(proc)
    assert result["call"] == "ringing" and result["page"] == "not_opened"
    if state == "listening":
        _send(proc, _call(2, "listen", wait_s=30))
        assert _wait_for(lambda: any(r.path.startswith(f"/v1/calls/{ID}/listen") for r in http.requests), 5)


def _deleted(http):
    # the client hangs up saying its session closed, so the page reads "The agent's session closed"
    return ("DELETE", f"/v1/calls/{ID}?reason=agent_gone") in [(r.method, r.path) for r in http.requests]


@pytest.mark.parametrize("state", ["ringing", "listening"])
def test_stdin_eof_hangs_up(http, tmp_path, key_file, state):
    _script_call(http, state)
    proc, err = _start(tmp_path, http.url, key_file)
    try:
        _place_call(proc, http, state)
        t0 = time.monotonic()
        proc.stdin.close()
        assert proc.wait(timeout=5) == 0
        assert time.monotonic() - t0 < 5
        assert _deleted(http)
    finally:
        _stop(proc, err)


@pytest.mark.skipif(IS_WINDOWS, reason="Windows cannot deliver a catchable signal to a child process")
@pytest.mark.parametrize("state", ["ringing", "listening"])
@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_hangs_up_the_call_and_exits_0(http, tmp_path, key_file, sig, state):
    _script_call(http, state)
    proc, err = _start(tmp_path, http.url, key_file)
    try:
        _place_call(proc, http, state)
        t0 = time.monotonic()
        proc.send_signal(sig)
        assert proc.wait(timeout=5) == 0
        assert time.monotonic() - t0 < 5
        assert _deleted(http)
        assert proc.stdout.read() == b""  # nothing but the replies already read
    finally:
        _stop(proc, err)


def test_a_live_call_sends_heartbeats_with_the_key(http, tmp_path, key_file):
    _script_call(http, "ringing")
    proc, err = _start(tmp_path, http.url, key_file)
    try:
        _place_call(proc, http, "ringing")
        assert _wait_for(lambda: any(r.path.endswith("/heartbeat") for r in http.requests), 12)
        beat = next(r for r in http.requests if r.path.endswith("/heartbeat"))
        assert beat.method == "POST" and beat.headers["Authorization"] == "Bearer " + KEY
        proc.stdin.close()
        assert proc.wait(timeout=5) == 0
    finally:
        _stop(proc, err)


@pytest.mark.parametrize("problem", ["missing", "not a cert"])
def test_a_bad_ca_file_does_not_stop_start_up(tmp_path, closed_port, key_file, problem):
    path = tmp_path / "root.crt"
    if problem == "not a cert":
        path.write_text("private-words-in-the-file", encoding="utf-8")
    proc, err = _start(tmp_path, closed_port, key_file, "--ca-file", str(path))
    try:
        _send(proc, {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
        assert json.loads(_read_line(proc.stdout, proc, timeout_s=10))["result"]["serverInfo"]["name"] == "mcp-voice-call"
        _send(proc, _call(1, "call_user", caller="cp", opening="Hello."))
        result = _tool_result(proc)
        assert result["call"] == "failed" and "ca_file" in result["detail"] and str(path) in result["detail"]
        assert "private-words" not in result["detail"]
        proc.stdin.close()
        assert proc.wait(timeout=10) == 0
    finally:
        _stop(proc, err)


# stdout holds its lock for 1.5 s after each write, as a busy machine can: the reply is out, the writer not yet done
SLOW_STDOUT_CHILD = (
    "import io, os, sys, time\n"
    "class Slow(io.RawIOBase):\n"
    "    def writable(self): return True\n"
    "    def write(self, b):\n"
    "        n = os.write(1, bytes(b)); time.sleep(1.5); return n\n"
    "sys.stdout = io.TextIOWrapper(io.BufferedWriter(Slow()), encoding='utf-8')\n"
    + CHILD.replace("; ", "\n"))


def test_input_closing_while_a_reply_is_still_being_written_exits_0(tmp_path, key_file, closed_port):
    err = open(tmp_path / "stderr.log", "wb")  # noqa: SIM115 - closed by _stop
    proc = subprocess.Popen([sys.executable, "-c", SLOW_STDOUT_CHILD, "--key-file", key_file, "--server", closed_port],
                            env=_child_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err)
    try:
        _send(proc, _call(1, "call_user", caller="cp", opening="Hello."))
        assert _tool_result(proc)["call"] == "failed"
        proc.stdin.close()  # at once: the tool worker is still inside its write
        assert proc.wait(timeout=10) == 0
        assert "Fatal Python error" not in (tmp_path / "stderr.log").read_text(encoding="utf-8", errors="replace")
    finally:
        _stop(proc, err)


def test_an_unresolved_ca_file_placeholder_does_not_break_calls(tmp_path, closed_port, key_file):
    proc, err = _start(tmp_path, closed_port, key_file, "--ca-file=${user_config.ca_file}")
    try:
        _send(proc, _call(1, "call_user", caller="cp", opening="Hello."))
        assert _tool_result(proc) == {"call": "failed", "detail": f"the voice server is not running at {closed_port}"}
        proc.stdin.close()
        assert proc.wait(timeout=10) == 0
    finally:
        _stop(proc, err)
