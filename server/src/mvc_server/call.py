"""One live call: where the agent side (say / listen) and the phone side (next_say / heard) meet.

Pure asyncio, no I/O. Time comes from an injected clock so the timers are testable.
Nothing here logs or stores the text of a say or of an utterance.
"""
import asyncio
import time
from collections import deque
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass

from mvc_server.choices import SpeechChoices
from mvc_server.config import Settings
from mvc_server.languages import ESCAPE_CUE, QUIET_FAREWELL, next_reply_language, normalise, voice_language
from mvc_server.sentences import split_sentences

WAKE_GAP_S = 5  # a watcher re-polls within moments of a poll ending: that gap is not a missing watcher


class CallNotActive(Exception): ...
class SayRateLimited(Exception): ...
class UnknownSetting(Exception): ...
class TextTooLong(Exception): ...
class BlankText(Exception):
    """The text has nothing to speak: it is blank, or has no letter or digit in it."""
class LanguageNotSpeakable(Exception):
    """A say named a language this call has no voice for."""
    def __init__(self, speakable: tuple):
        super().__init__(f"language: one of {', '.join(speakable)}")
        self.speakable = speakable
class TtsFailed(Exception):
    """Raised out of say() when the phone session could not synthesise the text."""


@dataclass(frozen=True)
class Utterance:
    seq: int
    text: str
    language: str
    duration_ms: int
    stt_ms: int
    endpoint_ms: int
    over_speech: bool = False  # heard while the agent was speaking


@dataclass(frozen=True)
class SayResult:
    status: str  # spoken | interrupted | ended | queued | error
    spoken_text: str
    first_audio_ms: "int | None"


@dataclass(frozen=True)
class ListenResult:
    status: str  # utterance | silence | ended
    items: tuple = ()
    dropped: int = 0
    reason: "str | None" = None


@dataclass(frozen=True)
class WakeResult:
    status: str  # wake | none | superseded | ended
    items: tuple = ()  # (Utterance, before_escape: bool)


@dataclass
class SayItem:
    text: str
    done: asyncio.Future
    final: "str | None" = None  # end the call with this reason after speaking
    taken: bool = False  # set by next_say(): from then on the phone session owns `done`
    language: str = "en"  # the voice it is spoken in: the call's voice for this language, read before each sentence


_RATE_WINDOW_S = 60


class Call:
    def __init__(self, id: str, *, caller: str, reason: "str | None", languages: tuple, ring_timeout_s: int,
                 quiet_timeout_s: int, settings: Settings, clock: Callable[[], float] = time.monotonic,
                 wall_clock: Callable[[], float] = time.time, owner_pid: "int | None" = None,
                 key_name: "str | None" = None, speakable: tuple = ("en",), voices: "dict | None" = None):
        self.id = id
        self.key_name = key_name  # the API key that made this call; its revocation ends the call
        self.owner_pid = owner_pid  # the Claude Code process that owns this call; never logged
        self.caller = caller
        self.reason = reason
        self.languages = languages
        self.speakable = speakable  # the listening languages the call can speak, in listening order
        english = settings.voice if voice_language(settings.voice) == "en" else "af_heart"
        self.voices: dict[str, str] = dict(voices) if voices is not None else {"en": english}  # language -> voice
        self.speech = SpeechChoices(speed=settings.speaking_speed, listening=settings.listening)  # pace starts normal
        self.reply_language = speakable[0]  # the language of the agent's next say: follows what the user speaks
        self.status = "ringing"
        self.ended_reason: str | None = None
        self.answered_at: float | None = None
        self.answered_wall_at: float | None = None  # epoch seconds of the answer, for reporting; timers use answered_at
        self.ended_at: float | None = None
        self._ring_timeout_s = ring_timeout_s
        self._quiet_timeout_s = quiet_timeout_s
        self._settings = settings
        self._clock = clock
        self._wall_clock = wall_clock
        self._created_at = clock()
        self._last_activity = self._created_at
        self._last_heartbeat = self._created_at  # not agent activity: a client that beats but never speaks is quiet
        self._away_since: float | None = None
        self.paused = False  # the agent was stopped (Escape): it cannot act until its next say or listen request
        self.session_id: str | None = None  # the agent session bound to this call
        self.awaiting_words = False  # Escape stopped the agent: the user's next words are for it, not yet handed over
        self.resumed = False  # the agent is back at work outside a voice tool (woken or typed); a say or listen clears it
        self.on_escape: Callable[[], None] | None = None  # set by the phone session
        self.on_speech: Callable[[str, str], None] | None = None  # set by the phone session
        self._escape_seq = 0
        self._received = 0  # highest seq the client says the agent received: each listen's `after`, and ack()
        self._handed = 0  # highest seq a wake handed over
        self._background_returned = 0  # highest seq a background listen returned: the ack that settles it may not have come yet
        self._wake_waiting = 0  # wake requests in flight
        self._last_wake_at = float("-inf")  # when the last wake request ended: the watcher re-polls within moments
        self._wake_token = 0
        self.background = False  # a background poll was seen: the agent works while listen waits, so it is never quiet
        self._background_listening = 0  # background polls in flight: they, not a wake, hand over the words
        self._agent_waiting = 0  # say and listen requests in flight: an agent waiting on its own request is not quiet
        self._farewell_queued = False
        self._say_times: deque = deque()
        self._say_queue: asyncio.Queue = asyncio.Queue()
        self._pending: list = []  # SayItems not yet resolved (SayItem is unhashable)
        self._heard: deque = deque(maxlen=settings.heard_keep)
        self._seq = 0
        self._waiters: list = []  # futures woken on any change

    # --- change notification -------------------------------------------------

    def _notify(self) -> None:
        waiters, self._waiters = self._waiters, []
        for w in waiters:
            if not w.done():
                w.set_result(None)

    async def _wait_change(self, timeout: float) -> None:
        if timeout <= 0:
            return
        w = asyncio.get_running_loop().create_future()
        self._waiters.append(w)
        try:
            await asyncio.wait_for(w, timeout)
        except asyncio.TimeoutError:
            pass
        finally:
            if w in self._waiters:
                self._waiters.remove(w)

    # --- status --------------------------------------------------------------

    async def wait_status(self, known: "str | None", wait_s: float) -> str:
        loop = asyncio.get_running_loop()
        end = loop.time() + wait_s
        while self.status == known:
            remaining = end - loop.time()
            if remaining <= 0:
                break
            await self._wait_change(remaining)
        return self.status

    def answer(self) -> None:
        if self.status != "ringing":
            return
        self.status = "active"
        self.answered_at = self._clock()
        self.answered_wall_at = self._wall_clock()
        self._last_activity = self.answered_at
        self._notify()

    def decline(self) -> None:
        if self.status == "ringing":
            self.end("declined")

    def end(self, reason: str) -> None:
        if self.status == "ended":
            return
        self.status = "ended"
        self.ended_reason = reason
        self.ended_at = self._clock()
        for item in list(self._pending):
            if not item.done.done():
                item.done.set_result(SayResult("ended", "", None))
        self._pending.clear()
        self._say_queue.put_nowait(None)  # wakes next_say()
        self._notify()

    def phone_attached(self, attached: bool) -> None:
        if attached:
            self._away_since = None
        elif self._away_since is None:
            self._away_since = self._clock()

    def set_speech(self, setting, value) -> bool:
        """Changes one speech choice; False, and no change, for an unknown setting or value."""
        return self.speech.set(setting, value)

    def agent_set_speech(self, setting: str, value: str) -> None:
        """The agent changes one speech choice; the phone session, if any, is told so its page can show it."""
        if self.status != "active":
            raise CallNotActive(self.status)
        if not self.set_speech(setting, value):
            raise UnknownSetting()
        if self.on_speech is not None:
            self.on_speech(setting, value)

    def set_voice(self, voice_id: str) -> None:
        """Sets the voice of its own language only; applies from the next sentence the phone session speaks, also in
        the middle of a say."""
        language = voice_language(voice_id)
        if language in self.speakable:
            self.voices[language] = voice_id

    def voice_for(self, language: str) -> str:
        return self.voices[language]

    def heartbeat(self) -> None:
        self._last_heartbeat = self._clock()

    def bind(self, session_id: str) -> bool:
        """Tie the call to an agent session; a different session supersedes the waiting wake request.
        Returns whether the binding changed."""
        if session_id == self.session_id:
            return False
        self.session_id = session_id
        self._wake_token += 1
        self._notify()
        return True

    def pause(self) -> None:
        """The agent's client says it was stopped. Not agent activity: the quiet timer runs on."""
        if self.status == "ringing":
            self.end("agent_stopped")
        elif self.status == "active" and not self.paused:
            self.paused = True
            self._notify()

    def escape(self) -> None:
        """Escape: the agent was stopped and the user's next words are for it."""
        if self.status == "ringing":
            self.end("agent_stopped")
        elif self.status == "active" and not self.awaiting_words:
            self.paused = True
            self.awaiting_words = True
            self.resumed = False
            self._last_activity = self._clock()  # the wait for words starts now
            self._escape_seq = self._seq
            self._notify()
            if self.on_escape is not None:
                self.on_escape()

    def typed(self) -> None:
        """The user typed to the agent: it is back at work without a voice tool."""
        if self.awaiting_words:
            self.awaiting_words = False
            self.resumed = True
            self._last_activity = self._clock()  # the wait for words was not quiet: count from now
            self._notify()

    def ack(self, through: int) -> None:
        """The client handed heard words up to `through` to the agent: they count as received."""
        self._received = max(self._received, min(through, self._seq))
        if self.background:  # a delivered result: the agent is back
            self._clear_pause_state()

    def queue_cue(self) -> None:
        """The spoken cue after Escape: not the agent's say, so outside the rate limit and the agent request."""
        if self.status == "active":
            self._enqueue(ESCAPE_CUE[self.reply_language])

    @property
    def pause_state(self) -> tuple:
        return (self.paused, self.awaiting_words, self.resumed)

    async def wait_pause_state_change(self, known: tuple) -> tuple:
        """Returns the pause state once it differs from `known`, or at the end of the call."""
        while self.pause_state == known and self.status != "ended":
            await self._wait_change(60)
        return self.pause_state

    async def wait_wake(self, wait_s: float) -> WakeResult:
        """Wait for the user's words after Escape; hands over everything not yet delivered."""
        self._wake_token += 1
        token = self._wake_token
        self._notify()  # the older wait notices its token is stale
        self._wake_waiting += 1
        try:
            loop = asyncio.get_running_loop()
            end = loop.time() + wait_s
            while True:
                if token != self._wake_token:
                    return WakeResult("superseded")
                if self.status == "ended":
                    return WakeResult("ended")
                floor = max(self._received, self._handed, self._background_returned)
                if self.awaiting_words and not self._background_listening and any(u.seq > max(self._escape_seq, floor) for u in self._heard):
                    items = tuple((u, u.seq <= self._escape_seq) for u in self._heard if u.seq > floor)
                    self._handed = items[-1][0].seq
                    self._last_activity = self._clock()
                    self.awaiting_words = False
                    self.resumed = True
                    self._notify()
                    return WakeResult("wake", items)
                remaining = end - loop.time()
                if remaining <= 0:
                    return WakeResult("none")
                await self._wait_change(remaining)
        finally:
            self._wake_waiting -= 1
            self._last_wake_at = self._clock()

    # --- agent side ----------------------------------------------------------

    def _clear_pause_state(self) -> None:
        if self.paused or self.awaiting_words or self.resumed:
            self.paused = self.awaiting_words = self.resumed = False
            self._notify()

    @contextmanager
    def _agent_request(self, background: bool = False, fresh: bool = False):
        """A say or listen in flight: the quiet timer holds until it ends, then counts from its end.
        A background poll is not the agent acting: it leaves Escape's state alone. The first poll of a background listen
        (fresh) is the agent acting, and still a background poll."""
        self._agent_waiting += 1
        self._last_activity = self._clock()
        if background:
            self._background_listening += 1
        if fresh or not background:
            self._clear_pause_state()
        try:
            yield
        finally:
            if background:
                self._background_listening -= 1
            self._agent_waiting -= 1
            self._last_activity = self._clock()

    def _enqueue(self, text: str, final: "str | None" = None, language: "str | None" = None) -> SayItem:
        item = SayItem(text, asyncio.get_running_loop().create_future(), final, language=language or self.reply_language)
        self._pending.append(item)
        item.done.add_done_callback(lambda _f, i=item: self._pending.remove(i) if i in self._pending else None)
        self._say_queue.put_nowait(item)
        return item

    async def say(self, text: str, wait: bool = True, language: "str | None" = None) -> SayResult:
        if self.status != "active":
            raise CallNotActive(self.status)
        if language is not None:
            language = normalise(language)
            if language not in self.speakable:
                raise LanguageNotSpeakable(self.speakable)
        if not split_sentences(text):  # the same pieces the phone session would speak: none
            raise BlankText()
        if len(text) > self._settings.say_max_chars:
            raise TextTooLong()
        now = self._clock()
        while self._say_times and self._say_times[0] <= now - _RATE_WINDOW_S:
            self._say_times.popleft()
        if len(self._say_times) >= self._settings.say_per_minute:
            raise SayRateLimited()
        self._say_times.append(now)
        with self._agent_request():
            item = self._enqueue(text, language=language)
            if not wait:
                return SayResult("queued", "", None)
            try:
                return await asyncio.shield(item.done)
            except asyncio.CancelledError:
                if not item.taken:
                    item.done.cancel()  # still queued: drop it; next_say() skips finished items
                raise  # taken: the session keeps `done` and may still resolve it

    async def listen(self, after: int, wait_s: float, background: bool = False, fresh: bool = False) -> ListenResult:
        """background: a poll of a background listen, which hands over the words it returns; fresh: its first poll."""
        self._received = max(self._received, min(after, self._seq))
        if background:
            self.background = True
        with self._agent_request(background, fresh and background):
            loop = asyncio.get_running_loop()
            end = loop.time() + wait_s
            while True:
                result = self._collect(max(after, self._handed))
                if result is not None:
                    if background and result.items:
                        self._background_returned = max(self._background_returned, result.items[-1].seq)
                    return result
                remaining = end - loop.time()
                if remaining <= 0:
                    return ListenResult("silence")
                await self._wait_change(remaining)

    def _collect(self, after: int) -> "ListenResult | None":
        items = tuple(u for u in self._heard if u.seq > after)
        if items:
            lowest = self._seq - len(self._heard) + 1
            return ListenResult("utterance", items, max(0, lowest - after - 1))
        if self.status == "ended":
            return ListenResult("ended", reason=self.ended_reason)
        return None

    # --- phone side ----------------------------------------------------------

    async def next_say(self) -> "SayItem | None":
        while True:
            if self.status == "ended" and self._say_queue.empty():
                return None
            item = await self._say_queue.get()
            if item is None:
                continue  # end() sentinel; the status check above returns None
            if item.done.done():
                continue
            item.taken = True
            return item

    def heard(self, text: str, language: str, duration_ms: int, stt_ms: int, endpoint_ms: int,
              over_speech: bool = False) -> Utterance:
        self._seq += 1
        u = Utterance(self._seq, text, language, duration_ms, stt_ms, endpoint_ms, over_speech)
        self._heard.append(u)
        self.reply_language = next_reply_language(self.reply_language, text, language, self.speakable)
        self._notify()
        return u

    # --- timers --------------------------------------------------------------

    def tick(self) -> None:
        """Apply the time limits, in order: ring, heartbeat, maximum duration, phone away, quiet agent."""
        if self.status == "ended":
            return
        now = self._clock()
        if self.status == "ringing" and now - self._created_at >= self._ring_timeout_s:
            self.end("ring_timeout")
            return
        if now - self._last_heartbeat >= self._settings.heartbeat_timeout_s:
            self.end("agent_gone")
        elif self.status == "ringing":
            return
        elif now - self.answered_at >= self._settings.max_call_s:
            self.end("max_duration")
        elif self._away_since is not None and now - self._away_since >= self._settings.phone_away_s:
            self.end("user_left")
        elif now - self._last_activity >= self._quiet_timeout_s and not self._farewell_queued and not self._agent_waiting and not self.background \
                and not (self.awaiting_words and (self._wake_waiting or now - self._last_wake_at < WAKE_GAP_S)):
            if self._away_since is None:
                self._farewell_queued = True
                self._enqueue(QUIET_FAREWELL[self.reply_language], final="agent_quiet")
            else:
                self.end("agent_quiet")
