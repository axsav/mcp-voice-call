"""The speaking server: text in, streamed audio out (OpenAI-compatible POST /v1/audio/speech).

The model runs on the device MVC_DEVICE names (cuda by default). With cuda named and no usable CUDA device the
server refuses to start: it never falls back to the CPU, where speech is slow and depends on the cores the host
hands out.

The Intel image sets MVC_TTS_ENGINE=openvino: the model converted for OpenVINO (app/engine_ov.py) runs on
MVC_TTS_THREADS CPU threads (4 by default), without PyTorch; MVC_DEVICE is not read there.

The voices are every Kokoro voice of a language this image can speak: the Latin-script ones and Hindi need only
espeak-ng; Japanese and Mandarin need the misaki.ja and misaki.zh packages, and their voices are left out without them.

Reachable only from the call server inside the container network, so it takes no API key.
No log line carries the input text: only character counts, the voice, durations and status codes.
"""
import importlib
import json
import logging
import os
import re
import struct
import threading
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Protocol

import anyio.to_thread
import numpy as np
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from app import logs
from app.guard import OnlyTheServer

log = logging.getLogger(__name__)

SAMPLE_RATE = 24000
MAX_INPUT_CHARS = 4096
MAX_BODY_BYTES = 32 * 1024  # 4096 characters, even if every one is a \uXXXX escape, plus the JSON around them
MAX_CONCURRENT = 2
SPEED_RANGE = (0.5, 2.0)
DEFAULT_SPEED = 1.0
FORMATS = ("pcm", "wav")
CONTENT_TYPES = {"pcm": f"audio/pcm;rate={SAMPLE_RATE}", "wav": "audio/wav"}
DEFAULT_VOICE = "af_heart"
KOKORO_REPO = "hexgrad/Kokoro-82M"
MODEL_FOLDER = "kokoro"  # under the models directory
DEVICES = ("cuda", "cpu")
DEVICE = "cuda"  # the default
ENGINES = ("kokoro", "openvino")  # the first is the default; the Intel image sets the second
OV_MODEL_FOLDER = "kokoro-ov"  # the openvino engine's model, under the models directory
# the letters the openvino engine speaks: its image has no Japanese or Mandarin package
OV_LETTERS = frozenset("abefhip")
THREADS_RANGE = (1, 64)
DEFAULT_THREADS = 4
ACCENTS = {"a": "American", "b": "British"}
GENDERS = {"f": "female", "m": "male"}
VOICE_ID = re.compile(r"^([abefhijpz])([fm])_([a-z0-9]+)$")
# the first letter of a voice id is the language Kokoro's pipeline for it speaks (a and b are American and British English)
LETTER_LANGUAGE = {"a": "en", "b": "en", "e": "es", "f": "fr", "h": "hi", "i": "it", "p": "pt", "j": "ja", "z": "zh"}
DEFAULT_VOICES = {"en": "af_heart", "es": "ef_dora", "fr": "ff_siwis", "hi": "hf_alpha", "it": "if_sara",
                  "pt": "pf_dora", "ja": "jf_alpha", "zh": "zf_xiaobei"}
# letters whose pipeline needs a package beyond espeak-ng
LETTER_PACKAGES = {"j": "misaki.ja", "z": "misaki.zh"}


def require_device(device: str, cuda_available: Callable[[], bool]) -> None:
    """Refuses cuda when no CUDA device is usable."""
    if device == "cuda" and not cuda_available():
        raise RuntimeError("no CUDA device is available")


def _importable(module: str) -> bool:
    """Whether module imports: misaki ships ja and zh even when the packages they need (pyopenjtalk, jieba...) are
    not installed, so finding the module is not enough."""
    try:
        importlib.import_module(module)
    except Exception:  # noqa: BLE001 - a partly installed stack (missing dictionary...) must not stop the service
        return False
    return True


def available_letters(importable: Callable[[str], bool] = _importable) -> frozenset[str]:
    """The voice-id letters this image can speak: all but the ones whose package (importable says) is missing."""
    return frozenset(letter for letter in LETTER_LANGUAGE
                     if letter not in LETTER_PACKAGES or importable(LETTER_PACKAGES[letter]))


def voice_defaults(voice_ids: Iterable[str], configured: str) -> dict[str, str]:
    """The default voice of each language that has a voice among voice_ids: the built-in one, else the first by id.
    The configured voice replaces the default of its own language only."""
    ids = sorted(set(voice_ids))
    defaults = {}
    for voice_id in ids:
        language = LETTER_LANGUAGE[voice_id[0]]
        builtin = DEFAULT_VOICES[language]
        defaults.setdefault(language, builtin if builtin in ids else voice_id)
    if configured in ids:
        defaults[LETTER_LANGUAGE[configured[0]]] = configured
    return defaults


def describe_voices(voice_ids: Iterable[str], defaults: dict[str, str]) -> list[dict]:
    """The voices among voice_ids described for a voice picker, grouped by language code, each language's default
    first and the rest by id. Language comes from the first letter of the id, gender from the second; English voices
    also carry their accent."""
    found = []
    for voice_id in set(voice_ids):
        m = VOICE_ID.match(voice_id)
        if m:
            voice = {"id": voice_id, "name": m.group(3).capitalize(), "language": LETTER_LANGUAGE[m.group(1)],
                     "gender": GENDERS[m.group(2)]}
            if m.group(1) in ACCENTS:
                voice["accent"] = ACCENTS[m.group(1)]
            found.append(voice)
    return sorted(found, key=lambda v: (v["language"], v["id"] != defaults.get(v["language"]), v["id"]))


def voice_files(model_dir: Path, letters: frozenset[str], suffix: str = ".pt") -> dict[str, Path]:
    """Every voice file (by suffix) in the model folder whose language this image can speak (letters), by voice id."""
    return {p.stem: p for p in (model_dir / "voices").glob(f"*{suffix}")
            if (m := VOICE_ID.match(p.stem)) and m.group(1) in letters}


class Synth(Protocol):
    def stream(self, text: str, voice: str, speed: float = DEFAULT_SPEED) -> Iterator[np.ndarray]:
        """Float32 mono chunks at 24 kHz, spoken at speed (1.0 is normal).

        Blocking: the server iterates it off the event loop.
        """
        ...


class KokoroSynth:
    """kokoro on the given device: one shared model, one pipeline per language letter (the first letter of the voice),
    every voice file loaded once here."""

    def __init__(self, model_dir: Path, voices: tuple, device: str):
        import torch  # heavy: only here
        from kokoro import KModel, KPipeline
        from loguru import logger

        # kokoro logs through loguru to stderr, and its warnings and debug lines carry the text (or its phonemes)
        logger.disable("kokoro")
        logger.disable("misaki")
        self._lock = threading.Lock()
        model = KModel(repo_id=KOKORO_REPO, config=str(model_dir / "config.json"),
                       model=str(model_dir / "kokoro-v1_0.pth")).to(device).eval()
        self._pipelines = {}
        self._packs = {}
        for voice in voices:
            lang = voice[0]
            if lang not in self._pipelines:
                self._pipelines[lang] = KPipeline(lang_code=lang, repo_id=KOKORO_REPO, model=model)
            # the tensor itself goes to the pipeline: it never looks a voice up on the network
            self._packs[voice] = torch.load(model_dir / "voices" / f"{voice}.pt", weights_only=True)

    def stream(self, text: str, voice: str, speed: float = DEFAULT_SPEED) -> Iterator[np.ndarray]:
        results = self._pipelines[voice[0]](text, voice=self._packs[voice], speed=speed)
        while True:
            with self._lock:  # espeak-ng, the fallback for unknown words, is not thread-safe
                result = next(results, None)
            if result is None:
                return
            _graphemes, _phonemes, audio = result
            yield np.asarray(audio, dtype=np.float32)


class _SlotResponse(StreamingResponse):
    """A streaming response that frees its concurrency slot however the request ends, on either ASGI branch
    Starlette takes (Starlette's own background task is skipped when `send` raises)."""

    def __init__(self, content, *, release: Callable[[], None], **kwargs):
        super().__init__(content, **kwargs)
        self._release = release

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                await self.body_iterator.aclose()  # runs audio()'s finally now, not at garbage collection
            finally:
                self._release()  # the whole point of this class: runs even if the close above raises


class _InvalidRequest(Exception): ...


class _TooLarge(Exception): ...


class SynthesisFailed(Exception):
    """The synthesiser failed after the first chunk was sent.

    Raised out of the response body, so the server aborts the connection mid-body and the client sees a broken
    stream, never a short one that looks complete. Its message is fixed and it is raised from None: the
    synthesiser's own exception can carry the text, and would otherwise reach the server's traceback.
    """


_DONE = object()  # what next() gives once the synthesiser has no more chunks


def _close(chunks) -> None:
    close = getattr(chunks, "close", None)
    if close:
        close()


def _error(status: int, kind: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"type": kind, "message": message}}, status_code=status)


async def _read_body(request: Request) -> bytes:
    """The body, counted as it arrives: a chunked request without Content-Length is capped too."""
    chunks, total = [], 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise _TooLarge()
        chunks.append(chunk)
    return b"".join(chunks)


def _wav_header() -> bytes:
    """RIFF/WAVE header for PCM16 mono 24 kHz; both size fields are 0xFFFFFFFF (length unknown when streaming)."""
    return struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 0xFFFFFFFF, b"WAVE", b"fmt ", 16, 1, 1,
                       SAMPLE_RATE, SAMPLE_RATE * 2, 2, 16, b"data", 0xFFFFFFFF)


def _to_pcm16(samples: np.ndarray) -> bytes:
    """Clip to +-1, scale by 32767, truncate toward zero."""
    return (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2").tobytes()


def create_app(synth: Synth, *, voices: list | tuple = (DEFAULT_VOICE,), default_voice: str = DEFAULT_VOICE,
               device: str = DEVICE) -> FastAPI:
    version = os.environ.get("MVC_VERSION", "dev")
    slots = threading.BoundedSemaphore(MAX_CONCURRENT)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def parse(body: bytes) -> tuple[str, str, str, float]:
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            raise _InvalidRequest("body must be JSON") from None
        if not isinstance(data, dict):
            raise _InvalidRequest("body must be a JSON object")
        text, voice, fmt = data.get("input"), data.get("voice", default_voice), data.get("response_format", "wav")
        speed = data.get("speed", DEFAULT_SPEED)
        if not isinstance(text, str) or not text.strip():
            raise _InvalidRequest("input must be a non-blank string")
        if len(text) > MAX_INPUT_CHARS:
            raise _InvalidRequest(f"input is over {MAX_INPUT_CHARS} characters")
        if not isinstance(voice, str) or voice not in voices:
            raise _InvalidRequest("unknown voice")
        if fmt not in FORMATS:
            raise _InvalidRequest("response_format must be pcm or wav")
        speed_ok = isinstance(speed, int | float) and not isinstance(speed, bool)
        if not speed_ok or not SPEED_RANGE[0] <= speed <= SPEED_RANGE[1]:
            raise _InvalidRequest(f"speed must be a number within {SPEED_RANGE[0]}..{SPEED_RANGE[1]}")
        return text, voice, fmt, float(speed)

    def one_shot_release(chunks: Iterator[np.ndarray]) -> Callable[[], None]:
        """Closes the synthesiser's iterator, then frees the slot taken in the route; at most once however many
        paths call it."""
        lock, released = threading.Lock(), []

        def release() -> None:
            with lock:
                if released:
                    return
                released.append(True)
            try:
                _close(chunks)
            finally:
                slots.release()

        return release

    def first_chunk(text: str, voice: str, speed: float) -> tuple:
        """Runs in a worker thread, under the slot: starts the synthesiser and makes its first chunk (_DONE if it
        makes none)."""
        chunks = synth.stream(text, voice, speed)
        try:
            return chunks, next(chunks, _DONE)
        except BaseException:
            _close(chunks)
            raise

    async def audio(chunks: Iterator[np.ndarray], first, fmt: str, chars: int, voice: str, started: float,
                    release: Callable[[], None]) -> AsyncIterator[bytes]:
        """The body from the first chunk on. Ends the slot's life when the stream ends, the client goes away or the
        synthesiser raises; a raise breaks the stream (SynthesisFailed)."""
        try:
            if fmt == "wav":
                yield _wav_header()
            chunk = first
            while chunk is not _DONE:
                yield _to_pcm16(chunk)
                chunk = await anyio.to_thread.run_sync(next, chunks, _DONE)
            log.info("spoke %d chars, voice %s, %d ms", chars, voice, int((time.monotonic() - started) * 1000))
        except Exception as e:  # noqa: BLE001 - the status line is gone: break the stream, with no text in the error
            log.error("speech stream failed after the first chunk: %s", type(e).__name__)
            raise SynthesisFailed("speech synthesis failed after the first chunk") from None
        finally:
            release()

    @app.post("/v1/audio/speech")
    async def speech(request: Request):
        try:
            text, voice, fmt, speed = parse(await _read_body(request))
        except _InvalidRequest as e:
            return _error(400, "invalid_request", str(e))
        except _TooLarge:
            log.info("speech refused: body over %d bytes", MAX_BODY_BYTES)
            return _error(413, "request_too_large", f"body is over {MAX_BODY_BYTES} bytes")
        if not slots.acquire(blocking=False):
            log.warning("speech refused: server busy")
            return _error(503, "server_busy", "too many concurrent requests")
        started = time.monotonic()
        try:
            chunks, first = await anyio.to_thread.run_sync(first_chunk, text, voice, speed)
        except Exception as e:  # noqa: BLE001 - nothing is sent yet: a fixed 500, and the text is not returned
            slots.release()  # nothing else holds the slot yet
            log.error("speech failed before the first chunk: %s", type(e).__name__)
            return _error(500, "tts_failed", "speech synthesis failed")
        except BaseException:
            slots.release()
            raise
        release = one_shot_release(chunks)
        try:
            return _SlotResponse(audio(chunks, first, fmt, len(text), voice, started, release),
                                 media_type=CONTENT_TYPES[fmt], release=release)
        except BaseException:
            release()
            raise

    @app.get("/health")
    async def health():
        return {"status": "healthy", "deps": {}, "version": version, "voices": list(voices), "device": device}

    @app.get("/voices")
    async def voices_list():
        defaults = voice_defaults(voices, default_voice)
        return {"default": default_voice, "defaults": defaults, "voices": describe_voices(voices, defaults)}

    return app


# --- the module-level app --------------------------------------------------

class _LazySynth:
    """Stands in for the synthesiser until the lifespan has loaded it."""

    def __init__(self):
        self.synth = None

    def stream(self, text: str, voice: str, speed: float = DEFAULT_SPEED) -> Iterator[np.ndarray]:
        return self.synth.stream(text, voice, speed)


def _cuda_available() -> bool:
    import torch  # heavy: only when the device is checked

    return torch.cuda.is_available()


def device_from_env(env) -> str:
    """MVC_DEVICE (default cuda): cuda or cpu."""
    device = env.get("MVC_DEVICE") or DEVICE
    if device not in DEVICES:
        raise ValueError(f"MVC_DEVICE must be {' or '.join(DEVICES)}")
    return device


def engine_from_env(env) -> str:
    """The speaking engine from MVC_TTS_ENGINE, which the image sets: kokoro when absent, or openvino."""
    engine = env.get("MVC_TTS_ENGINE") or ENGINES[0]
    if engine not in ENGINES:
        raise ValueError(f"MVC_TTS_ENGINE must be one of {', '.join(ENGINES)}")
    return engine


def threads_from_env(env) -> int:
    """MVC_TTS_THREADS (default 4): the CPU threads the openvino engine computes speech on, 1 to 64."""
    raw = env.get("MVC_TTS_THREADS") or str(DEFAULT_THREADS)
    if not (raw.isascii() and raw.isdigit() and THREADS_RANGE[0] <= int(raw) <= THREADS_RANGE[1]):
        raise ValueError(f"MVC_TTS_THREADS must be an integer within {THREADS_RANGE[0]}..{THREADS_RANGE[1]}")
    return int(raw)


def default_voice_from_env(env) -> str:
    """MVC_VOICE (default af_heart): any Kokoro voice id, such as af_heart, bm_george or if_sara."""
    voice = (env.get("MVC_VOICE") or "").strip() or DEFAULT_VOICE
    if not VOICE_ID.match(voice):
        raise ValueError("MVC_VOICE must be a Kokoro voice id such as af_heart or if_sara")
    return voice


def _module_app() -> FastAPI:
    """The app uvicorn serves. MVC_VOICE, MVC_TTS_ENGINE and MVC_DEVICE (or, for openvino, MVC_TTS_THREADS) are
    read here, so an invalid value fails start-up. Unless MVC_SKIP_LOAD=1, its lifespan checks the device (cuda must
    be usable; openvino runs on the CPU and needs no check), finds the voice files in MVC_MODELS_DIR for the
    languages this image can speak, loads the engine with every one and synthesises "Ready." as a self-test; if any
    of that raises, start-up fails."""
    default = default_voice_from_env(os.environ)
    openvino = engine_from_env(os.environ) == "openvino"
    device = "cpu" if openvino else device_from_env(os.environ)
    threads = threads_from_env(os.environ) if openvino else None  # a setting of the Intel image only
    voices = [default]  # replaced by the voices found on disk once the lifespan has loaded them
    lazy = _LazySynth()
    inner = create_app(lazy, voices=voices, default_voice=default, device=device)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if os.environ.get("MVC_SKIP_LOAD") != "1":
            logs.install("tts")
            folder = OV_MODEL_FOLDER if openvino else MODEL_FOLDER
            model_dir = Path(os.environ.get("MVC_MODELS_DIR", "/models")) / folder
            try:
                if openvino:
                    found = voice_files(model_dir, OV_LETTERS, ".bin")
                else:
                    require_device(device, _cuda_available)
                    found = voice_files(model_dir, available_letters())
                if default not in found:
                    raise RuntimeError(f"MVC_VOICE {default} has no voice file in the model folder, or its language is not spoken by this image")
            except RuntimeError as e:
                log.error("%s", e)
                raise
            ids = [v["id"] for v in describe_voices(found, voice_defaults(found, default))]
            if openvino:
                from app import engine_ov  # numpy only; openvino and misaki are imported inside its constructor

                cache_dir = os.environ.get("MVC_CACHE_DIR", "")
                lazy.synth = engine_ov.OpenVinoSynth(model_dir, tuple(ids), threads, cache_dir)
            else:
                lazy.synth = KokoroSynth(model_dir, tuple(ids), device)
            list(lazy.synth.stream("Ready.", default))
            voices[:] = ids
            log.info("speech device: %s", device)  # says so when a config slip leaves speech off the GPU
            counts = Counter(LETTER_LANGUAGE[v[0]] for v in ids)
            log.info("voices loaded: %d (%s)", len(ids), ", ".join(f"{k} {n}" for k, n in sorted(counts.items())))
        yield

    inner.router.lifespan_context = lifespan
    inner.add_middleware(OnlyTheServer)  # no web page in the user's browser reaches this service
    return inner


def _start() -> FastAPI:
    """The app, or one JSON log line naming the bad variable and exit status 2 (no traceback) when a setting is bad."""
    try:
        return _module_app()
    except ValueError as e:  # the message names the variable and never its value
        logs.install("tts")
        log.error("%s", e)
        raise SystemExit(2) from None


app = _start()
