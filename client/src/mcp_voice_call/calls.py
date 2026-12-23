"""The call desk: the state of one voice call and the operations an agent uses on it.

Every wait is a server long poll of at most POLL_S seconds, so a cancel or a close is noticed between two polls. The
desk sleeps only through its `pause`, when a poll came back at once with nothing new; the default pause waits on the
cancel event, so a cancel or a close cuts it short. cancel() and close() may be called from another thread while an
operation waits; the operations themselves are serialized by the caller.

One more operation may run beside them, on a thread of its own: listen_background, the listen of a host that runs it as
a background task. The desk lock then also decides who may take words, so each word reaches the agent once: while a
background listen runs, or its result waits to be fetched, the foreground operations neither look at nor take words.
"""

import contextlib
import re
import threading
import time
from collections.abc import Callable
from typing import NamedTuple

from mcp_voice_call.api import PLAIN_KINDS, ServerError

TOOL_BUDGET_S = 100  # no operation blocks longer
RING_WAIT_S = 75  # the longest one operation waits for the answer
POLL_S = 10  # one long-poll slice; a cancel is noticed between slices
SAY_FLOOR_S = 5  # the least time one say is given, even late in the budget

CALLER_MAX = 80
REASON_MAX = 200
OPENING_MAX = 300
TEXT_MAX = 1000
WAIT_MAX = 90
RING_MIN_S, RING_MAX_S = 10, 300

CLOSE_TIMEOUT_S = 3  # close() gives the hang-up request this long; the client is on its way out
RING_DEFAULT_S = 120
_RING_ENDS = {"ring_timeout": {"call": "no_answer"}, "declined": {"call": "declined"}}
_SAY_CUT = "timeout: the speech was not confirmed in time and may not have been heard"
_IN_PROGRESS = "a call is already in progress: use say, listen or hang_up"
_RINGING = "a call is already ringing: call listen to wait for the answer, or hang_up and call again"
_BUSY = "another call is in progress"  # the server allows one live call, whichever session placed it
_VOICE_DOWN = "the voice service is not ready; try again in a minute"
_SAY_FAILED = "speaking failed"
SPEECH_CHOICES = {"speed": ("slow", "normal", "fast"), "pace": ("short", "normal", "long"),
                  "listening": ("fast", "accurate")}  # the three speech settings and their values
_LANGUAGE = re.compile(r"[A-Za-z]{2}([-_][A-Za-z0-9]{2,8})?")


class ToolInputError(ValueError):
    """An argument is of the wrong type or out of range. The message names the argument, never its value."""


def _check_int(name, value, low, high):
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise ToolInputError(f"{name} must be an integer from {low} to {high}")


def _check_text(name, value, high, *, optional=False):
    if value is None and optional:
        return
    if not isinstance(value, str) or not value.strip() or len(value) > high:
        raise ToolInputError(f"{name} must be text of 1 to {high} characters")


def _check_language(value):
    if value is None:
        return
    if not isinstance(value, str) or not _LANGUAGE.fullmatch(value):
        raise ToolInputError("language must be a language code such as it or pt-BR")


def _check_speech(setting, value):
    if not isinstance(setting, str) or setting not in SPEECH_CHOICES:
        raise ToolInputError(f"setting must be one of {', '.join(SPEECH_CHOICES)}")
    if not isinstance(value, str) or value not in SPEECH_CHOICES[setting]:
        raise ToolInputError(f"{setting} must be one of {', '.join(SPEECH_CHOICES[setting])}")


def _check_spoken(name, value):
    """Text the server can speak: at least one letter or digit. Without one it is refused for good."""
    if not any(c.isalnum() for c in value):
        raise ToolInputError(f"{name} must contain at least one letter or digit")


def _detail(e):
    if e.kind in PLAIN_KINDS:
        return e.message
    return f"{e.kind}: {e.message}" if e.status is not None and e.message else e.kind


def _create_detail(e):
    if e.kind == "call_in_progress":
        return _BUSY
    if e.kind == "voice_unavailable":
        return _VOICE_DOWN
    return _detail(e)


def _failed(detail):
    return {"call": "failed", "detail": detail}


def _ended(reason, heard=None, language=None, stt_ms=None, over=None):
    result = {"call": "ended", "heard": heard, "reason": reason}
    if heard is not None:
        result["language"] = language
        if stt_ms is not None:
            result["stt_ms"] = stt_ms
    if over is not None:
        result["heard_over_speech"] = over
    return result


def _active(heard, language, said, stt_ms=None, over=None):
    """said: what the say before this result did, {} when none, else interrupted and optionally played and
    first_audio_ms. Values the server did not report are left out, to keep the result small."""
    result = {"call": "active", "heard": heard, "language": language, "interrupted": bool(said.get("interrupted"))}
    for key in ("played", "first_audio_ms"):
        if said.get(key) is not None:
            result[key] = said[key]
    if heard is not None and stt_ms is not None:
        result["stt_ms"] = stt_ms
    if over is not None:
        result["heard_over_speech"] = over
    return result


class _Words(NamedTuple):
    """Words read from an utterance reply. heard and over are joined texts, either None when it has no words; through
    is the last seq read; stt_ms the slowest speech-to-text time among them."""
    heard: str | None
    over: str | None
    language: str | None
    stt_ms: float | None
    through: int
    items: int
    over_items: int


def _end_reason(body):
    reason = body.get("ended_reason") or body.get("reason")
    return reason if isinstance(reason, str) else None


def _read_utterances(body, *, after=None, over_through=0):
    """The words of an utterance reply, past `after` when given, or None when it holds none. Items up to
    over_through, or marked over_speech, were said over the agent's speech and come apart from heard."""
    items = body.get("items")
    items = [i for i in items if isinstance(i, dict) and isinstance(i.get("seq"), int) and not isinstance(i.get("seq"), bool)
             and isinstance(i.get("text"), str)] if isinstance(items, list) else []
    if after is not None:
        items = [i for i in items if i["seq"] > after]
    if not items:
        return None
    items.sort(key=lambda i: i["seq"])
    over_items = [i for i in items if i.get("over_speech") is True or i["seq"] <= over_through]
    direct = [i for i in items if i.get("over_speech") is not True and i["seq"] > over_through]
    heard = " ".join(i["text"] for i in direct) if direct else None
    over = " ".join(i["text"] for i in over_items) if over_items else None
    language = (direct or items)[-1].get("language")
    times = [i["stt_ms"] for i in items if isinstance(i.get("stt_ms"), (int, float)) and not isinstance(i.get("stt_ms"), bool)]
    return _Words(heard, over, language if isinstance(language, str) else None, max(times) if times else None,
                  items[-1]["seq"], len(items), len(over_items))


def _with_missed(result, body):
    dropped = body.get("dropped")
    if isinstance(dropped, int) and not isinstance(dropped, bool) and dropped > 0:
        result["missed"] = dropped
    return result


class CallDesk:
    def __init__(self, client, *, opener=None, heartbeat=None, clock=time.monotonic, log=None, pause=None,
                 owner_pid=None):
        self._gw = client
        self._owner_pid = owner_pid  # the Claude Code process that owns the call, or None; never logged
        self._open = opener if opener is not None else (lambda url: False)  # url -> opened?
        self._heartbeat = heartbeat  # start(call_id) and stop(), or None
        self._clock = clock
        self._log = log
        self._lock = threading.Lock()  # guards the hand-over of the call, and who may take words; never held over I/O
        self._opening_lock = threading.Lock()  # held while the opening is spoken, so it is spoken once
        self._cancel = threading.Event()
        self._pause_given = pause
        self._pause = pause if pause is not None else self._cancel.wait  # called with seconds; a cancel cuts it short
        self.background_mode = False  # set by the MCP server once the host runs listen as a background task
        self._listening = None  # the token of the background listen that runs, or None
        self._unfetched = None  # the token of a background listen whose words wait for the host to fetch them, or None
        self._last_end = (None, None)  # (call id, reason) of the last call this desk saw end
        self._waiting = False
        self._closed = False
        self._call = None  # the call id while the call rings or is active
        self._ending = None  # the call id while hang_up ends it (its farewell is spoken), or None
        self._active = False
        self._opening = None  # until it has been spoken
        self._opening_language = None  # the language of the opening: the agent's, else English
        self._reply_language = None  # the language last reported to the agent in this call; a say without one uses it
        self._created_at = 0.0
        self._ring_deadline = 0.0
        self._seq = 0
        self._over_through = 0  # during a say's listen: utterances up to this seq were said while it was prepared

    # --- the operations -------------------------------------------------------------------------------------------

    def call_user(self, caller: str, opening: str, reason: str | None = None,
                  ring_timeout_s: int = RING_DEFAULT_S, language: str | None = None) -> dict:
        if isinstance(reason, str) and not reason.strip():
            reason = None  # an empty reason is no reason
        _check_text("caller", caller, CALLER_MAX)
        _check_text("opening", opening, OPENING_MAX)
        _check_spoken("opening", opening)
        _check_text("reason", reason, REASON_MAX, optional=True)
        _check_int("ring_timeout_s", ring_timeout_s, RING_MIN_S, RING_MAX_S)
        _check_language(language)
        if self._closed:
            return _failed("the desk is closed")
        held = self._call
        if held is not None:
            busy = self._check_held(held)
            if busy is not None:
                return busy
        try:
            made = self._gw.create(caller, reason, ring_timeout_s, self._owner_pid)
        except ServerError as e:
            self._server_error(None, e)
            return _failed(_create_detail(e))
        call_id, join_url, open_url = made.get("id"), made.get("join_url"), made.get("open_url")
        if not all(isinstance(v, str) and v for v in (call_id, join_url, open_url)):
            if isinstance(call_id, str) and call_id:
                self._end_quietly(call_id)
            return _failed("bad_response")
        now = self._clock()
        with self._lock:
            closed = self._closed
            if not closed:
                self._call, self._active, self._opening, self._seq = call_id, False, opening, 0
                self._unfetched = None  # a result of the last call never fetched is no longer anyone's
                self._opening_language, self._reply_language = language or "en", None
                self._created_at, self._ring_deadline = now, now + ring_timeout_s
        if closed:  # closed while the call was being made
            self._end_quietly(call_id)
            return _failed("the desk is closed")
        self._emit("call.created", call_id)
        if self._heartbeat is not None:
            self._heartbeat.start(call_id)
        result = {"call": "ringing", "seconds_left": self._seconds_left(), "call_id": call_id}
        if self._opened(open_url):
            result["page"] = "opened"
        else:  # the agent shows the plain link instead; it works only on this computer
            result.update(page="not_opened", join_url=join_url)
        return result

    def _opened(self, url):
        try:
            return bool(self._open(url))
        except Exception:  # noqa: BLE001 - failing to open a page must not lose the call
            return False

    def say(self, text: str, listen_s: int = 30, language: str | None = None) -> dict:
        _check_text("text", text, TEXT_MAX)
        _check_spoken("text", text)
        _check_int("listen_s", listen_s, 0, WAIT_MAX)
        _check_language(language)
        return self._waiting_operation(lambda: self._say(text, listen_s, language))

    def set_speech(self, setting: str, value: str) -> dict:
        _check_speech(setting, value)
        return self._decorate(self._set_speech(setting, value))  # no wait, so nothing for a cancel to cut short

    def listen(self, wait_s: int = 30) -> dict:
        _check_int("wait_s", wait_s, 0, WAIT_MAX)
        return self._waiting_operation(lambda: self._listen(wait_s))

    def hang_up(self, farewell: str | None = None) -> dict:
        if farewell is not None and (not isinstance(farewell, str) or len(farewell) > TEXT_MAX):
            raise ToolInputError(f"farewell must be text of at most {TEXT_MAX} characters")
        if farewell is not None and farewell.strip():
            _check_spoken("farewell", farewell)
        start = self._clock()
        with self._lock:
            call_id, active = self._call, self._active
            self._ending = call_id  # a background listen ends now: words said over the farewell are not a reply
        if call_id is None:
            return {"call": "ended"}
        # The call and its heartbeat are kept through the farewell: a slow farewell must not look like a vanished
        # client to the server, and a close() during it still has a call to end.
        if active and farewell and farewell.strip():
            try:
                extra = {"language": self._reply_language} if self._reply_language else {}
                self._said(call_id, farewell, self._gw.say(call_id, farewell, self._say_timeout(start), **extra))
            except ServerError as e:  # a farewell that failed or was cut is not worth keeping the call for
                self._server_error(call_id, e)
        with self._lock:
            if self._call == call_id:
                self._last_end = (call_id, "hangup")  # first: a background listen reads it once the call is gone
                self._call = None
            self._ending = None
        self._stop_heartbeat()
        try:
            self._gw.end(call_id)
        except ServerError as e:
            self._server_error(call_id, e)
        self._emit("call.ended", call_id, reason="hangup")
        return {"call": "ended"}

    def cancel(self) -> None:
        """A wait in progress returns at its next slice (or pause) with "cancelled": True. The desk keeps the call in
        every state and never ends it itself; it tells the server (paused), which pauses an active call and withdraws a
        ringing one, so the next operation finds it ended. Without a wait in progress it does nothing."""
        with self._lock:
            if not self._waiting:
                return
            self._cancel.set()
            call_id = self._call
        if call_id is not None:  # the page tells the user the agent was stopped; never on the caller's time
            threading.Thread(target=self._tell_paused, args=(call_id,), name="paused", daemon=True).start()

    def _tell_paused(self, call_id):
        with contextlib.suppress(Exception):  # best effort: a missed notice only leaves the page's wording as it was
            self._gw.paused(call_id)

    def close(self) -> None:
        """Ends a ringing or live call, best effort, and makes a wait in progress return. Never raises."""
        with self._lock:
            self._closed = True
            call_id, self._call = self._call, None
            self._cancel.set()
        with contextlib.suppress(Exception):
            self._stop_heartbeat()
        if call_id is None:
            return
        with contextlib.suppress(Exception):  # shutting down: close never raises
            self._end_quietly(call_id, CLOSE_TIMEOUT_S, reason="agent_gone")
            self._emit("call.ended", call_id, reason="shutdown")

    # --- the operations' bodies ---------------------------------------------------------------------------------

    def _waiting_operation(self, body):
        with self._lock:
            self._waiting = True
            if not self._closed:
                self._cancel.clear()
        try:
            result = body()
        finally:
            with self._lock:
                self._waiting = False
                cancelled = self._cancel.is_set()
        if cancelled:
            result["cancelled"] = True
        return self._decorate(result)

    def _decorate(self, result):
        call_id = self._call
        if result.get("call") in ("ringing", "active") and call_id is not None:
            result["call_id"] = call_id
        if result.get("call") in ("active", "ended") and self._reply_language is not None:
            result["reply_language"] = self._reply_language
        return result

    def _listen(self, wait_s):
        start = self._clock()
        with self._lock:
            if self._listening is None:  # the agent listens again: words of a result it never fetched are this listen's
                self._unfetched = None
        call_id = self._call
        if call_id is None:
            return _ended(None)
        if not self._active:
            stopped = self._await_answer(call_id, min(wait_s, RING_WAIT_S))
            if stopped is not None:
                return stopped
            if self._cancel.is_set():  # answered, but nobody waits for the reply any more
                return _active(None, None, {})
        stopped, said = self._speak_opening(call_id, start)
        if stopped is not None:
            return stopped
        return self._hear(call_id, min(wait_s, TOOL_BUDGET_S) - (self._clock() - start), said)

    def _say(self, text, listen_s, language=None):
        start = self._clock()
        call_id = self._call
        if call_id is None:
            return _ended(None)
        if not self._active:
            stopped = self._await_answer(call_id, 0)  # one status request: during the ring nothing is spoken
            if stopped is not None:
                return stopped
        stopped, _said = self._speak_opening(call_id, start)
        if stopped is not None:
            return stopped
        background = self.background_mode
        early = self._last_seq_waiting(call_id)
        stopped, said = self._speak(call_id, text, start, language or self._reply_language)
        if stopped is not None:  # not spoken: words waiting before it are plain words, as before
            return stopped
        if background:  # the reply comes through the background listen: the say returns once spoken
            listen_s = 0
        # Spoken: what the user said while the agent prepared it comes back as said over its speech, since the say
        # was written without it. With listen_s 0 those words are fetched at once instead of waiting.
        self._over_through = early or 0
        try:
            if listen_s == 0:
                return self._hear(call_id, 0, said) if early else _active(None, None, said)
            return self._hear(call_id, min(listen_s, TOOL_BUDGET_S - (self._clock() - start)), said)
        finally:
            self._over_through = 0

    def _set_speech(self, setting, value):
        call_id = self._call
        if call_id is None:
            return _ended(None)
        if not self._active:
            stopped = self._await_answer(call_id, 0, stop=lambda: False)  # one status request, even after an Escape
            if stopped is not None:
                return stopped
        try:
            body = self._gw.speech(call_id, setting, value)
        except ServerError as e:
            return self._on_server_error(call_id, e)
        speech = body.get("speech")
        if not isinstance(speech, dict):
            return _failed("bad_response")
        self._emit("speech.set", call_id, setting=setting, value=value)
        return {"call": "active", "speech": speech}

    def _last_seq_waiting(self, call_id):
        """The seq of the last utterance waiting past the cursor before a say, or None. A look only: the cursor, the
        acknowledgement and the reply language stay as they are (the say's text was written for the language the
        agent was told). Best effort."""
        if self._cancel.is_set():  # Escape: the words stay in the server's queue for the wake
            return None
        if not self._may_take_words():  # a background listen delivers them
            return None
        try:
            body = self._gw.listen(call_id, self._seq, 0)
        except ServerError as e:
            self._server_error(call_id, e)
            return None
        items = body.get("items") if body.get("status") == "utterance" else None
        seqs = [i["seq"] for i in items if isinstance(i, dict) and isinstance(i.get("seq"), int)
                and not isinstance(i.get("seq"), bool)] if isinstance(items, list) else []
        return max(seqs) if seqs else None

    # --- waiting ------------------------------------------------------------------------------------------------

    def _slices(self, seconds, stop=None, pause=None):
        """Long-poll lengths for a wait of `seconds`: at least one request, none past the end, none after a cancel
        (or once `stop()` is true). A slice that came back with nothing new in less than a second is followed by a
        pause for the rest of it."""
        stop = stop if stop is not None else self._cancel.is_set
        pause = pause if pause is not None else self._pause
        deadline = self._clock() + max(0, seconds)
        while not stop():
            began = self._clock()
            yield min(POLL_S, max(0, int(deadline - self._clock())))
            if int(deadline - self._clock()) <= 0:
                return
            spent = self._clock() - began
            if spent < 1:
                pause(1 - spent)

    def _await_answer(self, call_id, seconds, stop=None, pause=None):
        """None once the call is active; otherwise the result to return (still ringing, ended, failed, cancelled)."""
        for wait in self._slices(seconds, stop, pause):
            try:
                body = self._gw.status(call_id, wait)
            except ServerError as e:
                return self._on_server_error(call_id, e)
            if self._closed:
                return _ended(None)
            state = body.get("status")
            if state == "active":
                self._active = True
                self._emit("call.answered", call_id, waited_ms=int((self._clock() - self._created_at) * 1000))
                return None
            if state == "ended":
                return self._finish(call_id, _end_reason(body))
            if state != "ringing":
                return _failed("bad_response")
        if self._closed:
            return _ended(None)
        # Not answered yet, or the wait was interrupted: the call and its opening are kept either way. After a cancel
        # the server decides whether the ring goes on; the next operation finds out.
        return {"call": "ringing", "seconds_left": self._seconds_left()}

    def _hear(self, call_id, seconds, said):
        for wait in self._slices(seconds):
            try:
                body = self._gw.listen(call_id, self._seq, wait)
            except ServerError as e:
                return self._on_server_error(call_id, e)
            if self._closed:
                return _ended(None)
            self._note_language(body)
            state = body.get("status")
            if state == "utterance":
                if self._cancel.is_set():  # Escape landed during the poll: leave the words in the server's queue
                    return _active(None, None, said)
                return self._heard(call_id, body, said)
            if state == "ended":
                return self._finish(call_id, _end_reason(body))
            if state != "silence":
                return _failed("bad_response")
        if self._closed:
            return _ended(None)
        return _active(None, None, said)

    def _heard(self, call_id, body, said):
        heard, over, language, stt_ms = self._take_utterances(call_id, body)
        if heard is None and over is None:
            return _active(None, None, said)
        return _with_missed(_active(heard, language, said, stt_ms, over), body)

    def _take_utterances(self, call_id, body):
        """(heard, over, language, stt_ms) from an utterance reply, moving the cursor past it; Nones when it holds none,
        or when the words are a background listen's to deliver. over is what was said over the agent's speech, apart
        from heard; either is None when it has no words. stt_ms is the slowest speech-to-text time among them."""
        words = _read_utterances(body, over_through=self._over_through)
        if words is None:
            return None, None, None, None
        with self._lock:
            if not self._may_take_words():
                return None, None, None, None
            self._seq = max(self._seq, words.through)
        self._acknowledge(call_id)
        self._emit_heard(call_id, words)
        return words.heard, words.over, words.language, words.stt_ms

    def _emit_heard(self, call_id, words):
        self._emit("listen.heard", call_id, items=words.items, over_items=words.over_items,
                   chars=len(words.heard or "") + len(words.over or ""))

    def _may_take_words(self):
        """False while a background listen runs or its result waits to be fetched: the words are its to deliver."""
        return self._listening is None and self._unfetched is None

    # --- the background listen ----------------------------------------------------------------------------------

    def listen_background(self, cancel: threading.Event) -> tuple[dict, Callable[[], None] | None]:
        """A listen run as a background task, on a thread of its own: no time limit and no silence. It ends with words,
        the call's end (also by hang_up or close), or `cancel`. While the call rings it waits for the answer and speaks
        the opening, as listen does. Every poll tells the server it is a background poll, so the server knows the agent
        works while it waits; the first also says it is the agent acting. Words are read past the cursor without moving
        it: the commit returned with them moves it and acknowledges them, to be run once the host has the result. The
        commit is None when nothing was taken."""
        token = object()
        with self._lock:
            call_id = self._call
            self._listening, self._unfetched = token, None
        result, through = _ended(None), None
        try:
            if call_id is not None and not self._closed:
                result, through = self._listen_background(call_id, cancel)
        finally:
            with self._lock:
                if self._listening is token:
                    self._listening = None
                    if through is not None:
                        self._unfetched = token
        return self._decorate(result), (self._committer(call_id, token, through) if through is not None else None)

    def _listen_background(self, call_id, cancel):
        """(result, the last seq of the words it holds or None)."""
        def stopped():
            return cancel.is_set() or self._closed or self._call != call_id or self._ending == call_id

        pause = self._pause_given if self._pause_given is not None else cancel.wait
        while not self._active:
            ringing = self._await_answer(call_id, RING_WAIT_S, stopped, pause)
            if ringing is None:
                break
            if ringing.get("call") != "ringing":  # the ring ended, or the status failed
                return ringing, None
            if stopped():
                return self._background_stop(call_id, ringing), None
        if stopped():
            return self._background_stop(call_id, _active(None, None, {})), None
        halted, said = self._speak_opening(call_id, self._clock())
        if halted is not None:
            return halted, None
        return self._hear_background(call_id, stopped, pause, said)

    def _hear_background(self, call_id, stopped, pause, said):
        fresh = True  # every poll is a background poll; the first is also the agent acting (it clears Escape's state)
        while not stopped():
            began = self._clock()
            try:
                body = self._gw.listen(call_id, self._seq, POLL_S, background=True, fresh=fresh)
            except ServerError as e:
                if stopped():
                    break
                return self._on_server_error(call_id, e), None
            fresh = False
            if stopped():
                break
            self._note_language(body)
            state = body.get("status")
            if state == "utterance":
                words = _read_utterances(body, after=self._seq)  # a commit may have moved the cursor during the poll
                if words is not None:
                    self._emit_heard(call_id, words)
                    result = _active(words.heard, words.language, said, words.stt_ms, words.over)
                    return _with_missed(result, body), words.through
            elif state == "ended":
                return self._finish(call_id, _end_reason(body)), None
            elif state != "silence":
                return _failed("bad_response"), None
            spent = self._clock() - began
            if spent < 1:
                pause(1 - spent)
        return self._background_stop(call_id, _active(None, None, said)), None

    def _background_stop(self, call_id, cancelled):
        """The result of a background listen that stopped waiting: ended by close, hang_up or another operation, else
        the task was cancelled and `cancelled` is returned (the host drops it)."""
        if self._closed:
            return _ended(None)
        if self._ending == call_id:  # hang_up is speaking its farewell
            return _ended("hangup")
        if self._call != call_id:
            gone, reason = self._last_end
            return _ended(reason if gone == call_id else None)
        return cancelled

    def _committer(self, call_id, token, through):
        """The step the host runs once it has fetched the result: the words count as received. It runs on the MCP
        reader, so it only moves the cursor; the acknowledgement goes out on a thread of its own."""
        def commit():
            with self._lock:
                if self._unfetched is token:
                    self._unfetched = None
                if self._call != call_id:
                    return
                self._seq = max(self._seq, through)
            threading.Thread(target=self._acknowledge, args=(call_id, through), name="ack", daemon=True).start()

        return commit

    # --- speaking -----------------------------------------------------------------------------------------------

    def _speak_opening(self, call_id, start):
        with self._opening_lock:  # a background listen and a say may both find the call just answered
            if self._opening is None:
                return None, {}
            stopped, said = self._speak(call_id, self._opening, start, self._opening_language, plain_if_refused=True)
            if stopped is None:
                self._opening = None  # a cut or failed opening stays, and the next listen or say speaks it
                said.pop("first_audio_ms", None)  # a listen result is about the reply, not the opening's latency
            return stopped, said

    def _note_language(self, body):
        language = body.get("reply_language")
        if isinstance(language, str) and language:
            self._reply_language = language

    def _speak(self, call_id, text, start, language=None, *, plain_if_refused=False):
        """(None, said) when spoken, said as _active takes it; (result, {}) when the call ended or the say failed or was cut.
        The say gets what is left of the operation's budget, and at least SAY_FLOOR_S."""
        try:
            try:
                extra = {"language": language} if language is not None else {}
                body = self._gw.say(call_id, text, self._say_timeout(start), **extra)
            except ServerError as e:
                if not (plain_if_refused and language is not None and e.kind == "invalid_request_error"):
                    raise
                # The call cannot speak the opening's language: the server then reads it in its first speakable one,
                # so a refused opening is never kept for every later listen and say to trip over.
                body = self._gw.say(call_id, text, self._say_timeout(start))
        except ServerError as e:
            if e.kind == "timeout":
                self._server_error(call_id, e)
                return _failed(_SAY_CUT), {}
            return self._on_server_error(call_id, e, last_words=True), {}
        self._note_language(body)
        state = body.get("status")
        if state == "ended":  # a say reply names no end reason; the status does
            return self._finish(call_id, self._ask_end_reason(call_id)[1], last_words=True), {}
        if state == "error":  # the server could not speak it; the call goes on
            return {"heard": None, "interrupted": False, "call": "active", "detail": _SAY_FAILED}, {}
        if state not in ("spoken", "interrupted", "queued"):
            return _failed("bad_response"), {}
        self._said(call_id, text, body)
        said = {"interrupted": state == "interrupted"}
        first_audio_ms = body.get("first_audio_ms")
        if isinstance(first_audio_ms, (int, float)) and not isinstance(first_audio_ms, bool):
            said["first_audio_ms"] = first_audio_ms
        played = body.get("spoken_text")
        if state == "interrupted" and isinstance(played, str):
            said["played"] = played
        return None, said

    def _said(self, call_id, text, body):
        first_audio_ms = body.get("first_audio_ms")
        self._emit("say.done", call_id, chars=len(text),
                   first_audio_ms=first_audio_ms if isinstance(first_audio_ms, (int, float)) else None)

    # --- ends and errors ----------------------------------------------------------------------------------------

    def _check_held(self, call_id):
        """The desk holds a call: one status request (no wait) decides. None once that call has ended and the desk is
        free (also when the server no longer knows the call: 404); otherwise the refusal to return, and the call is kept."""
        try:
            body = self._gw.status(call_id, 0)
        except ServerError as e:
            self._server_error(call_id, e)
            if e.status == 404:  # the server forgot an ended call: it is over, as in _ask_end_reason
                self._finish(call_id, None)
                return None
            return _failed(_IN_PROGRESS)
        state = body.get("status")
        if state == "ended":
            self._finish(call_id, _end_reason(body))
            return None
        return _failed(_RINGING if state == "ringing" else _IN_PROGRESS)

    def _on_server_error(self, call_id, e, *, last_words=False):
        """404 or 409: the call may be gone, so the status decides. Anything else is a failure and the call is kept."""
        self._server_error(call_id, e)
        if e.status in (404, 409):
            ended, reason = self._ask_end_reason(call_id)
            if ended:
                return self._finish(call_id, reason, last_words=last_words)
        return _failed(_detail(e))

    def _ask_end_reason(self, call_id):
        """Asks for the status once: (True, reason) when the call has ended or is gone, else (False, None)."""
        try:
            body = self._gw.status(call_id, 0)
        except ServerError as e:
            self._server_error(call_id, e)
            return e.status == 404, None
        if body.get("status") == "ended":
            return True, _end_reason(body)
        return False, None

    def _finish(self, call_id, reason, *, last_words=False):
        """The server ended the call: the desk is free, and the result says how the call ended. With last_words (an end
        found by a say), what the user said before the end is fetched once first: the server keeps it a while."""
        heard = language = stt_ms = over = None
        if last_words and self._active and self._may_take_words():
            heard, over, language, stt_ms = self._last_words(call_id)
        with self._lock:
            ours = self._call == call_id
            if ours:
                self._last_end = (call_id, reason)
                self._call = None
        if ours:
            self._stop_heartbeat()
            self._emit("call.ended", call_id, reason=reason)
        if self._active:
            return _ended(reason, heard, language, stt_ms, over)
        if reason in _RING_ENDS:
            return dict(_RING_ENDS[reason])
        if reason == "error":
            return _failed("error")
        return _ended(reason)

    def _last_words(self, call_id):
        try:
            body = self._gw.listen(call_id, self._seq, 0)
        except ServerError as e:
            self._server_error(call_id, e)
            return None, None, None, None
        if body.get("status") != "utterance":
            return None, None, None, None
        return self._take_utterances(call_id, body)

    def _acknowledge(self, call_id, through=None):
        """Tells the server the words up to `through` (the cursor by default) reached the agent. Best effort: an error
        loses only a hint."""
        with contextlib.suppress(Exception):
            self._gw.ack(call_id, self._seq if through is None else through)

    def _stop_heartbeat(self):
        if self._heartbeat is not None:
            self._heartbeat.stop()

    def _end_quietly(self, call_id, timeout_s=None, reason=None):
        try:
            if reason is not None:
                self._gw.end(call_id, timeout_s, reason=reason)
            elif timeout_s is None:
                self._gw.end(call_id)
            else:
                self._gw.end(call_id, timeout_s)
        except ServerError as e:
            self._server_error(call_id, e)

    # --- helpers ------------------------------------------------------------------------------------------------

    def _say_timeout(self, start):
        return max(SAY_FLOOR_S, TOOL_BUDGET_S - (self._clock() - start))

    def _seconds_left(self):
        return max(0, round(self._ring_deadline - self._clock()))

    def _server_error(self, call_id, e):
        self._emit("server.error", call_id, level="warning", kind=e.kind, status=e.status)

    def _emit(self, event, call_id, *, level="info", **fields):
        if self._log is None:
            return
        entry = {"level": level, "event": event}
        if call_id is not None:
            entry["call_id"] = call_id
        entry.update(fields)
        with contextlib.suppress(Exception):  # a broken log must never break a tool call
            self._log(entry)
