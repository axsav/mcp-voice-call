"""Kokoro on OpenVINO, on CPU threads, without the kokoro package or PyTorch.

Text becomes phonemes through misaki (English, with espeak-ng for unknown words) or espeak-ng (the other
languages), then token ids for the converted model; the voice's style row is chosen by the number of phonemes.

openvino and misaki are imported in the constructor's helpers: only the Intel image installs them.
"""
import contextlib
import io
import json
import re
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import numpy as np

MAX_PIECE = 200  # characters: the most a piece may hold when it has no comma or semicolon to cut at
COMMA_CUT = 100  # characters: a piece longer than this is cut at a comma or semicolon, for sooner first audio
MAX_PHONEMES = 510  # the model's context, less its two end marks
STYLE_SIZE = 256  # floats per row of a voice pack
# voice letter -> the language its phonemes are made in, as the kokoro package maps them
PHONEME_LANGUAGES = {"a": "en-us", "b": "en-gb", "e": "es", "f": "fr-fr", "h": "hi", "i": "it", "p": "pt-br"}

# the call server's sentence ends (server/src/mvc_server/sentences.py): whitespace after . ! ? or the Hindi danda
# (which needs none); "3.5" stays whole
_BOUNDARY = re.compile(r"(?<=[.!?])\s+|(?<=\u0964)\s*")
_COMMA = re.compile(r"[,;](?=\s)")  # "1,000" is no cut
_SPACE = re.compile(r"\s")


def _last_end(pattern: re.Pattern, text: str, limit: int) -> int:
    """The end of the last match of pattern whose end is at most limit, so text[:end] holds at most limit
    characters; 0 when there is none."""
    return max((m.end() for m in pattern.finditer(text, 0, limit + 1) if m.end() <= limit), default=0)


def _first_end_past(pattern: re.Pattern, text: str, start: int, limit: int) -> int:
    """The end of the first match of pattern whose end is past start and at most limit; 0 when there is none."""
    return next((m.end() for m in pattern.finditer(text, 0, limit + 1) if start < m.end() <= limit), 0)


def _last_space(text: str, limit: int) -> int:
    """The last whitespace at or before index limit, so text[:at] holds at most limit characters; 0 when none."""
    return max((m.start() for m in _SPACE.finditer(text, 0, limit + 1)), default=0)


def _cut(sentence: str) -> Iterator[str]:
    """A sentence in parts. While a part is over COMMA_CUT characters it is cut at a comma or semicolon: the last
    one within its first COMMA_CUT characters, else the first one within MAX_PIECE. A part with neither stays whole
    up to MAX_PIECE, and beyond that is cut at a space, else hard. Joined with single spaces the parts give back the
    sentence."""
    rest = sentence
    while len(rest) > COMMA_CUT:
        cut = _last_end(_COMMA, rest, COMMA_CUT) or _first_end_past(_COMMA, rest, COMMA_CUT, MAX_PIECE)
        if not cut:
            if len(rest) <= MAX_PIECE:
                break
            cut = _last_space(rest, MAX_PIECE) or MAX_PIECE
        yield rest[:cut].rstrip()
        rest = rest[cut:].lstrip()
    yield rest


def pieces(text: str) -> Iterator[str]:
    """The sentences of text, the call server's way, each cut by _cut; a part with no letter or digit has nothing to
    speak and is left out."""
    for sentence in _BOUNDARY.split(text.strip()):
        for part in _cut(sentence.strip()):
            if any(c.isalnum() for c in part):
                yield part


def phoneme_parts(phonemes: str) -> Iterator[str]:
    """Phonemes in parts that fit the model's context, cut at a space, else hard; only odd text (a long number
    spelled out) ever needs a cut."""
    while len(phonemes) > MAX_PHONEMES:
        cut = phonemes.rfind(" ", 0, MAX_PHONEMES + 1)
        cut = cut if cut > 0 else MAX_PHONEMES
        yield phonemes[:cut]
        phonemes = phonemes[cut:].lstrip()
    if phonemes:
        yield phonemes


Phonemiser = Callable[[str], str]  # text -> phonemes
Model = Callable[[list[int], np.ndarray, float], np.ndarray]  # token ids, style row, speed -> waveform


def _quiet(module: str) -> None:
    """Keeps module's loguru lines (which can carry the text or its phonemes) out of the logs, as the kokoro engine
    does. A guard only: the pinned misaki does not use loguru, and the Intel image does not install it."""
    try:
        from loguru import logger
    except ImportError:
        return
    logger.disable(module)


def _phonemiser(language: str) -> Phonemiser:
    """misaki's English G2P with espeak-ng for unknown words, or espeak-ng alone for the other languages."""
    from misaki import espeak

    _quiet("misaki")
    if language.startswith("en"):
        from misaki import en

        british = language == "en-gb"
        g2p = en.G2P(trf=False, british=british, fallback=espeak.EspeakFallback(british=british), unk="")
    else:
        g2p = espeak.EspeakG2P(language=language)
    return lambda text: g2p(text)[0] or ""


def _compiled_model(model_dir: Path, threads: int, cache_dir: str) -> Model:
    """The converted model on the CPU with threads threads; compiled once, its blob kept in cache_dir if named."""
    import openvino as ov

    config = {"PERFORMANCE_HINT": "LATENCY", "INFERENCE_NUM_THREADS": threads}
    if cache_dir:
        config["CACHE_DIR"] = cache_dir
    request = ov.Core().compile_model(str(model_dir / "openvino_model.xml"), "CPU", config).create_infer_request()

    def run(ids: list[int], style: np.ndarray, speed: float) -> np.ndarray:
        request.infer({"input_ids": np.array([ids], np.int64), "ref_s": style, "speed": np.array([speed], np.float32)})
        return np.array(request.get_tensor("waveform").data, np.float32).ravel()  # a copy: the request is reused

    return run


class OpenVinoSynth:
    """The kokoro model converted for OpenVINO, on the CPU: one phonemiser per language letter of the voices, every
    voice pack loaded once here. phonemiser and model stand in for misaki and OpenVINO in tests."""

    device = "cpu"

    def __init__(self, model_dir: Path, voices: tuple[str, ...], threads: int, cache_dir: str, *,
                 phonemiser: Callable[[str], Phonemiser] = _phonemiser, model: Model | None = None):
        # one infer request, and espeak-ng is not thread-safe: one lock for both, taken per step
        self._lock = threading.Lock()
        self._vocab = json.loads((model_dir / "config.json").read_text(encoding="utf-8"))["vocab"]
        self._packs = {v: np.fromfile(model_dir / "voices" / f"{v}.bin", np.float32).reshape(-1, 1, STYLE_SIZE)
                       for v in voices}
        self._phonemisers = {letter: phonemiser(PHONEME_LANGUAGES[letter]) for letter in sorted({v[0] for v in voices})}
        self._model = model or _compiled_model(model_dir, threads, cache_dir)

    def stream(self, text: str, voice: str, speed: float = 1.0) -> Iterator[np.ndarray]:
        """Float32 mono chunks at 24 kHz, one per piece of text (rarely more, see phoneme_parts), each as it is made.
        Blocking; the lock is free whenever a chunk is handed out, so two requests take turns."""
        phonemise, pack = self._phonemisers[voice[0]], self._packs[voice]
        for piece in pieces(text):
            with self._lock, contextlib.redirect_stdout(io.StringIO()):  # misaki can print a word it cannot read
                phonemes = phonemise(piece)
            kept = "".join(p for p in phonemes if p in self._vocab)  # the model knows no other phoneme
            for part in phoneme_parts(kept):
                if not part.strip():  # only spaces: nothing to speak
                    continue
                ids = [0, *(self._vocab[p] for p in part), 0]
                style = pack[min(len(part), len(pack)) - 1]  # the style row for this many phonemes
                with self._lock:
                    audio = self._model(ids, style, speed)
                yield audio
