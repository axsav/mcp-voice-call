#!/usr/bin/env python3
"""Loopback smoke test of the running stack: the agent speaks, a fake phone plays it back, the agent must hear it.

Usage: uv run --with websockets --with numpy tools/smoke.py [server-url] [--key-file data/client.key]

With the stack up (docker compose up -d, all services healthy): creates a call, lets tools/fake_phone.py join and
answer with --echo, says "The quick brown fox jumps over the lazy dog." and passes if `listen` returns text with at
least 7 of those 9 words. Prints one PASS or FAIL line with stt_ms (listening) and first_audio_ms (speaking).
The fake phone gets its link on stdin, so the call's secret never appears in a process list.
"""
import argparse
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

from echo_call import DEFAULT_KEY_FILE, DEFAULT_URL, Api, ApiError, read_key

SENTENCE = "The quick brown fox jumps over the lazy dog."
NEEDED = 7
ANSWER_WAIT_S = 30      # the fake phone joins at once; this is only slack
LISTEN_TOTAL_S = 75     # the agent waits this long in all for the played-back sentence
PHONE = Path(__file__).with_name("fake_phone.py")


def words(text: str) -> list:
    return re.findall(r"[a-z']+", text.lower())


def matched(heard: str) -> int:
    """How many of the sentence's 9 words are in what was heard; a repeated word (the, the) counts as often as it
    occurs in both."""
    return sum((Counter(words(SENTENCE)) & Counter(words(heard))).values())


def run(args) -> "tuple[bool, str]":
    api = Api(args.url, read_key(args.key_file))
    made = api.call("POST", "/v1/calls", {"caller": "smoke test", "reason": "Loopback smoke test"})
    call_id = made["id"]
    stop = api.heartbeats(call_id)
    phone = None
    # the folder outlives the phone: it writes the agent's audio there as it exits, after the hang-up below
    with tempfile.TemporaryDirectory() as tmp:
        try:
            phone = subprocess.Popen([sys.executable, str(PHONE), "-", "--echo", "--out", str(Path(tmp) / "agent.wav"),
                                      "--timeout", "120"], stdin=subprocess.PIPE, text=True)
            phone.stdin.write(made["open_url"] + "\n")
            phone.stdin.close()
            status = "ringing"
            end = time.monotonic() + ANSWER_WAIT_S
            while status == "ringing" and time.monotonic() < end:
                status = api.call("GET", f"/v1/calls/{call_id}?wait=5", timeout=40)["status"]
            if status != "active":
                return False, f"the fake phone did not answer (status {status})"
            said = api.call("POST", f"/v1/calls/{call_id}/say", {"text": SENTENCE}, timeout=120)
            if said.get("status") != "spoken":
                return False, "the say ended as {}, not spoken".format(said.get("status"))
            first_audio_ms = said.get("first_audio_ms")

            after, heard, stt_ms, end = 0, [], 0, time.monotonic() + LISTEN_TOTAL_S
            while time.monotonic() < end and matched(" ".join(heard)) < NEEDED:
                r = api.call("GET", f"/v1/calls/{call_id}/listen?after={after}&wait=25", timeout=60)
                if r["status"] == "ended":
                    return False, "the call ended ({}) before anything was heard".format(r.get("reason"))
                for u in r.get("items", []):
                    after = max(after, u["seq"])
                    heard.append(u["text"])
                    stt_ms += u.get("stt_ms") or 0
            n = matched(" ".join(heard))
            detail = f"words={n}/{len(words(SENTENCE))} stt_ms={stt_ms} first_audio_ms={first_audio_ms}"
            if n < NEEDED:
                return False, "{} heard={!r}".format(detail, " ".join(heard))
            return True, detail
        finally:
            stop.set()
            try:
                api.call("DELETE", "/v1/calls/" + call_id, timeout=10)
            except ApiError:
                pass
            if phone is not None:
                try:
                    phone.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    phone.kill()
                    phone.wait()


def main() -> int:
    p = argparse.ArgumentParser(description="Loopback smoke test of the running stack.")
    p.add_argument("url", nargs="?", default=DEFAULT_URL, help=f"the server's address (default {DEFAULT_URL})")
    p.add_argument("--key-file", default=DEFAULT_KEY_FILE, help=f"file holding the API key (default {DEFAULT_KEY_FILE})")
    args = p.parse_args()
    try:
        ok, detail = run(args)
    except KeyboardInterrupt:
        print("FAIL interrupted")
        return 130
    except (ApiError, OSError, KeyError) as e:
        ok, detail = False, f"{type(e).__name__}: {e}"
    print("{} smoke: {}".format("PASS" if ok else "FAIL", detail))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
