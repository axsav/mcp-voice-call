"""The command mcp-voice-call: serves MCP on stdio and lets an agent phone its user.

No option takes a secret: the key is read from the file named by --key-file.
"""

from __future__ import annotations

import argparse
import datetime
import json
import signal
import sys
import threading

from mcp_voice_call import __version__
from mcp_voice_call.api import FileKeyClient
from mcp_voice_call.calls import CallDesk
from mcp_voice_call.heartbeat import Heartbeat
from mcp_voice_call.opener import open_page
from mcp_voice_call.owner import claude_pid
from mcp_voice_call.server import CLOSE_WAIT_S, serve

PROG = "mcp-voice-call"
DEFAULT_SERVER = "http://127.0.0.1:8765"


class _JsonLog:
    def __init__(self, stream):
        self._stream = stream
        self._lock = threading.Lock()
        self._closed = False

    def __call__(self, event):
        now = datetime.datetime.now(datetime.timezone.utc)
        entry = {"ts": now.isoformat(timespec="milliseconds").replace("+00:00", "Z"), "level": "info",
                 "service": PROG}
        entry.update(event)
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with self._lock:
            if self._closed:
                return
            try:
                self._stream.write(line)
                self._stream.flush()
            except (OSError, ValueError):  # stderr is gone or closed: the log is lost, the call goes on
                pass

    def close(self, wait_s=CLOSE_WAIT_S):
        """Waits (wait_s at most) for a line being written, then drops later lines. A daemon thread still inside a
        write when the interpreter shuts down keeps the stream's lock, and Python then aborts the process."""
        held = self._lock.acquire(timeout=wait_s)
        self._closed = True
        if held:
            self._lock.release()


def json_logger(stream):
    """A log callable that writes each event as one JSON line: the event's fields plus ts (UTC, milliseconds, Z).
    close() before the process exits."""
    return _JsonLog(stream)


def _parser():
    parser = argparse.ArgumentParser(prog=PROG, allow_abbrev=False, description="MCP server that lets an agent phone its user.")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--key-file", required=True, metavar="PATH", help="file holding the API key")
    parser.add_argument("--server", default=DEFAULT_SERVER, metavar="URL", help=f"server URL (default {DEFAULT_SERVER})")
    parser.add_argument("--ca-file", default=None, metavar="PATH",
                        help="root certificate of a server on another computer (the root.crt from its setup page)")
    return parser


_STOP_SIGNALS = tuple(getattr(signal, name) for name in ("SIGTERM", "SIGINT", "SIGHUP") if hasattr(signal, name))


def _stop_on_signal(signum, frame):
    # One shot: a second signal must not interrupt the hang-up on the way out.
    for sig in _STOP_SIGNALS:
        signal.signal(sig, signal.SIG_IGN)
    # serve() closes the desk (ending a live call) on the way out of its read loop.
    raise SystemExit(0)


def main(argv=None) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as e:  # --version exits 0 inside argparse; a refused option exits 2 and stays an exit
        if e.code == 0:
            return 0
        raise
    log = json_logger(sys.stderr)
    # A key file that is missing or wrong does not stop start-up: the client still answers, and the first tool
    # call says what is wrong with the file
    # (the same goes for a ca_file that is missing or not a certificate).
    client = FileKeyClient(args.server, args.key_file, ca_file=args.ca_file)
    try:
        owner_pid = claude_pid()  # once: the Claude Code process that owns the calls this client places
    except Exception:  # noqa: BLE001 - no owner is fine; start-up never fails on it
        owner_pid = None
    desk = CallDesk(client, opener=open_page, heartbeat=Heartbeat(client), log=log, owner_pid=owner_pid)
    for sig in _STOP_SIGNALS:  # SIGHUP: a closed terminal or a dropped SSH session
        signal.signal(sig, _stop_on_signal)
    try:
        return serve(sys.stdin.buffer, sys.stdout.buffer, desk, version=__version__, log=log)
    finally:
        log.close()


if __name__ == "__main__":
    sys.exit(main())
