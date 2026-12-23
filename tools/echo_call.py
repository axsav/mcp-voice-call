#!/usr/bin/env python3
"""Echo call: the smallest possible agent for the voice call server's REST API.

Usage: python tools/echo_call.py [server-url] [--key-file data/client.key] [--minutes N]

The key is read from a file (never from the command line) and never printed. The script creates a call, prints its
open_url (open it in the browser; it works once, within a minute) and its join_url (for a page that was closed),
waits for the user to answer, says "Echo test. Say something.", then repeats every utterance back ("You said: ...")
until the call ends, Ctrl-C (it sends DELETE first) or the time limit: --minutes N, 1 to 31, default 10. A silent
call ends by itself at 30 minutes, so the long check uses --minutes 31. It beats the server's heartbeat every 5 s.
Standard library only (Python 3.8+).
"""
import argparse
import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

DEFAULT_URL = "http://127.0.0.1:8765"
DEFAULT_KEY_FILE = "data/client.key"
DEFAULT_MINUTES, MAX_MINUTES = 10, 31   # the whole call; the server ends a call at 30 minutes on its own
SAY_MAX_CHARS = 1000    # the server's limit for one say (Settings.say_max_chars)
ECHO_PREFIX = "You said: "
WAIT_S = 25             # long-poll seconds (the server allows 0-30)
HEARTBEAT_S = 5         # the server ends a call after 15 s without one
GREETING = "Echo test. Say something."


class ApiError(Exception):
    pass


def read_key(path: str) -> str:
    try:
        with open(path, encoding="ascii") as f:
            key = f.read().strip()
    except (OSError, UnicodeDecodeError) as e:
        raise ApiError(f"cannot read the key file {path}: {type(e).__name__}") from None
    if not key:
        raise ApiError(f"the key file {path} is empty")
    return key


class Api:
    def __init__(self, base: str, key: str):
        self.base = base.rstrip("/")
        self._key = key

    def call(self, method: str, path: str, body=None, timeout: float = 60):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Authorization", "Bearer " + self._key)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as res:
                raw = res.read()
        except urllib.error.HTTPError as e:
            # The error body is the server's JSON error; it never holds the key.
            raise ApiError(f"HTTP {e.code} on {method} {path.split('?')[0]}: "
                           f"{e.read(2000).decode('utf-8', 'replace')}") from None
        except (urllib.error.URLError, OSError) as e:
            raise ApiError("{} {} failed: {}".format(method, path.split("?")[0], getattr(e, "reason", e))) from None
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            raise ApiError("{} {} answered with a body that is not JSON (is this the server's address?)".format(method, path.split("?")[0])) from None

    def heartbeats(self, call_id: str) -> "threading.Event":
        """Beat every HEARTBEAT_S in a thread until the returned event is set."""
        stop = threading.Event()

        def beat():
            while not stop.wait(HEARTBEAT_S):
                try:
                    self.call("POST", f"/v1/calls/{call_id}/heartbeat", timeout=4)
                except ApiError:
                    pass  # the call ended, or the server is gone: the main loop finds out

        threading.Thread(target=beat, daemon=True).start()
        return stop


def say(api: Api, call_id: str, text: str) -> dict:
    r = api.call("POST", f"/v1/calls/{call_id}/say", {"text": text}, timeout=120)
    print("  say: status={} first_audio_ms={}".format(r.get("status"), r.get("first_audio_ms")), flush=True)
    return r


def minutes_arg(text: str) -> int:
    try:
        n = int(text)
    except ValueError:
        n = 0
    if not 1 <= n <= MAX_MINUTES:
        raise argparse.ArgumentTypeError(f"must be a whole number from 1 to {MAX_MINUTES}")
    return n


def main() -> int:
    p = argparse.ArgumentParser(description="Echo call: the smallest possible agent for the voice call server.")
    p.add_argument("url", nargs="?", default=DEFAULT_URL, help=f"the server's address (default {DEFAULT_URL})")
    p.add_argument("--key-file", default=DEFAULT_KEY_FILE, help=f"file holding the API key (default {DEFAULT_KEY_FILE})")
    p.add_argument("--minutes", type=minutes_arg, default=DEFAULT_MINUTES,
                   help=f"hang up after this many minutes, 1 to {MAX_MINUTES} (default {DEFAULT_MINUTES})")
    args = p.parse_args()
    limit_s = args.minutes * 60
    call_id, stop = None, None
    try:
        api = Api(args.url, read_key(args.key_file))
        caller = "{} - echo test".format(socket.gethostname().split(".")[0])
        deadline = time.monotonic() + limit_s
        made = api.call("POST", "/v1/calls", {"caller": caller, "reason": "Echo test of the voice call"})
        call_id = made["id"]
        stop = api.heartbeats(call_id)
        print("call {} ringing, expires {}".format(call_id, made.get("join_expires_at")))
        print("open_url: {}".format(made["open_url"]))
        print("join_url: {}".format(made["join_url"]), flush=True)

        status = "ringing"
        while status == "ringing":
            if time.monotonic() > deadline:
                raise ApiError(f"nobody answered within {limit_s} s")
            info = api.call("GET", f"/v1/calls/{call_id}?wait={WAIT_S}", timeout=WAIT_S + 30)
            status = info["status"]
        print(f"status: {status}", flush=True)
        if status == "ended":
            print("ended: {}".format(info.get("ended_reason")), flush=True)
            call_id = None
            return 1

        say(api, call_id, GREETING)
        after = 0
        while time.monotonic() < deadline:
            r = api.call("GET", f"/v1/calls/{call_id}/listen?after={after}&wait={WAIT_S}", timeout=WAIT_S + 30)
            if r["status"] == "ended":
                print("ended: {}".format(r.get("reason")), flush=True)
                call_id = None
                return 0
            for u in r.get("items", []):
                after = max(after, u["seq"])
                print(f"heard #{u['seq']} [{u['language']}] stt_ms={u['stt_ms']}: {u['text']}", flush=True)
                say(api, call_id, ECHO_PREFIX + u["text"][:SAY_MAX_CHARS - len(ECHO_PREFIX)])
        print(f"{args.minutes} minutes are up", flush=True)
        return 0
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
    except (ApiError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        if stop is not None:
            stop.set()
        if call_id is not None:
            try:
                api.call("DELETE", "/v1/calls/" + call_id, timeout=10)
                print("call ended", flush=True)
            except (ApiError, KeyboardInterrupt) as e:
                print(f"could not end the call: {e}", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
