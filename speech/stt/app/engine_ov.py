"""Whisper on OpenVINO (an Intel GPU, or the CPU), shaped like faster-whisper's transcribe() as server.py uses it.

openvino and openvino_genai are imported in the constructor: only the Intel image installs them.
"""
import glob
import json
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import numpy as np

log = logging.getLogger(__name__)

SAMPLE_RATE, N_FFT, HOP, FRAMES = 16000, 400, 160, 3000
OV_DEVICE_NAMES = {"gpu": "GPU", "cpu": "CPU"}
SLOW = "listening runs on the CPU and will be slow: %s"
WARM_UP_BEAM = 5  # the service's default beam (server.DEFAULT_BEAM), so the warm-up runs the shapes a call uses
WARM_UP_TOKENS = 8  # on silence the model invents text up to the limit, which took most of the start-up time
# On the GPU every clip is decoded with a beam of 1 whatever was asked, and on the CPU every clip shorter than this.
# With a wider beam the model can get stuck on a single short word, or on a clip with no speech in it, and write to
# its token limit: seconds for one word. The GPU's wider beam has open faults in OpenVINO GenAI besides.
SHORT_CLIP_S = 1.5
# One transcription may write for this long; then it is stopped and what it wrote so far is the result, so a model
# that got stuck cannot hold back the turns waiting behind it. Only a beam of 1 can be stopped.
WRITE_LIMIT_S = 10.0
MAX_NEW_TOKENS = 440  # for one 30 s window. Not lowered for short clips: Hindi takes five times the tokens English does


def _owner_gid(path: str) -> int:
    return os.stat(path).st_gid


def gpu_problem(available: list[str], nodes: list[str] | None = None,
                can_use: Callable[[str, int], bool] = os.access,
                owner_gid: Callable[[str], int] = _owner_gid) -> str | None:
    """Why the GPU cannot be used, in words the user can act on; None when OpenVINO lists one."""
    if any(d.startswith("GPU") for d in available):
        return None
    if nodes is None:
        nodes = sorted(glob.glob("/dev/dri/renderD*"))
    if not nodes:
        return ("no /dev/dri in the container: pass the device in (compose.intel.yaml does) and check that the host "
                "has an Intel GPU")
    if not any(can_use(n, os.R_OK | os.W_OK) for n in nodes):
        return f"no permission on {nodes[0]}: set MVC_RENDER_GID to {owner_gid(nodes[0])}, the group id of that device"
    return ("/dev/dri is there and usable, but the Intel driver offers no GPU: the driver in this image supports "
            "Xe graphics (11th-generation Core) and newer; an older chip needs the CPU setup")


def mel_filters(n_mels: int) -> np.ndarray:
    """Slaney mel filter bank (librosa's default), as Whisper uses; shape (n_mels, N_FFT // 2 + 1)."""
    def to_mel(f):
        return np.where(f >= 1000, 15 + np.log(np.maximum(f, 1e-9) / 1000) / (np.log(6.4) / 27), f * 3 / 200)

    def to_hz(m):
        return np.where(m >= 15, 1000 * np.exp((np.log(6.4) / 27) * (m - 15)), m * 200 / 3)

    freqs = np.linspace(0, SAMPLE_RATE / 2, N_FFT // 2 + 1)
    hz = to_hz(np.linspace(to_mel(np.array(0.0)), to_mel(np.array(SAMPLE_RATE / 2)), n_mels + 2))
    ramps = hz[:, None] - freqs[None]
    width = np.diff(hz)
    lower, upper = -ramps[:-2] / width[:-1, None], ramps[2:] / width[1:, None]
    return np.maximum(0, np.minimum(lower, upper)) * (2 / (hz[2:] - hz[:-2]))[:, None]


def log_mel(audio: np.ndarray, filters: np.ndarray) -> np.ndarray:
    """Whisper's log-mel features of the first 30 s, shape (1, mels, 3000), float32."""
    audio = np.pad(audio[: FRAMES * HOP], (0, max(0, FRAMES * HOP - len(audio))))
    audio = np.pad(audio, N_FFT // 2, mode="reflect")
    frames = np.lib.stride_tricks.sliding_window_view(audio, N_FFT)[::HOP][:FRAMES]
    power = np.abs(np.fft.rfft(frames * np.hanning(N_FFT + 1)[:-1], axis=1)) ** 2
    spec = np.log10(np.maximum(filters @ power.T, 1e-10))
    return ((np.maximum(spec, spec.max() - 8) + 4) / 4)[None].astype(np.float32)


REPEATS, REPEAT_WORDS = 8, 10  # this many times in a row, for a phrase of up to this many words, is a loop


def _bare(word: str) -> str:
    return "".join(c for c in word.lower() if c.isalnum()) or word


def collapse_repeats(text: str) -> str:
    """The text with a phrase the model repeated REPEATS or more times in a row said once; case and punctuation do
    not make two words differ. On a short clip the model can get stuck writing the same word until its token limit."""
    words, collapsed = text.split(), False
    for size in range(1, REPEAT_WORDS + 1):
        i = 0
        while i + size * REPEATS <= len(words):
            bare = [_bare(w) for w in words]
            unit = bare[i:i + size]
            times = 1
            while bare[i + times * size:i + (times + 1) * size] == unit:
                times += 1
            if times >= REPEATS:
                end = i + times * size
                if bare[end:] == unit[:len(bare) - end]:  # the limit cut the last repeat short
                    end = len(words)
                words[i + size:end] = []
                collapsed = True
            i += 1
    return " ".join(words) if collapsed else text


class OpenVinoWhisper:
    """The OpenVINO pipeline for transcription, plus the encoder and decoder run directly for language probabilities.

    device is "gpu" or "cpu". Loading ends with a warm-up run of one second of silence. When the GPU cannot be used,
    or the model does not load or run on it, the model loads on the CPU, one warning names the cause, and .device
    says "cpu". A failure on the CPU raises.
    """

    def __init__(self, path: Path, device: str, cache_dir: str):
        import openvino as ov
        import openvino_genai as genai

        core = ov.Core()
        self.device = device
        if device == "gpu" and (problem := gpu_problem(core.available_devices)):
            log.warning(SLOW, problem)
            self.device = "cpu"
        options = {"CACHE_DIR": cache_dir} if cache_dir else {}
        try:
            self._load(core, genai, Path(path), options)
            self._warm_up()
        except Exception as e:  # a GPU that is listed but cannot load or run the model must not stop the start
            if self.device == "cpu":
                raise
            # the exception's text may carry driver detail of no use to the user: its type only
            log.warning(SLOW, f"the model did not load on the GPU ({type(e).__name__})")
            self.device = "cpu"
            self._load(core, genai, Path(path), options)
            self._warm_up()

    def _load(self, core, genai, path: Path, options: dict) -> None:
        name = OV_DEVICE_NAMES[self.device]
        self._pipe = genai.ASRPipeline(str(path), name, **options)
        # the pipeline reports only the winning language; these two give the probability of each
        hint = {"PERFORMANCE_HINT": "LATENCY", **options}
        self._encoder = core.compile_model(str(path / "openvino_encoder_model.xml"), name, hint).create_infer_request()
        self._decoder = core.compile_model(str(path / "openvino_decoder_model.xml"), name, hint).create_infer_request()
        generation = json.loads((path / "generation_config.json").read_text(encoding="utf-8"))
        self._start = generation["decoder_start_token_id"]
        self._lang_ids = {k.strip("<|>"): v for k, v in generation["lang_to_id"].items()}
        preprocessor = json.loads((path / "preprocessor_config.json").read_text(encoding="utf-8"))
        self._filters = mel_filters(preprocessor["feature_size"])

    def _warm_up(self) -> None:
        """Silence through the pipeline, with each beam the device runs, and through the probability step:
        compiles what loading left to the first run, and shows a device that loads but cannot run."""
        if self.device != "gpu":  # the GPU never runs the wide beam
            long_enough = np.zeros(int(SHORT_CLIP_S * SAMPLE_RATE), np.float32)  # not a short clip
            self.transcribe(long_enough, language="en", beam_size=WARM_UP_BEAM, max_new_tokens=WARM_UP_TOKENS)
        second = np.zeros(SAMPLE_RATE, np.float32)
        self.transcribe(second, language="en", beam_size=1, max_new_tokens=WARM_UP_TOKENS)
        self.language_probs(second)

    def language_probs(self, audio: np.ndarray) -> dict[str, float]:
        """Every language's probability for the first 30 s: one encoder run and one decoder step."""
        self._encoder.infer({"input_features": log_mel(audio, self._filters)})
        hidden = self._encoder.get_tensor("last_hidden_state").data.copy()
        self._decoder.reset_state()
        self._decoder.infer({"input_ids": np.array([[self._start]], np.int64), "encoder_hidden_states": hidden,
                             "beam_idx": np.zeros(1, np.int32)})
        logits = self._decoder.get_tensor("logits").data[0, -1].astype(np.float64)[list(self._lang_ids.values())]
        p = np.exp(logits - logits.max())
        return dict(zip(self._lang_ids, (p / p.sum()).tolist(), strict=True))

    def transcribe(self, audio: np.ndarray, *, language: str | None = None, beam_size: int = 1,
                   initial_prompt: str | None = None, max_new_tokens: int = MAX_NEW_TOKENS, **_ignored):
        """(segments, info): segments have .text; info has .language and .language_probs(), a zero-argument callable
        that runs the probability step on this audio."""
        if self.device == "gpu" or len(audio) < SHORT_CLIP_S * SAMPLE_RATE:
            beam_size = 1
        options = {"task": "transcribe", "num_beams": beam_size, "max_new_tokens": max_new_tokens}
        stopped = False
        if beam_size == 1:
            first_piece = None  # the limit counts from the first piece written: preparing a run is not writing

            def watch(_piece) -> bool:  # True stops the model
                nonlocal first_piece, stopped
                now = time.monotonic()
                if first_piece is None:
                    first_piece = now
                stopped = now - first_piece >= WRITE_LIMIT_S
                return stopped
            options["streamer"] = watch
        if len(audio) > 30 * SAMPLE_RATE:
            options["return_timestamps"] = True  # the pipeline needs it to move past one 30 s window
        if language:
            options["language"] = f"<|{language}|>"
        if initial_prompt:
            options["initial_prompt"] = initial_prompt
        # the pipeline raises on N_FFT / 2 samples or fewer, where faster-whisper returns no text: pad to one second
        padded = audio if len(audio) >= SAMPLE_RATE else np.pad(audio, (0, SAMPLE_RATE - len(audio)))
        result = self._pipe.generate(padded, **options)
        if stopped:
            log.warning("a transcription was stopped after %d s of writing; its text may be cut short", WRITE_LIMIT_S)
        detected = language or next(iter(getattr(result, "languages", None) or ()), "").strip("<|>") or None
        info = SimpleNamespace(language=detected, language_probs=lambda: self.language_probs(audio))
        text = collapse_repeats(str(result))
        if not any(c.isalnum() for c in text):
            text = ""  # only punctuation: what the model writes for a clip with no speech in it
        return [SimpleNamespace(text=text)], info
