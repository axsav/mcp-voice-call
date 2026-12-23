"""What one page socket may send (spec section 7): token buckets for audio and text, and a cap on sockets not yet joined.

Pure logic, no I/O. The clock is injected (monotonic seconds). Fragments are reassembled by the web stack before the app
sees a message, so only the per-message size is checked here.
"""
from collections.abc import Callable
from typing import Literal

MAX_FRAME_BYTES = 32 * 1024
# Real time is 32,000 bytes/s (16 kHz, 16-bit mono), so the audio budget allows twice real time with a 6 s burst.
AUDIO_BYTES_PER_S = 64_000
AUDIO_BURST_BYTES = 192_000
# What dropped audio may add up to before the socket is closed: 192,000 bytes at once, refilled at 3,200/s so old drops
# do not count against a long call. Sustained 3x real time closes after about 13 s; wire speed after about 600 frames;
# at or below about 2.1x real time the excess is only dropped.
AUDIO_DROP_BYTES_PER_S = 3_200
AUDIO_DROP_BURST_BYTES = 192_000
# One 20 ms frame: empty or tiny messages would otherwise get through without limit.
MIN_AUDIO_CHARGE = 640
TEXT_PER_S = 20
TEXT_BURST = 40
JOIN_TIMEOUT_S = 5
MAX_PENDING_SOCKETS = 32


class _Bucket:
    def __init__(self, per_s: float, burst: float, clock: Callable[[], float]) -> None:
        self._per_s = per_s
        self._burst = burst
        self._clock = clock
        self._left = float(burst)
        self._at = clock()

    def try_spend(self, amount: float) -> bool:
        now = self._clock()
        self._left = min(self._burst, self._left + max(0.0, now - self._at) * self._per_s)
        self._at = now
        if amount > self._left:
            return False
        self._left -= amount
        return True


class SocketBudget:
    """One per page connection; a resumed connection gets a fresh one, with both buckets full."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._audio = _Bucket(AUDIO_BYTES_PER_S, AUDIO_BURST_BYTES, clock)
        self._drops = _Bucket(AUDIO_DROP_BYTES_PER_S, AUDIO_DROP_BURST_BYTES, clock)
        self._text = _Bucket(TEXT_PER_S, TEXT_BURST, clock)

    def audio(self, n_bytes: int) -> Literal["pass", "drop", "close"]:
        """Pass when the audio budget pays; drop when it does not but the drop budget absorbs it; close otherwise."""
        if n_bytes > MAX_FRAME_BYTES:
            return "close"
        charge = max(n_bytes, MIN_AUDIO_CHARGE)
        if self._audio.try_spend(charge):
            return "pass"
        return "drop" if self._drops.try_spend(charge) else "close"

    def text(self, n_bytes: int = 0) -> Literal["pass", "close"]:
        if n_bytes > MAX_FRAME_BYTES:
            return "close"
        return "pass" if self._text.try_spend(1) else "close"


class PendingSlots:
    """Sockets that have not joined yet, for the whole server. Non-blocking."""

    def __init__(self, limit: int = MAX_PENDING_SOCKETS) -> None:
        self._limit = limit
        self._taken = 0

    def try_take(self) -> bool:
        if self._taken >= self._limit:
            return False
        self._taken += 1
        return True

    def release(self) -> None:
        self._taken = max(0, self._taken - 1)
