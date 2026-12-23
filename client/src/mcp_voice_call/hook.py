"""mcp-voice-call-hook: the commands Claude Code hooks run (watch, rearm, escape, prompt, adopt).

A hook never prints to stdout and never shows a traceback: whatever goes wrong, it exits 0 quietly. Only a wake exits
2, with the wake text on stderr, which Claude Code shows to the model.
"""

import contextlib
import json
import os
import re
import sys
import time

from mcp_voice_call.__main__ import DEFAULT_SERVER
from mcp_voice_call.api import FileKeyClient, ServerError, unset_if_blank
from mcp_voice_call.owner import claude_pid
from mcp_voice_call.texts import wake_text

_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_SESSION = re.compile(r"[A-Za-z0-9_-]{1,128}")
WAIT_S = 30
LIMIT_S = 1900  # a call lasts at most 30 minutes
RETRY_PAUSE_S = 2
MAX_UNREACHABLE = 3
NOTICE_TIMEOUT_S = 3.0


def call_id_from(tool_response):
    """The first call_id in a tool response, whatever its envelope: dicts and lists are walked, a string is tried as
    JSON. None when there is none."""
    stack = [tool_response]
    seen = 0
    while stack and seen < 1000:
        seen += 1
        node = stack.pop(0)
        if isinstance(node, str):
            if "call_id" not in node:
                continue
            try:
                stack.append(json.loads(node))
            except ValueError:
                pass
        elif isinstance(node, dict):
            value = node.get("call_id")
            if isinstance(value, str) and _ID.fullmatch(value):
                return value
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return None


def _write(stderr, text):
    data = (text + "\n").encode("utf-8")
    buffer = getattr(stderr, "buffer", None)
    if buffer is not None:
        buffer.write(data)
        buffer.flush()
    else:
        stderr.write(data.decode("utf-8"))
        stderr.flush()


def _read_input(stdin):
    buffer = getattr(stdin, "buffer", None)
    raw = buffer.read() if buffer is not None else stdin.read()
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}


def _wait(client, session_id, stderr, clock, sleep):
    started = clock()
    unreachable = 0
    while clock() - started < LIMIT_S:
        try:
            reply = client.wake(session_id, WAIT_S)
        except ServerError as e:
            if e.status == 404:
                return 0
            if e.kind in ("unreachable", "timeout"):
                unreachable += 1
                if unreachable >= MAX_UNREACHABLE:
                    return 0
                sleep(RETRY_PAUSE_S)
                continue
            return 0
        unreachable = 0
        status = reply.get("status") if isinstance(reply, dict) else None
        if status == "wake":
            _write(stderr, wake_text(reply.get("items") or []))
            return 2
        if status != "none":  # superseded, ended, or anything unknown
            return 0
    return 0


def _run(argv, stdin, stderr, env, client_factory, clock, sleep, owner_of):
    if not argv or argv[0] not in ("watch", "rearm", "escape", "prompt", "adopt"):
        return 0
    command, rest = argv[0], argv[1:]
    options = {}
    for flag in ("--key-file", "--server", "--ca-file"):
        if flag in rest and rest.index(flag) + 1 < len(rest):
            options[flag] = rest[rest.index(flag) + 1]
    key_file = options.get("--key-file") or env.get("CLAUDE_PLUGIN_OPTION_KEY_FILE")
    server = options.get("--server") or env.get("CLAUDE_PLUGIN_OPTION_SERVER_URL") or DEFAULT_SERVER
    ca_file = unset_if_blank(options.get("--ca-file")) or unset_if_blank(env.get("CLAUDE_PLUGIN_OPTION_CA_FILE"))
    factory_options = {"ca_file": ca_file} if ca_file else {}  # a plugin option left empty is not set
    data = _read_input(stdin)
    session_id = data.get("session_id")
    if not isinstance(session_id, str) or not _SESSION.fullmatch(session_id):
        return 0
    call_id = None
    if command == "watch":
        call_id = call_id_from(data.get("tool_response"))
        if call_id is None:
            return 0
    if command == "adopt":  # a new session of the same Claude Code process takes over its call
        owner = owner_of()
        if owner is None:
            return 0
        client = client_factory(server, key_file, **factory_options)
        client.adopt(session_id, owner, NOTICE_TIMEOUT_S)  # 404 or any error: exit 0 at once (main catches it)
        return _wait(client, session_id, stderr, clock, sleep)  # the adopted session needs its own watcher now
    client = client_factory(server, key_file, **factory_options)
    if command == "escape":
        client.escape(session_id, NOTICE_TIMEOUT_S)
        return 0
    if command == "prompt":
        # A turn Claude Code starts itself (the wake) begins with <task-notification>; only typed prompts are reported.
        prompt = data.get("prompt")
        if isinstance(prompt, str) and not prompt.lstrip().startswith("<task-notification>"):
            with contextlib.suppress(Exception):  # best effort; the wait below still runs
                client.typed(session_id, NOTICE_TIMEOUT_S)
    if command == "watch":
        client.bind(call_id, session_id)
    return _wait(client, session_id, stderr, clock, sleep)


def main(argv=None, *, stdin=None, stderr=None, env=None, client_factory=FileKeyClient, clock=time.monotonic,
         sleep=time.sleep, owner_of=claude_pid):
    argv = sys.argv[1:] if argv is None else argv
    stdin = sys.stdin if stdin is None else stdin
    stderr = sys.stderr if stderr is None else stderr
    env = os.environ if env is None else env
    try:
        return _run(argv, stdin, stderr, env, client_factory, clock, sleep, owner_of)
    except BaseException:  # noqa: BLE001 - a hook must never fail loudly
        return 0


if __name__ == "__main__":
    sys.exit(main())
