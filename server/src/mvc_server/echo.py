"""Echo rule: tells the agent's own voice, heard back through the speakers, from the user's speech.

Pure, no I/O: the caller passes the text the agent was saying at that moment. The caller asks only for a turn
that has the agent's voice in it (likeness.py): without it the words are the user's, whatever they are.
Words are lower case with punctuation and apostrophes dropped ("I'll" -> "ill").
- No words: never echo.
- Up to 2 words: echo only if every word is in the playing sentences.
- 3 or more words: echo if the longest common subsequence with the surrounding sentences
  covers at least ECHO_SHARE of the transcript's words, unless 2 or more words in a row are ones the
  surrounding sentences do not contain (the user spoke over the echo).
"""
import unicodedata

ECHO_SHARE = 0.7


def _in_word(ch: str) -> bool:
    return ch.isalnum() or ch == "_" or ch in "'\u2019" or unicodedata.category(ch) in ("Mn", "Mc")


def words(text: str) -> list[str]:
    """Combining marks (Hindi vowel signs, nasal marks) stay inside their word: `\\w` alone would cut it there."""
    cleaned = "".join(ch if _in_word(ch) else " " for ch in text.lower())
    return [w for w in (t.replace("'", "").replace("\u2019", "") for t in cleaned.split()) if w]


def _aligned(a: list[str], b: list[str]) -> list[bool]:
    """For each word of `a`: is it in a longest common subsequence with `b`?"""
    t = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) - 1, -1, -1):
        for j in range(len(b) - 1, -1, -1):
            t[i][j] = t[i + 1][j + 1] + 1 if a[i] == b[j] else max(t[i + 1][j], t[i][j + 1])
    hit, i, j = [False] * len(a), 0, 0
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            hit[i], i, j = True, i + 1, j + 1
        elif t[i + 1][j] >= t[i][j + 1]:
            i += 1
        else:
            j += 1
    return hit


def is_echo(transcript: str, playing: str, around: str) -> bool:
    """`playing`: the sentences overlapping the turn; `around`: the sentence before them plus `playing`.

    Known limit: a single word of the user's over an echo ("should I do instead no") is still dropped;
    two or more in a row are kept.
    """
    heard = words(transcript)
    if not heard:
        return False
    if len(heard) <= 2:
        spoken = set(words(playing))
        return all(w in spoken for w in heard)
    ref = words(around)
    hit = _aligned(heard, ref)
    if sum(hit) < ECHO_SHARE * len(heard):
        return False
    known = set(ref)
    run = 0
    for h, w in zip(hit, heard):  # the user's words over the echo: a run of 2+ words the agent never said
        run = run + 1 if not h and w not in known else 0
        if run >= 2:
            return False
    return True


class SpokenLog:
    """Sentences the agent has played, with the seconds (on the playback clock) each one occupies."""

    def __init__(self, horizon_s: float):
        self._horizon_s = horizon_s
        self._items: list[tuple[float, float, str]] = []

    def add(self, start: float, end: float, sentence: str, now: float) -> None:
        """Log a sentence; forget what ended more than the horizon before `now` (TTS runs ahead of playback)."""
        self._items.append((start, end, sentence))
        floor = now - self._horizon_s
        self._items = [it for it in self._items if it[1] >= floor]

    def cut(self, at: float) -> None:
        """Playback stopped at `at`: what had not started never played; what was playing ends there."""
        self._items = [(s, min(e, at), t) for s, e, t in self._items if s < at]

    def match(self, start: float, end: float, guard_s: float) -> tuple[str, str]:
        """(playing, around) for a turn spanning start..end.

        The echo tail: a sentence also counts for guard_s after it ends, but only up to the next
        sentence's start, so back-to-back sentences get no guard and a gap gets at most guard_s.
        """
        hits = [
            i for i, (s, e, _) in enumerate(self._items)
            if s < end and start < self._tail_end(i, guard_s)
        ]
        if not hits:
            return "", ""
        playing = " ".join(self._items[i][2] for i in hits)
        before = self._items[hits[0] - 1][2] + " " if hits[0] > 0 else ""
        return playing, before + playing

    def _tail_end(self, i: int, guard_s: float) -> float:
        """Where sentence i's echo tail ends; "next" is the next entry by insertion order, which is time order
        because playback is sequential."""
        end = self._items[i][1]
        if i + 1 == len(self._items):
            return end + guard_s
        return min(end + guard_s, max(self._items[i + 1][0], end))
