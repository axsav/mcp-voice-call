"""The listening server: one utterance of raw audio in, text out.

Reachable only from the call server inside the container network, so it takes no API key.
Nothing here logs transcribed text or the prompt: only sizes, durations, languages and status codes.
"""
import asyncio
import logging
import os
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import asynccontextmanager

import anyio.to_thread
import numpy as np
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app import logs
from app.guard import OnlyTheServer
from app.translit import to_latin

log = logging.getLogger(__name__)

SR_FAMILY = ("sr", "hr", "bs")
SAMPLE_RATE = 16000
MAX_BODY_BYTES = 60 * SAMPLE_RATE * 2  # 60 s of PCM16 mono
MAX_PROMPT_CHARS = 300
MODELS = ("base", "small", "medium", "large-v3-turbo", "large-v3")
COMPUTE_TYPES = ("int8_float16", "float16", "int8", "int8_float32", "float32")
CPU_COMPUTE_TYPES = ("int8", "int8_float32", "float32")
DEVICES = ("cuda", "cpu")
DEFAULT_MODEL = "large-v3"
DEFAULT_COMPUTE = "int8_float16"
DEFAULT_DEVICE = "cuda"
BEAM_RANGE = (1, 5)
DEFAULT_BEAM = 5
ENGINES = ("faster-whisper", "openvino")
OV_DEVICES = ("gpu", "cpu")
OV_DEFAULT_MODEL = "large-v3-turbo"
OV_COMPUTE = "int8"

# Whisper's language codes in the order of its language tokens: the 99 of the earlier models, then "yue" (large-v3)
WHISPER_LANGUAGES = (
    "en", "zh", "de", "es", "ru", "ko", "fr", "ja", "pt", "tr", "pl", "ca", "nl", "ar", "sv", "it", "id", "hi", "fi",
    "vi", "he", "uk", "el", "ms", "cs", "ro", "da", "hu", "ta", "no", "th", "ur", "hr", "bg", "lt", "la", "mi", "ml",
    "cy", "sk", "te", "fa", "lv", "bn", "sr", "az", "sl", "kn", "et", "mk", "br", "eu", "is", "hy", "ne", "mn", "bs",
    "kk", "sq", "sw", "gl", "mr", "pa", "si", "km", "sn", "yo", "so", "af", "oc", "ka", "be", "tg", "sd", "gu", "am",
    "yi", "lo", "uz", "fo", "ht", "ps", "tk", "nn", "mt", "sa", "lb", "my", "bo", "tl", "mg", "as", "tt", "haw", "ln",
    "ha", "ba", "jw", "su", "yue",
)


def whisper_languages() -> frozenset[str]:
    """Every language code Whisper knows. faster-whisper is imported lazily: the dev test environment and the Intel
    image have none, and there the fixed list stands in, so the request checks need no loaded model."""
    try:
        from faster_whisper.tokenizer import _LANGUAGE_CODES
    except ImportError:
        return frozenset(WHISPER_LANGUAGES)

    return frozenset(_LANGUAGE_CODES)


def engine_from_env(env: Mapping[str, str]) -> str:
    """The listening engine from MVC_STT_ENGINE, which the image sets: faster-whisper when absent, or openvino."""
    engine = env.get("MVC_STT_ENGINE") or ENGINES[0]
    if engine not in ENGINES:
        raise ValueError(f"MVC_STT_ENGINE must be one of {', '.join(ENGINES)}")
    return engine


def settings_from_env(env: Mapping[str, str]) -> tuple[str, str, str]:
    """(model, compute type, device) from MVC_STT_MODEL, MVC_STT_COMPUTE and MVC_DEVICE; a bad value refuses the
    start. With the openvino engine: MVC_STT_MODEL and MVC_STT_DEVICE; the compute type is int8 and MVC_DEVICE and
    MVC_STT_COMPUTE are not read."""
    if engine_from_env(env) == "openvino":
        device = env.get("MVC_STT_DEVICE") or OV_DEVICES[0]
        if device not in OV_DEVICES:
            raise ValueError(f"MVC_STT_DEVICE must be {' or '.join(OV_DEVICES)}")
        model = env.get("MVC_STT_MODEL") or OV_DEFAULT_MODEL
        if model not in MODELS:
            raise ValueError(f"MVC_STT_MODEL must be one of {', '.join(MODELS)}")
        return model, OV_COMPUTE, device
    device = env.get("MVC_DEVICE") or DEFAULT_DEVICE
    if device not in DEVICES:
        raise ValueError(f"MVC_DEVICE must be {' or '.join(DEVICES)}")
    model = env.get("MVC_STT_MODEL") or DEFAULT_MODEL
    compute = env.get("MVC_STT_COMPUTE") or DEFAULT_COMPUTE
    if model not in MODELS:
        raise ValueError(f"MVC_STT_MODEL must be one of {', '.join(MODELS)}")
    if compute not in COMPUTE_TYPES:
        raise ValueError(f"MVC_STT_COMPUTE must be one of {', '.join(COMPUTE_TYPES)}")
    if device == "cpu" and compute not in CPU_COMPUTE_TYPES:
        raise ValueError(f"MVC_STT_COMPUTE on the CPU must be one of {', '.join(CPU_COMPUTE_TYPES)}")
    return model, compute, device


def pick_language(probs: Mapping[str, float], allowed: Sequence[str]) -> str:
    """The allowed language with the highest probability; hr and bs count towards sr. No signal: the first allowed."""
    if len(allowed) == 1:
        return allowed[0]

    def score(lang: str) -> float:
        if lang == "sr":
            return sum(probs.get(c, 0.0) for c in SR_FAMILY)
        return probs.get(lang, 0.0)

    return max(allowed, key=score)  # max keeps the first of equal scores


def _choose_from_detection(detected: str | None, allowed: Sequence[str],
                           probs: Callable[[], Mapping[str, float]]) -> str:
    """The OpenVINO rule: an allowed detection stands; hr or bs counts as sr when sr is allowed; otherwise every
    language's probability is computed (an extra model run) and pick_language chooses."""
    if detected in allowed:
        return detected
    if detected in SR_FAMILY and "sr" in allowed:
        return "sr"
    return pick_language(probs(), allowed)


class _InvalidRequest(Exception): ...


class _TooLarge(Exception): ...


def _error(status: int, kind: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"type": kind, "message": message}}, status_code=status)


def _parse_beam(raw: str | None) -> int:
    """The beam size from the query: an integer within BEAM_RANGE; absent is DEFAULT_BEAM."""
    if raw is None:
        return DEFAULT_BEAM
    if len(raw) <= 4 and raw.isascii() and raw.isdigit() and BEAM_RANGE[0] <= int(raw) <= BEAM_RANGE[1]:
        return int(raw)
    raise _InvalidRequest(f"beam must be an integer within {BEAM_RANGE[0]}..{BEAM_RANGE[1]}")


def _parse_languages(raw: str | None) -> list[str]:
    languages = list(dict.fromkeys(p.strip() for p in (raw or "").split(",")))
    known = whisper_languages()
    if not languages or any(lang not in known for lang in languages):
        raise _InvalidRequest("languages must be a comma separated list of Whisper language codes")
    return languages


async def _read_body(request: Request) -> bytes:
    """The body, counted as it arrives: a chunked request without Content-Length is capped too."""
    chunks, total = [], 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise _TooLarge()
        chunks.append(chunk)
    return b"".join(chunks)


def create_app(model, *, model_name: str = DEFAULT_MODEL, compute_type: str = DEFAULT_COMPUTE,
               device: str = DEFAULT_DEVICE) -> FastAPI:
    one_at_a_time = asyncio.Lock()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def transcribe(audio: np.ndarray, languages: list[str], prompt: str | None, beam: int) -> dict:
        """Runs in a worker thread: the model call and the consumption of its lazy segments."""

        def run(language: str | None):
            segments, info = model.transcribe(audio, language=language, beam_size=beam,
                                              condition_on_previous_text=False, initial_prompt=prompt)
            return " ".join(t for t in (s.text.strip() for s in segments) if t), info

        if len(languages) == 1:
            chosen = languages[0]
            text, info = run(chosen)
        else:
            text, info = run(None)
            probs = getattr(info, "language_probs", None)
            if callable(probs):  # the OpenVINO engine
                chosen = _choose_from_detection(info.language, languages, probs)
            else:
                chosen = pick_language(dict(info.all_language_probs or ()), languages)
            if info.language != chosen:
                text, info = run(chosen)
        if chosen == "sr":
            text = to_latin(text)
        return {"text": text, "language": chosen}

    @app.post("/transcribe")
    async def transcribe_route(request: Request):
        started = time.monotonic()
        try:
            languages = _parse_languages(request.query_params.get("languages"))
            beam = _parse_beam(request.query_params.get("beam"))
            # an empty prompt is no prompt: faster-whisper would turn "" into a one-token " " previous text
            prompt = request.headers.get("x-prompt") or request.query_params.get("prompt") or None
            if prompt is not None and len(prompt) > MAX_PROMPT_CHARS:
                raise _InvalidRequest(f"prompt is over {MAX_PROMPT_CHARS} characters")
            body = await _read_body(request)
            if not body or len(body) % 2:
                raise _InvalidRequest("body must be a non-empty PCM16 array")
        except _InvalidRequest as e:
            return _error(400, "invalid_request", str(e))
        except _TooLarge:
            log.info("transcribe refused: body over %d bytes", MAX_BODY_BYTES)
            return _error(413, "request_too_large", f"audio is over {MAX_BODY_BYTES} bytes (60 s)")

        audio = np.frombuffer(body, dtype="<i2").astype(np.float32) / 32768.0
        try:
            async with one_at_a_time:
                result = await anyio.to_thread.run_sync(transcribe, audio, languages, prompt, beam)
        except Exception as e:  # noqa: BLE001 - any model error becomes a fixed error; its text is not returned
            if "out of memory" in str(e).lower():
                used = getattr(model, "device", None) or device  # the OpenVINO engine may have fallen back
                log.error("transcribe failed: out of memory on the %s (%s)", used, type(e).__name__)
                return _error(503, "out_of_memory", f"the {'CPU' if used == 'cpu' else 'GPU'} is out of memory")
            log.error("transcribe failed: %s", type(e).__name__)
            return _error(500, "stt_failed", "speech recognition failed")
        result["duration_ms"] = round(len(audio) * 1000 / SAMPLE_RATE)
        result["stt_ms"] = int((time.monotonic() - started) * 1000)
        log.info("transcribed %d bytes in %d ms, language %s", len(body), result["stt_ms"], result["language"])
        return result

    @app.get("/health")
    async def health():
        used = getattr(model, "device", None) or device  # the OpenVINO engine may have fallen back to the CPU
        return {"status": "healthy", "model": model_name, "compute_type": compute_type, "device": used}

    return app


# --- the module-level app --------------------------------------------------

class _LazyModel:
    """Stands in for the model until the lifespan has loaded it."""

    def __init__(self):
        self.model = None

    @property
    def device(self) -> str | None:
        """The device the loaded model reports, when it reports one (the OpenVINO engine does, faster-whisper not)."""
        return getattr(self.model, "device", None)

    def transcribe(self, *args, **kwargs):
        return self.model.transcribe(*args, **kwargs)


def _module_app() -> FastAPI:
    """The app uvicorn serves. Unless MVC_SKIP_LOAD=1, its lifespan loads the engine (faster-whisper, or OpenVINO)
    on its device and transcribes one second of silence as a self-test; if that raises, start-up fails."""
    lazy = _LazyModel()
    skip_load = os.environ.get("MVC_SKIP_LOAD") == "1"
    # a bad value raises, naming the variable: no start
    model_name, compute_type, device = settings_from_env(os.environ)
    engine = engine_from_env(os.environ)
    inner = create_app(lazy, model_name=model_name, compute_type=compute_type, device=device)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if not skip_load:
            logs.install("stt")
            from pathlib import Path

            root = Path(os.environ.get("MVC_MODELS_DIR", "/models"))
            if engine == "openvino":
                from app.engine_ov import OpenVinoWhisper

                started = time.monotonic()
                # the engine runs its own warm-up while loading, so a GPU whose first run fails falls back to the CPU
                lazy.model = OpenVinoWhisper(root / f"{model_name}-ov", device, os.environ.get("MVC_CACHE_DIR", ""))
                log.info("listening on the %s, ready in %.1f s", lazy.model.device, time.monotonic() - started)
            else:
                from faster_whisper import WhisperModel

                lazy.model = WhisperModel(str(root / model_name), device=device, compute_type=compute_type)
                segments, _info = lazy.model.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32), language="en")
                list(segments)
        yield

    inner.router.lifespan_context = lifespan
    inner.add_middleware(OnlyTheServer)  # no web page in the user's browser reaches this service
    return inner


def _start() -> FastAPI:
    """The app, or one JSON log line naming the bad variable and exit status 2 (no traceback) when a setting is bad."""
    try:
        return _module_app()
    except ValueError as e:  # the message names the variable and never its value
        logs.install("stt")
        log.error("%s", e)
        raise SystemExit(2) from None


app = _start()
