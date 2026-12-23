"""How much a turn from the microphone sounds like what the agent was playing at that moment.

An echo is the agent's own sound, a little later and coloured by the speaker and the room; the user's voice is a
different sound even when the words are the same. Both signals become band energies over time, and the score is
the correlation of their spectral shapes at the best delay. It tells whether the agent's voice is in the turn, not
whether the user spoke too: a turn without it is never an echo, one with it is left to the word rule (echo.py).
No I/O. The audio is used for the number and not kept beyond the horizon.
"""
import itertools

import numpy as np

PLAYED_RATE, MIC_RATE = 24000, 16000
WINDOW_S, HOP_S = 0.02, 0.01
BAND_EDGES_HZ = np.geomspace(150, 3800, 17)  # 16 bands, the range a phone line and a laptop speaker both carry
# The delays searched. Both times are on the server's clock: a piece is stamped no later than it plays and a frame no
# earlier than it was heard, so an echo is never ahead; LEAD_S only covers rounding. LAG_S covers a slow path to the
# speaker and back (network, buffering, a wireless speaker); a laptop measured 0.2 s.
LEAD_S, LAG_S = 0.05, 1.5
FLOOR = 1e-10
PEAK_WIDTH = 5  # steps each side of the best delay that count as the same peak
# When the agent's voice is taken to be in a turn. Measured on one laptop: the user's voice alone (headphones, or
# speakers with the browser's echo cancellation on, some 40 turns) had a likeness of 0.05-0.41 and a peak of 1.2-5.3,
# and never both high: above a likeness of 0.33 its peak stayed under 3.5. Echo alone, with the cancellation off, had
# 0.45-0.64 and 6.9-10.6. A quiet echo keeps its sharp peak while its likeness falls (0.40 with a peak of 11.7 was
# measured), so a very sharp peak needs less likeness. It still needs some: a short turn of the user's can peak by
# chance at one delay, and one "yes" did, at 10.4 with a likeness of 0.08.
ECHO_LIKENESS, ECHO_PEAK, SURE_PEAK, SURE_LIKENESS = 0.38, 6.0, 7.0, 0.2


def agent_in(score: float, peak: float) -> bool:
    """Is the agent's voice in the turn, going by its sound? An echo that comes back later than LAG_S is not found."""
    return (score >= SURE_LIKENESS and peak >= SURE_PEAK) or (score >= ECHO_LIKENESS and peak >= ECHO_PEAK)


def bands(samples: np.ndarray, rate: int) -> np.ndarray:
    """The spectrum's shape per 10 ms step: log energy in 16 bands less the step's own mean, shape (steps, 16); no
    step for audio shorter than one window."""
    window, hop = int(rate * WINDOW_S), int(rate * HOP_S)
    if len(samples) < window:
        return np.zeros((0, len(BAND_EDGES_HZ) - 1), np.float32)
    frames = np.lib.stride_tricks.sliding_window_view(samples, window)[::hop]
    power = np.abs(np.fft.rfft(frames * np.hanning(window), axis=1)) ** 2
    freqs = np.fft.rfftfreq(window, 1 / rate)
    edges = np.searchsorted(freqs, BAND_EDGES_HZ)
    energy = np.stack([power[:, a:max(b, a + 1)].sum(axis=1) for a, b in itertools.pairwise(edges)], axis=1)
    log = np.log10(energy + FLOOR)
    # each step keeps only the shape of its spectrum: two voices rise and fall together often enough for loudness
    # alone to look alike, but they do not move through the same sounds
    return (log - log.mean(axis=1, keepdims=True)).astype(np.float32)


def likeness(mic: np.ndarray, played: np.ndarray) -> tuple[float, float, int]:
    """(score, peak, delay in ms) for a turn against PlayedAudio.around() of it.

    score: the highest correlation of the turn's spectral shapes with the played audio's over the delays searched.
    peak: how far that score stands above the scores at the other delays, in their standard deviations: an echo
    matches at one delay only, a different voice matches nowhere in particular.
    delay: the one that scored; an echo's is the same from turn to turn.
    All zero when nothing was playing or the turn is too short to tell."""
    a, ref = bands(mic, MIC_RATE), bands(played, PLAYED_RATE)
    n = len(a)
    if n < 10 or len(ref) < n:
        return 0.0, 0.0, 0
    a = a - a.mean(axis=0)
    a_norm = float(np.sqrt((a * a).sum()))
    if a_norm < 1e-6:
        return 0.0, 0.0, 0
    scores = np.zeros(len(ref) - n + 1)
    for k in range(len(scores)):
        b = ref[k:k + n]
        b = b - b.mean(axis=0)
        b_norm = float(np.sqrt((b * b).sum()))
        if b_norm >= 1e-6:  # else silence: the agent played nothing in this stretch
            scores[k] = float((a * b).sum()) / (a_norm * b_norm)
    k = int(scores.argmax())
    if scores[k] <= 0:
        return 0.0, 0.0, 0
    rest = np.delete(scores, slice(max(0, k - PEAK_WIDTH), k + PEAK_WIDTH + 1))
    peak = float((scores[k] - rest.mean()) / (rest.std() + 1e-6)) if len(rest) > 10 else 0.0
    return float(scores[k]), peak, round((LAG_S - k * HOP_S) * 1000)


def pcm(data: bytes) -> np.ndarray:
    return np.frombuffer(data, "<i2").astype(np.float32) / 32768


class PlayedAudio:
    """The audio sent to the phone, with the second (on the playback clock) each piece starts playing."""

    def __init__(self, horizon_s: float):
        self._horizon_s = horizon_s
        self._pieces: list[tuple[float, np.ndarray]] = []  # PCM16 as sent: half the memory of floats

    def add(self, start: float, frame: bytes, now: float) -> None:
        self._pieces.append((start, np.frombuffer(frame, "<i2")))
        floor = now - self._horizon_s
        self._pieces = [p for p in self._pieces if p[0] + len(p[1]) / PLAYED_RATE >= floor]

    def cut(self, at: float) -> None:
        """Playback stopped at `at`: what had not started never played; a piece playing then ends there."""
        kept = []
        for start, samples in self._pieces:
            if start < at:
                kept.append((start, samples[:max(0, int((at - start) * PLAYED_RATE))]))
        self._pieces = kept

    def around(self, start: float, end: float) -> np.ndarray:
        """What played from LAG_S before `start` to LEAD_S after `end`: an echo is heard after it is played, so the
        turn at start..end is compared with audio played up to LAG_S earlier. Silence where nothing played."""
        t0, t1 = start - LAG_S, end + LEAD_S
        out = np.zeros(max(0, int((t1 - t0) * PLAYED_RATE)), np.float32)
        for piece_start, samples in self._pieces:
            at = round((piece_start - t0) * PLAYED_RATE)
            lo, hi = max(at, 0), min(at + len(samples), len(out))
            if lo < hi:
                out[lo:hi] = samples[lo - at:hi - at] / 32768
        return out
