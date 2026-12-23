"""One phone connection driving one Call.

The reader takes microphone frames and control messages from the phone, finds the user's
turns and hands them to speech-to-text; the speaker takes the agent's says from the call,
synthesises them sentence by sentence and streams the audio to the phone.
Nothing here logs the text of a say or of a transcript: only the call id, sizes and timings.
"""
import asyncio
import contextlib
import json
import logging
import time
from collections import deque
from collections.abc import Callable
from contextlib import aclosing
from typing import Protocol

from mvc_server.budgets import SocketBudget
from mvc_server.call import Call, SayItem, SayResult, TtsFailed
from mvc_server.config import Settings
from mvc_server.echo import SpokenLog, is_echo, words
from mvc_server.languages import PREVIEW_TEXT, voice_language
from mvc_server.likeness import PlayedAudio, agent_in, likeness, pcm
from mvc_server.sentences import split_sentences
from mvc_server.speech import Stt, Transcript, Tts, Vad
from mvc_server.turns import FRAME_BYTES, Turn, TurnDetector, level

log = logging.getLogger(__name__)

PING_EVERY_S = 15.0
SHORT_RUN_LOG_MS = 100  # a run of speech too short for a turn is logged from this length
AUDIO_FRAME_MAX = 1920  # bytes to the phone per frame: 40 ms of 24 kHz PCM16 mono
AUDIO_BYTES_PER_S = 24000 * 2
MAX_CONTROL_CHARS = 4096  # longer text frames are ignored unparsed
PREVIEWS_PER_MINUTE = 6
PREVIEW_WINDOW_S = 60
CLOSE_POLICY = 1008  # websocket close code: a message the budget refuses
MAX_PENDING_TURNS = 3  # turns waiting for speech-to-text; more are dropped (each holds up to 60 s of audio)


class Phone(Protocol):
    async def receive(self) -> "bytes | str | None": ...  # None: the socket closed
    async def send_bytes(self, b: bytes) -> None: ...
    async def send_json(self, m: dict) -> None: ...
    async def close(self, code: int) -> None: ...


class PhoneSession:
    def __init__(self, call: Call, phone: Phone, *, vad: Vad, stt: Stt, tts: Tts, settings: Settings,
                 voices: frozenset[str], budget: SocketBudget, on_answer: Callable[[], bool],
                 clock: Callable[[], float] = time.monotonic, on_request: Callable[[str], None] = lambda kind: None,
                 likeness: Callable = likeness):
        self._call = call
        self._ids = {"call_id": call.id}  # extra for every log line
        self._phone = phone
        self._vad = vad
        self._stt = stt
        self._tts = tts
        self._s = settings
        self._voices = voices
        self._budget = budget
        self._on_answer = on_answer  # False: the call was already answered from another page
        self._on_request = on_request  # "give" or "move_ticket": the line's business, not the session's
        self._clock = clock
        self._detector = TurnDetector(settings)
        self._turns = 0  # turns the speech detection made, and the loudest sample it was given: for the closing log line
        self._loudest = 0
        self._detector.set_end_silence(call.speech.end_silence_ms(settings.end_silence_ms))  # the call's pace
        self._muted = False
        self._closed = False  # the socket is gone: send nothing more
        self._state: str | None = None
        self._turn_open = False  # the detector has heard speech in the current turn
        self._turn_started_at: float | None = None  # when the open turn's speech began, on the session clock
        self._spoken = SpokenLog(horizon_s=settings.max_utterance_s + 5)  # what the agent has played, and when
        self._played = PlayedAudio(horizon_s=settings.max_utterance_s + 5)  # its sound: is its voice in a turn?
        self._likeness = likeness
        self._transcribing = 0  # turns handed to speech-to-text and not yet answered
        self._stt_lock = asyncio.Lock()  # one transcription at a time, delivered in turn order
        self._stt_tasks: set = set()
        self._play: asyncio.Task | None = None  # the say being spoken; cancelling it interrupts
        self._first_audio_at: float | None = None
        self._play_end = 0.0  # when the audio sent so far has finished playing on the phone
        self._sentence_ends: list = []  # (play end, sentence) for each sentence fully sent
        self._played_out = False  # the say's audio has all been sent and its playing time has passed
        self._preview: asyncio.Task | None = None  # a voice preview being streamed
        self._preview_times: deque = deque()
        self._say_active = False  # a say is being started, spoken or settled: previews are refused until it is over
        self._announcements: set = set()  # sends of the agent's speech changes, still on their way
        self._refused = False  # the answer was refused: the session stops without touching the call
        call.on_speech = self._on_agent_speech  # the call's phone from now on, before run() starts

    # --- lifetime ------------------------------------------------------------

    async def run(self) -> None:
        self._call.phone_attached(True)
        self._call.on_escape = self._on_escape
        tasks: list = []
        try:
            await self._set_state({"ringing": "ringing", "active": self._rest_state()}.get(self._call.status))
            reader = asyncio.create_task(self._read_loop())
            speaker = asyncio.create_task(self._speak_loop())
            tasks = [reader, speaker, asyncio.create_task(self._ping_loop()), asyncio.create_task(self._pause_loop())]
            await asyncio.wait({reader, speaker}, return_when=asyncio.FIRST_COMPLETED)
            if reader.done():
                self._closed = True
                if self._refused:
                    await self._close(1000)
            if self._call.status == "ended":
                await self._set_state("ended")
        finally:
            pending = tasks + list(self._announcements) + list(self._stt_tasks) + ([self._preview] if self._preview else [])
            for t in pending:
                t.cancel()
            for r in await asyncio.gather(*pending, return_exceptions=True):
                if isinstance(r, Exception):
                    log.error("call %s: session task failed: %s", self._call.id, type(r).__name__,
                              extra=self._ids)
            if self._call.on_escape == self._on_escape:  # a page that took the call over has its own
                self._call.on_escape = None
            if self._call.on_speech == self._on_agent_speech:
                self._call.on_speech = None
            if not self._refused:  # a refused page was never the call's phone: its end must not start the away timer
                self._call.phone_attached(False)
            # no turn and many short runs, or a low level, point at speech the detection never took for a turn
            log.info("call %s: speech detection made %d turns and passed over %d runs shorter than %d ms (longest %d ms); "
                     "loudest input %d%%", self._call.id, self._turns, self._detector.short_runs, self._s.min_speech_ms,
                     self._detector.longest_short_ms, self._loudest * 100 // 32768, extra=self._ids)
            log.info("call %s: phone session over (socket closed: %s)", self._call.id, self._closed, extra=self._ids)

    async def _pause_loop(self) -> None:
        """The agent was stopped or came back: show it, unless the user is speaking or the agent is."""
        known = self._call.pause_state
        while self._call.status != "ended":
            known = await self._call.wait_pause_state_change(known)
            if self._call.status == "active":
                await self._show(self._rest_state())

    async def _ping_loop(self) -> None:
        while True:
            await asyncio.sleep(PING_EVERY_S)
            await self._send({"type": "ping"})

    # --- sending -------------------------------------------------------------

    async def _send(self, m: "dict | bytes") -> None:
        """Send to the phone; a failed send means the socket is gone, so nothing more is sent."""
        if self._closed:
            return
        try:
            await (self._phone.send_bytes(m) if isinstance(m, bytes) else self._phone.send_json(m))
        except Exception:  # noqa: BLE001 - any failure means the socket is gone
            self._closed = True

    async def _close(self, code: int) -> None:
        """Close the socket; a failure means it is already gone."""
        self._closed = True
        with contextlib.suppress(Exception):  # the socket may already be gone
            await self._phone.close(code)

    async def _set_state(self, state: str | None) -> None:
        if state is None or state == self._state:
            return
        self._state = state
        m = {"type": "state", "state": state}
        if state == "ended":
            m["reason"] = self._call.ended_reason
        await self._send(m)

    async def _show(self, state: str) -> None:
        """Listening-side states; while the agent speaks (the microphone stays open), `agent_speaking` stays on screen."""
        if self._play is None:
            await self._set_state(state)

    def _rest_state(self) -> str:
        if self._transcribing:
            return "transcribing"
        if self._turn_open:
            return "hearing"
        if self._call.awaiting_words:
            return "agent_stopped_awaiting"
        if self._call.resumed:
            return "agent_working"
        return "agent_paused" if self._call.paused else "listening"

    # --- from the phone ------------------------------------------------------

    async def _read_loop(self) -> None:
        while True:
            msg = await self._receive()
            if msg is None:
                return
            if isinstance(msg, bytes):
                verdict = self._budget.audio(len(msg))
                if verdict == "close":
                    return await self._over_budget("audio")
                if verdict == "pass":
                    await self._on_frame(msg)
            elif isinstance(msg, str):
                if self._budget.text(len(msg.encode("utf-8", "replace"))) == "close":
                    return await self._over_budget("text")
                await self._on_control(msg)
            if self._refused:
                return

    async def _over_budget(self, kind: str) -> None:
        log.warning("call %s: closing the socket, %s over budget", self._call.id, kind, extra=self._ids)
        await self._close(CLOSE_POLICY)

    async def _receive(self) -> "bytes | str | None":
        """The next message; None when the socket closed, or when an active call's phone fell silent."""
        if self._call.status != "active":
            return await self._phone.receive()  # ringing: the page sends no audio before the answer
        try:
            return await asyncio.wait_for(self._phone.receive(), self._s.phone_silence_s)
        except asyncio.TimeoutError:
            log.info("call %s: nothing from the phone for %.1f s, treating it as gone", self._call.id,
                     self._s.phone_silence_s, extra=self._ids)
            return None

    async def _on_control(self, text: str) -> None:
        if len(text) > MAX_CONTROL_CHARS:
            return
        try:
            m = json.loads(text)
        except (ValueError, RecursionError):
            return
        if not isinstance(m, dict):
            return
        kind, call = m.get("type"), self._call
        if kind == "answer" and call.status == "ringing":
            if not self._on_answer():
                self._refused = True
                await self._send({"type": "error", "code": "already_answered"})
                return
            call.answer()
            await self._set_state("listening")
        elif kind == "decline":
            call.decline()
        elif kind == "voice":
            if self._known_voice(m.get("id")):
                call.set_voice(m["id"])
            else:
                await self._send({"type": "notice", "code": "unknown_voice"})
        elif kind == "speech":
            await self._on_speech(m.get("setting"), m.get("value"))
        elif kind == "preview":
            await self._on_preview(m.get("id"))
        elif kind == "hangup":
            call.end("user_left")
        elif kind == "talk" and isinstance(m.get("down"), bool):
            await self._on_talk(m["down"])
        elif kind == "mute" and isinstance(m.get("on"), bool):
            await self._on_mute(m["on"])
        elif kind == "interrupt":
            self._interrupt()
        elif kind in ("give", "move_ticket"):
            self._on_request(kind)

    async def _on_speech(self, setting, value) -> None:
        call = self._call
        if not call.set_speech(setting, value):
            await self._send({"type": "notice", "code": "unknown_setting"})
            return
        if setting == "pace":
            self._detector.set_end_silence(call.speech.end_silence_ms(self._s.end_silence_ms))
        log.info("call %s: speech %s=%s", call.id, setting, value, extra=self._ids)

    def _on_agent_speech(self, setting: str, value: str) -> None:
        """The agent changed a choice: the detector follows a pace at once, and the page is told."""
        if setting == "pace":
            self._detector.set_end_silence(self._call.speech.end_silence_ms(self._s.end_silence_ms))
        log.info("call %s: speech %s=%s (agent)", self._call.id, setting, value, extra=self._ids)
        t = asyncio.get_running_loop().create_task(self._send({"type": "speech", "setting": setting, "value": value}))
        self._announcements.add(t)
        t.add_done_callback(self._announcements.discard)

    def _known_voice(self, voice) -> bool:
        return isinstance(voice, str) and voice in self._voices

    async def _on_preview(self, voice) -> None:
        if not self._known_voice(voice):
            await self._send({"type": "notice", "code": "unknown_voice"})
            return
        now = self._clock()
        while self._preview_times and self._preview_times[0] <= now - PREVIEW_WINDOW_S:
            self._preview_times.popleft()
        busy = (self._play is not None or self._say_active or (self._preview is not None and not self._preview.done())
                or len(self._preview_times) >= PREVIEWS_PER_MINUTE)
        if busy:
            await self._send({"type": "notice", "code": "preview_busy"})
            return
        self._preview_times.append(now)
        self._preview = asyncio.create_task(self._play_preview(voice))

    async def _play_preview(self, voice: str) -> None:
        """Speak the fixed sample. It touches neither the say queue nor the transcript, so the agent never sees it."""
        self._first_audio_at, self._play_end, self._sentence_ends = None, 0.0, []
        try:
            await self._stream_text(PREVIEW_TEXT[voice_language(voice) or "en"], lambda: voice)
        except TtsFailed:
            log.warning("call %s: voice preview failed", self._call.id, extra=self._ids)
            await self._send({"type": "notice", "code": "tts_failed"})
            return
        await self._send({"type": "audio_end", "preview": True})
        # Hold the task until the phone has played it: "one at a time" and the flush on an agent say cover playback.
        await asyncio.sleep(max(0.0, self._play_end - self._clock()))

    async def _stop_preview(self) -> None:
        """An agent say starts: the preview gives way and the phone drops what it has queued."""
        task, self._preview = self._preview, None
        if task is None or task.done():
            return
        await self._settle(task)
        self._spoken.cut(self._clock())
        self._played.cut(self._clock())
        await self._send({"type": "flush"})

    async def _on_frame(self, frame: bytes) -> None:
        if len(frame) != FRAME_BYTES or self._muted or self._call.status != "active":
            return
        self._loudest = max(self._loudest, max(abs(v) for v in memoryview(frame).cast("h")))
        turn = self._detector.feed(frame, self._vad.prob(frame))
        for ms, loud, trace in self._detector.take_passed_over():
            if ms >= SHORT_RUN_LOG_MS:  # a word cut short looks like this; a click is shorter
                over = self._play is not None or self._clock() < self._play_end + self._s.echo_guard_ms / 1000
                # the probabilities, a frame each, show whether a lower minimum or a bridged dip would have heard it
                log.info("call %s: speech of %d ms passed over, shorter than %d ms; level %.1f%%%s; probabilities %s",
                         self._call.id, ms, self._s.min_speech_ms, loud, ", while the agent spoke" if over else "",
                         " ".join(f"{p:.2f}" for p in trace), extra=self._ids)
        if turn is not None:
            self._turns += 1
            self._turn_open = False
            self._start_transcription(turn)
        elif not self._turn_open and self._detector.speaking_ms > 0:
            self._turn_open = True
            self._turn_started_at = self._clock() - self._detector.speaking_ms / 1000
            await self._show("hearing")

    async def _on_talk(self, down: bool) -> None:
        if self._call.status != "active" or self._muted:
            return
        turn = self._detector.talk(down)
        self._turn_open = down
        if down:
            self._turn_started_at = self._clock()
        if turn is not None:
            self._start_transcription(turn, talked=True)
        else:
            if not down:
                self._turn_started_at = None
            await self._show("hearing" if down else self._rest_state())

    async def _on_mute(self, on: bool) -> None:
        self._muted = on
        if on and self._turn_open:
            self._drop_turn()
            await self._show(self._rest_state())

    def _drop_turn(self) -> None:
        self._detector.reset()
        self._turn_open = False
        self._turn_started_at = None

    def _interrupt(self) -> None:
        if self._play is not None:
            self._play.cancel()

    def _on_escape(self) -> None:
        """Escape stopped the agent: cut what it is saying, then speak the cue unless the user is already talking."""
        playing = self._play is not None or self._clock() < self._play_end + self._s.echo_guard_ms / 1000
        self._interrupt()
        # agent audio still sounding: a turn open now may be its echo, so the cue is spoken regardless
        if playing or not (self._turn_open or self._transcribing):
            self._call.queue_cue()

    # --- listening -----------------------------------------------------------

    def _start_transcription(self, turn: Turn, talked: bool = False) -> None:
        ended_at = self._clock() - turn.endpoint_ms / 1000  # the trailing silence is not the user speaking
        started_at, self._turn_started_at = self._turn_started_at, None
        if started_at is None:  # the turn closed on the frame that opened it
            started_at = ended_at - turn.duration_ms / 1000
        if self._transcribing >= MAX_PENDING_TURNS:
            log.warning("call %s: %d ms turn dropped, speech-to-text is behind", self._call.id, turn.duration_ms,
                        extra=self._ids)
            return
        self._transcribing += 1
        # scored now: the played audio is kept for a limited time, and transcription may take a while
        sound = self._sound_of(turn, ended_at)
        task = asyncio.create_task(self._transcribe(turn, started_at, ended_at, talked, sound))
        self._stt_tasks.add(task)
        task.add_done_callback(self._stt_tasks.discard)

    async def _transcribe(self, turn: Turn, started_at: float, ended_at: float, talked: bool,
                          sound: tuple[bool, str]) -> None:
        counted = True
        try:
            await self._show("transcribing")
            async with self._stt_lock:
                t = await self._recognise(turn)
                self._transcribing -= 1
                counted = False
                await self._deliver(turn, t, started_at, ended_at, talked, sound)
        finally:
            if counted:
                self._transcribing -= 1

    async def _recognise(self, turn: Turn) -> "Transcript | None":
        try:
            return await self._stt.transcribe(turn.audio, self._call.languages, self._s.glossary,
                                             self._call.speech.beam())
        except Exception as e:  # noqa: BLE001 - HttpStt raises SttFailed for every failure
            log.warning("call %s: stt failed (%s) on %d ms of audio", self._call.id, type(e).__name__,
                        turn.duration_ms, extra=self._ids)
            return None

    def _sound_of(self, turn: Turn, ended_at: float) -> tuple[bool, str]:
        """(is the agent's voice in the turn, the numbers for the log): how much the turn sounds like what the agent
        was playing, and how loud it was. The turn's audio ends its tail after the last speech."""
        end = ended_at + min(self._s.tail_ms, turn.endpoint_ms) / 1000
        start = end - turn.duration_ms / 1000
        mic = pcm(turn.audio)
        score, peak, delay = self._likeness(mic, self._played.around(start, end))
        level = float((mic * mic).mean()) ** 0.5 * 100 if len(mic) else 0.0
        return agent_in(score, peak), f"likeness {score:.2f}, peak {peak:.1f}, delay {delay} ms, level {level:.1f}%"

    async def _deliver(self, turn: Turn, t: "Transcript | None", started_at: float, ended_at: float,
                       talked: bool, sound_of_turn: tuple[bool, str]) -> None:
        text = t.text.strip() if t is not None else ""
        if not text:
            await self._show(self._rest_state())
            await self._send({"type": "notice", "code": "stt_failed" if t is None else "not_understood"})
            return
        if self._call.status != "active":
            return
        # hold-to-talk is a deliberate signal: never dropped as echo, never marked as over the agent's speech
        playing, around = ("", "") if talked else self._spoken.match(started_at, ended_at, self._s.echo_guard_ms / 1000)
        # an echo has the agent's voice in it. Without it the turn is the user's, even when every word is one the
        # agent was saying: "yes" to "yes or no?" is an answer
        agent_in_it, sound = sound_of_turn if playing else (False, "")
        if agent_in_it and is_echo(text, playing, around):
            heard, said = words(text), set(words(around))  # counts only: they show a short answer lost to the rule
            log.info("call %s: echo dropped, %d ms, %d words of which %d the agent was saying; %s", self._call.id,
                     turn.duration_ms, len(heard), sum(w in said for w in heard), sound, extra=self._ids)
            await self._show(self._rest_state())
            return
        u = self._call.heard(text, t.language, turn.duration_ms, t.stt_ms, turn.endpoint_ms,
                             over_speech=bool(playing))
        log.info("call %s: utterance %d: %d ms, stt %d ms, endpoint %d ms, level %.1f%%", self._call.id, u.seq,
                 turn.duration_ms, t.stt_ms, turn.endpoint_ms, level(turn.audio), extra=self._ids)
        if playing:
            log.info("call %s: utterance %d was over the agent's voice; %s", self._call.id, u.seq, sound,
                     extra=self._ids)
        await self._send({"type": "transcript", "who": "you", "text": text, "seq": u.seq})
        c = self._call
        await self._show(self._rest_state() if c.paused or c.awaiting_words or c.resumed else "agent_working")

    # --- speaking ------------------------------------------------------------

    async def _speak_loop(self) -> None:
        while True:
            item = await self._call.next_say()
            if item is None:
                return
            try:
                await self._speak(item)
            finally:  # a farewell cut short (socket gone, session replaced) still ends the call
                if item.final is not None:
                    self._call.end(item.final)

    async def _speak(self, item: SayItem) -> None:
        # Held to the end: a preview accepted while the say settles would reset the timing its result is read from.
        self._say_active = True
        try:
            await self._speak_say(item)
        finally:
            self._say_active = False

    async def _speak_say(self, item: SayItem) -> None:
        await self._stop_preview()
        taken_at = self._clock()
        self._first_audio_at, self._play_end, self._sentence_ends = None, 0.0, []
        self._played_out = False
        play = self._play = asyncio.create_task(self._play_say(item.text, item.language))
        try:
            await asyncio.wait({play, item.done}, return_when=asyncio.FIRST_COMPLETED)
            self._play = None
            await self._settle(play)
            if not item.done.done():  # else the call ended while speaking: end() has resolved the say
                await self._finish(item, play, taken_at)
        finally:
            self._play = None
            self._resolve(item, self._result("interrupted", taken_at))  # left early (cancelled, failed send)
            await self._settle(play)

    async def _finish(self, item: SayItem, play: asyncio.Task, taken_at: float) -> None:
        interrupted = play.cancelled()
        error = None if interrupted else play.exception()
        failed = isinstance(error, TtsFailed)  # the call stays up; the agent hears "error" and the page a notice
        result = self._result("interrupted" if interrupted else "error" if failed else "spoken", taken_at)
        if interrupted:
            self._spoken.cut(self._clock())  # the phone drops its queued audio: what had not played is no echo
            self._played.cut(self._clock())
            await self._send({"type": "flush"})
        await self._set_state(self._rest_state())
        log.info("call %s: say of %d chars %s, first audio %s ms", self._call.id, len(item.text),
                 "failed" if error and not failed else result.status, result.first_audio_ms, extra=self._ids)
        if failed:
            await self._send({"type": "notice", "code": "tts_failed"})
            self._resolve(item, result)
        elif error is not None:
            if not item.done.done():
                item.done.set_exception(error)
                item.done.exception()  # mark it read: a say(wait=False) has nobody awaiting it
        else:
            self._resolve(item, result)

    async def _play_say(self, text: str, language: str) -> None:
        await self._send({"type": "transcript", "who": "agent", "text": text})
        await self._set_state("agent_speaking")
        await self._stream_text(text, lambda: self._call.voice_for(language), remember=True)
        await self._send({"type": "audio_end"})  # the last frame is sent; the page may finish its queue
        await asyncio.sleep(max(0.0, self._play_end - self._clock()))  # let the phone play it out
        self._played_out = True

    async def _stream_text(self, text: str, voice: Callable[[], str], remember: bool = False) -> None:
        """The voice and the speed are read before each sentence: a change from the page applies from the next one."""
        for sentence in split_sentences(text):
            await self._stream_sentence(sentence, voice(), self._call.speech.speed_factor())
            if remember:
                self._sentence_ends.append((self._play_end, sentence))

    async def _stream_sentence(self, sentence: str, voice: str, speed: float) -> None:
        before = self._play_end
        start = max(before, self._clock())
        buf = bytearray()
        try:
            async with aclosing(self._tts.stream(sentence, voice, speed)) as chunks:
                async for chunk in chunks:
                    buf += chunk
                    while len(buf) >= AUDIO_FRAME_MAX:
                        await self._send_audio(bytes(buf[:AUDIO_FRAME_MAX]))
                        del buf[:AUDIO_FRAME_MAX]
            if buf:
                await self._send_audio(bytes(buf))
        finally:  # a sentence cut or failed mid-way still sounded as far as it was sent
            if self._play_end != before:
                self._spoken.add(start, self._play_end, sentence, self._clock())

    async def _send_audio(self, frame: bytes) -> None:
        now = self._clock()
        if self._first_audio_at is None:
            self._first_audio_at = now
        self._played.add(max(self._play_end, now), frame, now)
        self._play_end = max(self._play_end, now) + len(frame) / AUDIO_BYTES_PER_S
        await self._send(frame)

    def _result(self, status: str, taken_at: float) -> SayResult:
        now = self._clock()
        # a timer may wake a little early: once the playing time has been waited out, every sentence was heard
        spoken = " ".join(s for end, s in self._sentence_ends if self._played_out or end <= now)
        first = None if self._first_audio_at is None else int((self._first_audio_at - taken_at) * 1000)
        return SayResult(status, spoken, first)

    @staticmethod
    def _resolve(item: SayItem, result: SayResult) -> None:
        if not item.done.done():
            item.done.set_result(result)

    @staticmethod
    async def _settle(task: asyncio.Task) -> None:
        """Stop the play task and wait for it; its exception is read here so none goes unretrieved."""
        if not task.done():
            task.cancel()
            await asyncio.wait({task})
        if not task.cancelled():
            task.exception()
