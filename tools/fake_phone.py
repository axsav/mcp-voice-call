#!/usr/bin/env python3
"""Fake phone: speaks the call page's socket protocol, for tests without a browser or a person.

Usage: uv run --with websockets --with numpy tools/fake_phone.py <link | -> [--say file.wav] [--echo]
                                                                          [--out agent.wav] [--timeout S]

  <link>      the open_url or join_url of a call (http://127.0.0.1:8765/call/#<id>.<secret> or
              .../call/#open.<id>.<ticket>). Given here, the secret is visible in `ps` and in shell history: prefer
              "-", which reads the link from stdin (one line).
  --say       play a 16 kHz mono 16-bit WAV as the microphone (640-byte frames, one per 20 ms), then 2 s of silence;
              it starts after the agent's first turn (agent_speaking, then listening): audio that overlaps the agent's
              speech is passed on, marked as said over it; echo of the agent's own words is dropped
  --echo      when the agent stops speaking, wait 0.5 s and play back what was received (24 kHz resampled to 16 kHz)
              as the microphone, once: the loopback the smoke test uses
  --out       where the agent's audio is written (24 kHz mono 16-bit WAV), default agent.wav
  --timeout   give up after this many seconds (default 180)

On Ctrl-C and on --timeout it sends "hangup" before it closes the socket, so the call does not stay live.
Prints every state, transcript and notice; exits 0 when the call ends.
"""
import argparse
import asyncio
import json
import re
import sys
import time
import urllib.parse
import wave
from collections import deque

FRAME_BYTES = 640            # 320 samples of 16 kHz, 16 bit: 20 ms
FRAME_S = 0.02
TAIL_SILENCE_S = 2.0
ECHO_GUARD_WAIT_S = 0.5      # the server keeps the microphone gated 300 ms after the agent's last sample
AGENT_RATE, MIC_RATE = 24000, 16000
ID, TOKEN = r"[A-Za-z0-9_-]{22}", r"[A-Za-z0-9_-]{43}"
LINK = re.compile(rf"^(?:(open)\.)?({ID})\.({TOKEN})$")
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}


def parse_link(text: str):
    """(socket url, call id, hello message) for an open or join link, like the call page does it; raises ValueError."""
    u = urllib.parse.urlsplit(text.strip())
    m = LINK.match(u.fragment)
    if not u.hostname or not m:
        raise ValueError("not a call link: expected http://<host>/call/#<id>.<secret> or #open.<id>.<ticket>")
    if u.scheme == "https":
        scheme = "wss"
    elif u.scheme == "http" and u.hostname in LOOPBACK_HOSTS:
        scheme = "ws"
    else:
        raise ValueError("the call's secret never goes in cleartext beyond this machine: use a loopback or https link")
    opened, call_id, token = m.groups()
    hello = {"type": "open", "ticket": token} if opened else {"type": "join", "secret": token}
    return f"{scheme}://{u.netloc}/v1/calls/{call_id}/ws", call_id, hello


def frames_of(pcm: bytes):
    """640-byte frames; the last one is padded with silence."""
    return [pcm[i:i + FRAME_BYTES].ljust(FRAME_BYTES, b"\0") for i in range(0, len(pcm), FRAME_BYTES)]


def resample_24k_to_16k(pcm: bytes) -> bytes:
    import numpy as np
    x = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype="<i2").astype(np.float32)
    if x.size < 3:
        return b""
    x = np.convolve(x, np.ones(3, dtype=np.float32) / 3, mode="same")   # crude low-pass before taking every 1.5th sample
    n = int(x.size * MIC_RATE / AGENT_RATE)
    y = np.interp(np.arange(n) * (AGENT_RATE / MIC_RATE), np.arange(x.size), x)
    return np.clip(y, -32768, 32767).astype("<i2").tobytes()


def read_wav(path: str) -> bytes:
    try:
        with wave.open(path, "rb") as w:
            if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (MIC_RATE, 1, 2):
                raise ValueError(f"{path} must be a 16 kHz mono 16-bit PCM WAV")
            return w.readframes(w.getnframes())
    except (wave.Error, EOFError):
        raise ValueError(f"{path} is not a readable WAV file (need 16 kHz mono 16-bit PCM)") from None


def write_wav(path: str, pcm: bytes) -> None:
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(AGENT_RATE)
        w.writeframes(pcm)


class Phone:
    def __init__(self, args, url: str, hello: dict, say_pcm):
        self.args, self.url, self.hello, self.say_pcm = args, url, hello, say_pcm
        self.mic = deque()                # frames waiting to be sent in place of silence
        self.received = bytearray()       # the agent's audio since the last replay
        self.all_audio = bytearray()
        self.state = None
        self.spoke = False                # saw agent_speaking since the last listening
        self.said = False
        self.echoed = False
        self.exit_code = None
        self.ws = None
        self.tasks = set()

    def later(self, coro):
        t = asyncio.ensure_future(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)

    async def run(self) -> int:
        import websockets
        async with websockets.connect(self.url, max_size=1 << 17, ping_interval=None) as ws:
            self.ws = ws
            await ws.send(json.dumps(self.hello))
            try:
                async for message in ws:
                    await self.on_message(message)
                    if self.exit_code is not None:
                        break
            except asyncio.CancelledError:
                await self.hangup()   # Ctrl-C or --timeout: end the call instead of leaving it live
                raise
            except websockets.ConnectionClosed as e:
                if self.exit_code is None:
                    print(f"socket closed: code={e.code}", file=sys.stderr)
                    self.exit_code = 1
            finally:
                for t in list(self.tasks):
                    t.cancel()
        if self.exit_code is None:
            print("socket closed before the call ended", file=sys.stderr)
            self.exit_code = 1
        return self.exit_code

    async def hangup(self) -> None:
        try:
            await asyncio.wait_for(self.ws.send(json.dumps({"type": "hangup"})), 2)
            print("hangup sent", flush=True)
        except Exception as e:  # noqa: BLE001 - best effort; the socket may be gone already
            print(f"hangup not sent: {type(e).__name__}", file=sys.stderr)

    async def on_message(self, message) -> None:
        if isinstance(message, (bytes, bytearray)):
            self.received += message
            self.all_audio += message
            return
        m = json.loads(message)
        kind = m.get("type")
        if kind == "joined":
            print("joined", flush=True)  # the caller and reason are not printed: they are the agent's own text
            await self.ws.send(json.dumps({"type": "answer"}))
            self.later(self.pump())
        elif kind == "error":
            print("error from the server: {}".format(m.get("code")), file=sys.stderr)
            self.exit_code = 1
        elif kind == "state":
            await self.on_state(m.get("state"))
        elif kind == "transcript":
            print("transcript [{}]: {}".format(m.get("who"), m.get("text")), flush=True)
        elif kind == "notice":
            print("notice: {}".format(m.get("code")), flush=True)
        # ping, flush, audio_end and anything else: nothing to do

    async def on_state(self, state) -> None:
        print(f"state: {state}", flush=True)
        self.state = state
        if state == "ended":
            self.exit_code = 0
        elif state == "agent_speaking":
            self.spoke = True
        elif state == "listening":
            if self.say_pcm is not None and not self.said and self.spoke:   # after the agent's first turn
                self.said = True
                self.later(self.play(self.say_pcm, 0.0))
            if self.args.echo and self.spoke and not self.echoed and self.received:
                self.echoed = True
                heard, self.received = bytes(self.received), bytearray()
                self.later(self.play(resample_24k_to_16k(heard), ECHO_GUARD_WAIT_S))
            self.spoke = False

    async def play(self, pcm: bytes, delay: float) -> None:
        await asyncio.sleep(delay)
        self.mic.extend(frames_of(pcm))
        self.mic.extend(frames_of(b"\0" * int(TAIL_SILENCE_S * MIC_RATE * 2)))

    async def pump(self) -> None:
        """One microphone frame every 20 ms, on an absolute schedule; silence when nothing is queued (the page does the same)."""
        silence = b"\0" * FRAME_BYTES
        at = time.monotonic()
        while True:
            await self.ws.send(self.mic.popleft() if self.mic else silence)
            at += FRAME_S
            await asyncio.sleep(max(0.0, at - time.monotonic()))


async def amain(args, link: str) -> int:
    url, call_id, hello = parse_link(link)
    say_pcm = read_wav(args.say) if args.say else None
    phone = Phone(args, url, hello, say_pcm)
    print("call {}: joining {}".format(call_id, url.split("/v1/")[0]), flush=True)
    try:
        return await asyncio.wait_for(phone.run(), args.timeout)
    except asyncio.TimeoutError:
        print(f"timeout after {args.timeout} s", file=sys.stderr)
        return 1
    finally:
        write_wav(args.out, bytes(phone.all_audio))
        print(f"agent audio: {len(phone.all_audio)} bytes -> {args.out}", flush=True)


def main() -> int:
    p = argparse.ArgumentParser(description="Fake phone for the voice call server.", usage="%(prog)s <link | -> [options]")
    p.add_argument("link", help="the open_url or join_url, or - to read it from stdin (the positional form puts the secret in `ps`)")
    p.add_argument("--say", metavar="file.wav", help="16 kHz mono WAV played as the microphone, after the agent's first turn")
    p.add_argument("--echo", action="store_true", help="replay the agent's first reply as the microphone, once")
    p.add_argument("--out", default="agent.wav", help="where the agent's audio is written (default agent.wav)")
    p.add_argument("--timeout", type=int, default=180, help="seconds before giving up (default 180)")
    args = p.parse_args()
    link = sys.stdin.readline() if args.link == "-" else args.link
    try:
        parse_link(link)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    try:
        import numpy  # noqa: F401
        import websockets  # noqa: F401
    except ImportError as e:
        print(f"error: needs the packages websockets and numpy ({e.name}); run it with: uv run --with websockets "
              "--with numpy tools/fake_phone.py ...", file=sys.stderr)
        return 2
    try:
        return asyncio.run(amain(args, link))
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
