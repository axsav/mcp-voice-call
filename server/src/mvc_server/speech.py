"""Speech clients: the protocols the phone session uses, and their HTTP implementations.

Nothing here logs the audio, the prompt or the text.
"""
import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol

import httpx

from mvc_server.call import TtsFailed
from mvc_server.choices import BEAMS, SPEEDS

STT_TIMEOUT_S = 15.0  # the default of MVC_STT_TIMEOUT_S
TTS_FIRST_BYTE_S = 10.0  # also the limit for any later stall in the audio stream
STT_MAX_RESPONSE_BYTES = 64 * 1024  # a transcript of 60 s of speech is a few KB; more means a broken server
TTS_MAX_AUDIO_BYTES = 60 * 24000 * 2  # 60 s of 24 kHz PCM16 per request; a sentence never needs more


class SttFailed(Exception):
    """The listening server could not transcribe the audio."""


@dataclass(frozen=True)
class Transcript:
    text: str
    language: str
    stt_ms: int  # wall-clock time of the speech-to-text request


class Stt(Protocol):
    async def transcribe(self, pcm16: bytes, languages: tuple, prompt: str, beam: int = 5) -> Transcript: ...
    async def healthy(self) -> bool: ...


class Tts(Protocol):
    def stream(self, text: str, voice: str, speed: float = 1.0) -> AsyncIterator[bytes]: ...  # PCM16 mono 24 kHz
    async def healthy(self) -> bool: ...


class Vad(Protocol):
    def prob(self, frame: bytes) -> float: ...


async def _healthy(client: httpx.AsyncClient, url: str) -> bool:
    try:
        r = await client.get(url, timeout=5.0)
        return r.status_code == 200
    except Exception:  # noqa: BLE001 - any failure means not healthy
        return False


class HttpStt:
    def __init__(self, base_url: str, client: httpx.AsyncClient, timeout_s: float = STT_TIMEOUT_S):
        self._url = base_url.rstrip("/")
        self._client = client
        self._timeout_s = timeout_s

    async def transcribe(self, pcm16: bytes, languages: tuple, prompt: str, beam: int = 5) -> Transcript:
        start = time.monotonic()
        try:
            body = json.loads(await asyncio.wait_for(self._post(pcm16, languages, prompt, beam), self._timeout_s))
            text, language = str(body["text"]), str(body["language"])
        except SttFailed:
            raise
        except Exception as e:
            raise SttFailed(type(e).__name__) from e
        return Transcript(text, language, int((time.monotonic() - start) * 1000))

    async def _post(self, pcm16: bytes, languages: tuple, prompt: str, beam: int) -> bytes:
        """Send the audio; returns the response body, refused once it passes STT_MAX_RESPONSE_BYTES."""
        params = {"languages": ",".join(languages), "prompt": prompt}
        if beam != BEAMS["accurate"]:
            params["beam"] = beam  # the service's own default is 5
        body = bytearray()
        async with self._client.stream(
            "POST", f"{self._url}/transcribe",
            params=params,
            content=pcm16,
            headers={"content-type": "application/octet-stream"},
            timeout=self._timeout_s,
        ) as r:
            r.raise_for_status()
            async for chunk in r.aiter_bytes():
                body += chunk
                if len(body) > STT_MAX_RESPONSE_BYTES:
                    raise SttFailed("response too large")
        return bytes(body)

    async def healthy(self) -> bool:
        return await _healthy(self._client, f"{self._url}/health")


def _capped(chunk: bytes, total: int) -> bytes:
    if total > TTS_MAX_AUDIO_BYTES:
        raise TtsFailed("audio over 60 s")
    return chunk


class HttpTts:
    """Raises TtsFailed for a non-2xx status, an empty body, a stream that breaks or stalls, and audio over 60 s."""

    def __init__(self, base_url: str, client: httpx.AsyncClient):
        self._url = base_url.rstrip("/")
        self._client = client

    async def stream(self, text: str, voice: str, speed: float = 1.0) -> AsyncIterator[bytes]:
        try:
            async with contextlib.AsyncExitStack() as stack:
                first, rest = await asyncio.wait_for(self._open(stack, text, voice, speed), TTS_FIRST_BYTE_S)
                total = len(first)
                yield _capped(first, total)
                async for chunk in rest:
                    total += len(chunk)
                    yield _capped(chunk, total)
        except TtsFailed:
            raise
        except Exception as e:
            raise TtsFailed(type(e).__name__) from e

    async def _open(self, stack: contextlib.AsyncExitStack, text: str, voice: str, speed: float):
        """Send the request and wait for the first audio bytes; returns (first chunk, the rest)."""
        body = {"model": "kokoro", "input": text, "voice": voice, "response_format": "pcm"}
        if speed != SPEEDS["normal"]:
            body["speed"] = speed  # the service's own default is 1.0
        r = await stack.enter_async_context(self._client.stream(
            "POST", f"{self._url}/v1/audio/speech",
            json=body,
            timeout=TTS_FIRST_BYTE_S,
        ))
        r.raise_for_status()
        rest = r.aiter_bytes()  # never yields an empty chunk
        try:
            first = await rest.__anext__()
        except StopAsyncIteration:
            raise TtsFailed("no audio") from None  # a 2xx with nothing in it: the user would hear nothing
        return first, rest

    async def healthy(self) -> bool:
        return await _healthy(self._client, f"{self._url}/health")

    async def voices(self) -> dict:
        """GET /voices: {"default": id, "voices": [{"id", "name", "accent", "gender"}, ...]}. Raises TtsFailed."""
        try:
            r = await self._client.get(f"{self._url}/voices", timeout=5.0)
            r.raise_for_status()
            body = r.json()
            if not isinstance(body, dict) or not isinstance(body.get("voices"), list):
                raise TtsFailed("bad voice list")
            return body
        except TtsFailed:
            raise
        except Exception as e:
            raise TtsFailed(type(e).__name__) from e
