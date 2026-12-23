"""Slowing down guesses made through the network address.

Docker Desktop hides each device's real address, so the server cannot lock out one address. Instead every failed key
or secret that came through the proxy raises a server-wide count, and while the count is high each failed attempt
waits longer before it is answered. A right key or secret is never delayed.
"""
from collections import deque
from collections.abc import Callable


class FailureGate:
    """Counts recent failures: the first `free` in `window_s` cost nothing, then each further one doubles the wait
    (`base_delay_s`, twice that, ...) up to `max_delay_s`."""

    def __init__(self, clock: Callable[[], float], *, window_s: float = 60.0, free: int = 10,
                 base_delay_s: float = 0.25, max_delay_s: float = 5.0):
        self._clock = clock
        self._window_s = window_s
        self._free = free
        self._base = base_delay_s
        self._max = max_delay_s
        self._times: deque[float] = deque(maxlen=free + 64)  # the delay saturates long before

    def _trim(self) -> None:
        cutoff = self._clock() - self._window_s
        while self._times and self._times[0] <= cutoff:
            self._times.popleft()

    def record_failure(self) -> None:
        self._trim()
        self._times.append(self._clock())

    def delay_s(self) -> float:
        """How long the next failed attempt should wait."""
        self._trim()
        over = len(self._times) - self._free
        if over <= 0:
            return 0.0
        return min(self._base * 2 ** min(over - 1, 32), self._max)
