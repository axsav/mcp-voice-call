"""Turn detector: decides where the user's utterance starts and ends.

Takes 20 ms PCM frames plus a speech probability for each; no I/O and no model.
"""
from collections import deque
from dataclasses import dataclass

from mvc_server.config import Settings

FRAME_BYTES = 640  # 20 ms of 16 kHz, 16-bit mono PCM
FRAME_MS = 20
TRACE_BEFORE_MS, TRACE_AFTER_MS = 500, 300  # around the end of a run too short for a turn, for the log


@dataclass(frozen=True)
class Turn:
    audio: bytes
    duration_ms: int
    endpoint_ms: int  # silence waited before the cut; 0 for tap-to-talk and for the max-length cut


def level(audio: bytes) -> float:
    """How loud PCM16 audio is: its root mean square, in percent of full scale."""
    samples = memoryview(audio).cast("h")
    return (sum(v * v for v in samples) / len(samples)) ** 0.5 / 327.68 if len(samples) else 0.0


class TurnDetector:
    def __init__(self, s: Settings):
        self._s = s
        self._pre_frames = s.pre_roll_ms // FRAME_MS
        self._tail_frames = s.tail_ms // FRAME_MS
        self._min_frames = -(-s.min_speech_ms // FRAME_MS)
        self._end_frames = -(-s.end_silence_ms // FRAME_MS)
        self._gap_frames = s.speech_gap_ms // FRAME_MS
        self._max_frames = s.max_utterance_s * 1000 // FRAME_MS
        self.short_runs = 0  # speech that stayed under min_speech_ms and so opened no turn; kept over a reset
        self.longest_short_ms = 0
        # (ms, level %, the speech probability of each frame from TRACE_BEFORE_MS before the run's end to
        # TRACE_AFTER_MS after it) of each such run, ready to be taken once the frames after it have come
        self.passed_over: list[tuple[int, float, tuple[float, ...]]] = []
        self._trace: deque = deque(maxlen=(TRACE_BEFORE_MS + TRACE_AFTER_MS) // FRAME_MS)
        self._awaiting: list[list] = []  # [ms, level, frames still to come] of runs whose trace is not complete
        self.reset()

    def set_end_silence(self, ms: int) -> None:
        """Changes the silence that ends a turn, at once; the counters of an open turn are kept."""
        self._end_frames = max(1, -(-ms // FRAME_MS))

    def take_passed_over(self) -> list[tuple[int, float, tuple[float, ...]]]:
        """The runs passed over since the last call, for a log line each."""
        taken, self.passed_over = self.passed_over, []
        return taken

    def reset(self) -> None:
        self._pre: deque = deque(maxlen=self._pre_frames)  # silence before an unconfirmed run
        self._pending: list = []  # frames of an unconfirmed run, from its first speech frame on
        self._pending_speech = 0  # how many of them are speech
        self._pause = 0  # frames without speech at the end of _pending
        self._buf: list = []  # frames of the current turn
        self._speaking = False  # a speech run was confirmed; the turn is open
        self._talking = False  # tap-to-talk is held down
        self._last_speech = 0  # number of frames in _buf up to and including the last speech frame
        self._silence_frames = 0
        self._speech_frames = 0
        self.speaking_ms = 0

    def feed(self, frame: bytes, prob: float) -> Turn | None:
        if len(frame) != FRAME_BYTES:
            raise ValueError(f"frame must be {FRAME_BYTES} bytes, got {len(frame)}")
        self._trace.append(prob)
        for run in self._awaiting:
            run[2] -= 1
        while self._awaiting and self._awaiting[0][2] <= 0:
            ms, loud, _ = self._awaiting.pop(0)
            self.passed_over.append((ms, loud, tuple(self._trace)))
        if self._talking:
            self._buf.append(frame)
            return self._cut_if_full()
        is_speech = prob >= self._s.vad_threshold
        if not self._speaking:
            self._feed_idle(frame, is_speech)
            return None
        self._buf.append(frame)
        if is_speech:
            self._last_speech = len(self._buf)
            self._silence_frames = 0
            self._speech_frames += 1
        else:
            self._silence_frames += 1
            self._speech_frames = 0
        self.speaking_ms = self._speech_frames * FRAME_MS
        if self._silence_frames >= self._end_frames:
            return self._end_turn()
        return self._cut_if_full()

    def talk(self, down: bool) -> Turn | None:
        if down:
            self.reset()
            self._talking = True
            return None
        if not self._talking:
            return None
        turn = self._make_turn(self._buf, 0)
        self.reset()
        return turn

    def _feed_idle(self, frame: bytes, is_speech: bool) -> None:
        """Before a turn: speech adds up to min_speech_ms over pauses of at most speech_gap_ms, so a short word
        whose sound dips in the middle still opens a turn; a longer pause starts the count again."""
        if is_speech:
            self._pending.append(frame)
            self._pending_speech += 1
            self._pause = 0
            if self._pending_speech >= self._min_frames:
                self._buf = list(self._pre) + self._pending
                self._drop_pending()
                self._pre.clear()
                self._speaking = True
                self._last_speech = len(self._buf)
                self._speech_frames = self._min_frames
                self._silence_frames = 0
                self.speaking_ms = self._speech_frames * FRAME_MS
        elif self._pending and self._pause < self._gap_frames:
            self._pending.append(frame)
            self._pause += 1
        else:
            if self._pending:  # speech too short to open a turn: counted, so a log can show speech that went unheard
                ms = self._pending_speech * FRAME_MS
                self.short_runs += 1
                self.longest_short_ms = max(self.longest_short_ms, ms)
                self._awaiting.append([ms, level(b"".join(self._pending)),
                                       max(1, TRACE_AFTER_MS // FRAME_MS - self._pause)])
            self._pre.extend(self._pending)
            self._drop_pending()
            self._pre.append(frame)

    def _drop_pending(self) -> None:
        self._pending, self._pending_speech, self._pause = [], 0, 0

    def _end_turn(self) -> Turn | None:
        endpoint_ms = self._silence_frames * FRAME_MS
        kept = self._buf[: self._last_speech + self._tail_frames] if self._last_speech else []
        turn = self._make_turn(kept, endpoint_ms)
        self.reset()
        return turn

    def _cut_if_full(self) -> Turn | None:
        if len(self._buf) < self._max_frames:
            return None
        turn = self._make_turn(self._buf, 0)
        self._buf = []
        self._last_speech = 0
        return turn

    @staticmethod
    def _make_turn(frames: list, endpoint_ms: int) -> Turn | None:
        if not frames:
            return None
        return Turn(b"".join(frames), len(frames) * FRAME_MS, endpoint_ms)
