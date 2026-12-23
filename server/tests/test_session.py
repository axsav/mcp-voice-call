import asyncio
import json
import logging
import time
import types

import pytest
from fakes import SILENCE, SPEECH, FakeStt, FakeTts, FakeVad
from mvc_server.budgets import SocketBudget
from mvc_server.call import Call
from mvc_server.config import Settings
from mvc_server.languages import ESCAPE_CUE, PREVIEW_TEXT, QUIET_FAREWELL
from mvc_server.session import PhoneSession


class Clock:
    def __init__(self): self.t = 0.0
    def __call__(self): return self.t

class FakePhone:
    def __init__(self): self.inbox, self.sent, self.closed = asyncio.Queue(), [], None
    async def receive(self): return await self.inbox.get()
    async def send_bytes(self, b): self.sent.append(b)
    async def send_json(self, m): self.sent.append(m)
    async def close(self, code): self.closed = code
    def push(self, *items):
        for i in items: self.inbox.put_nowait(json.dumps(i) if isinstance(i, dict) else i)
    def of(self, kind): return [m for m in self.sent if isinstance(m, dict) and m["type"] == kind]
    def states(self): return [m["state"] for m in self.of("state")]

async def until(pred, timeout=2.0):
    end = asyncio.get_running_loop().time() + timeout
    while not pred():
        assert asyncio.get_running_loop().time() < end, "timed out"
        await asyncio.sleep(0.005)

async def talk(rig, speech, silence):
    """Frames at the phone's pace: the session clock is real, so timing against the agent's speech needs it."""
    for f in [SPEECH] * speech + [SILENCE] * silence:
        rig.phone.push(f)
        await asyncio.sleep(0.02)

VOICES = frozenset({"af_heart", "bm_george", "if_sara"})

def build(phone=None, settings=None, answer_ok=True, pace=None):
    clock = Clock()
    settings = settings or Settings()
    call = Call("c1", caller="box · test", reason=None, languages=("en",), ring_timeout_s=120, quiet_timeout_s=120,
                settings=settings, clock=clock)
    if pace: call.set_speech("pace", pace)                      # chosen before this session is built
    phone, stt, tts = phone or FakePhone(), FakeStt(), FakeTts()
    # what the turn sounds like against the agent's audio: (likeness, peak, delay). The agent's voice is in it, as
    # on a device whose echo leaks; a test sets rig.sound.value for a turn without it
    sound = types.SimpleNamespace(value=(0.6, 9.0, 230))
    session = PhoneSession(call, phone, vad=FakeVad(), stt=stt, tts=tts, settings=settings, voices=VOICES,
                           budget=SocketBudget(time.monotonic), on_answer=lambda: answer_ok,
                           likeness=lambda mic, played: sound.value)
    return types.SimpleNamespace(call=call, phone=phone, stt=stt, tts=tts, clock=clock, sound=sound,
                                 task=asyncio.create_task(session.run()))

@pytest.fixture
async def rig():
    r = build()
    r.phone.push({"type": "answer"})
    await until(lambda: r.call.status == "active")
    yield r
    r.phone.inbox.put_nowait(None)
    await r.task


async def test_answer_makes_the_call_active(rig):
    assert "listening" in rig.phone.states()

async def test_decline_ends_the_call():
    r = build(); r.phone.push({"type": "decline"})
    await until(lambda: r.call.status == "ended")
    assert r.call.ended_reason == "declined"
    await r.task

async def test_speech_is_transcribed_and_delivered(rig):
    rig.phone.push(*[SPEECH] * 30, *[SILENCE] * 45)
    r = await rig.call.listen(after=0, wait_s=2)
    u = r.items[0]
    assert (u.seq, u.text, u.language, u.stt_ms, u.endpoint_ms) == (1, "hello", "en", 210, 900)
    assert rig.phone.of("transcript") == [{"type": "transcript", "who": "you", "text": "hello", "seq": 1}]
    s = rig.phone.states()
    assert s.index("hearing") < s.index("transcribing") < s.index("agent_working")

async def test_a_page_that_joins_while_the_agent_is_stopped_shows_agent_paused():
    r = build(); r.call.answer(); r.call.pause()       # before the session's first await
    await until(lambda: r.phone.states()[:1] == ["agent_paused"])
    r.phone.inbox.put_nowait(None)
    await r.task

async def test_a_stopped_agent_shows_agent_paused_until_it_asks_again(rig):
    rig.call.pause()
    await until(lambda: rig.phone.states()[-1:] == ["agent_paused"])
    await rig.call.listen(after=0, wait_s=0)
    await until(lambda: rig.phone.states()[-1:] == ["listening"])

async def test_hearing_wins_over_agent_paused_and_the_pause_returns_after_it(rig):
    rig.call.pause()
    await until(lambda: rig.phone.states()[-1:] == ["agent_paused"])
    rig.phone.push(*[SPEECH] * 30, *[SILENCE] * 45)
    await until(lambda: "agent_paused" == rig.phone.states()[-1] and "transcribing" in rig.phone.states())
    s = rig.phone.states()
    assert s.index("hearing") < s.index("transcribing") < len(s) - 1 and "agent_working" not in s

async def test_escape_cuts_the_agents_speech_and_speaks_the_cue(rig):
    rig.tts.delay = 0.05
    say = asyncio.create_task(rig.call.say("One. Two. Three. Four. Five. Six."))
    await until(lambda: "agent_speaking" in rig.phone.states())
    rig.call.escape()
    assert (await say).status == "interrupted"
    await until(lambda: {"type": "transcript", "who": "agent", "text": ESCAPE_CUE["en"]} in rig.phone.sent)
    assert len(rig.phone.of("flush")) == 1
    await until(lambda: rig.phone.states()[-1:] == ["agent_stopped_awaiting"])

async def test_escape_while_the_user_speaks_skips_the_cue(rig):
    rig.phone.push(*[SPEECH] * 15)
    await until(lambda: rig.phone.states()[-1:] == ["hearing"])
    rig.call.escape()
    await asyncio.sleep(0.1)
    assert rig.tts.asked == [] and rig.phone.of("transcript") == []

async def test_after_the_wake_the_page_shows_agent_working(rig):
    rig.call.escape()
    await until(lambda: rig.phone.of("audio_end"))             # the cue has been spoken
    await until(lambda: rig.phone.states()[-1:] == ["agent_stopped_awaiting"])
    rig.phone.push(*[SPEECH] * 30, *[SILENCE] * 45)
    await until(lambda: rig.phone.of("transcript")[-1:] and rig.phone.of("transcript")[-1]["who"] == "you")
    assert (await rig.call.wait_wake(2)).status == "wake"
    await until(lambda: rig.phone.states()[-1:] == ["agent_working"])

async def test_typed_shows_agent_working(rig):
    rig.call.escape()
    await until(lambda: rig.phone.states()[-1:] == ["agent_stopped_awaiting"])
    rig.call.typed()
    await until(lambda: rig.phone.states()[-1:] == ["agent_working"])

async def test_a_page_that_joins_while_awaiting_words_shows_it():
    r = build(); r.call.answer(); r.call.escape()              # before the session's first await
    await until(lambda: r.phone.states()[:1] == ["agent_stopped_awaiting"])
    r.phone.inbox.put_nowait(None)
    await r.task

async def test_without_on_escape_a_pause_still_shows_agent_paused(rig):
    rig.call.pause()
    await until(lambda: rig.phone.states()[-1:] == ["agent_paused"])

async def test_a_say_after_the_pause_is_spoken_and_ends_on_listening(rig):
    rig.call.pause()
    await until(lambda: rig.phone.states()[-1:] == ["agent_paused"])
    await rig.call.say("One.")
    assert rig.phone.states()[-2:] == ["agent_speaking", "listening"]

async def test_say_is_spoken_sentence_by_sentence(rig):
    r = await rig.call.say("One. Two.")
    assert (r.status, r.spoken_text) == ("spoken", "One. Two.") and r.first_audio_ms >= 0
    assert sum(isinstance(m, bytes) for m in rig.phone.sent) == 4            # 2 sentences x 2 chunks
    assert rig.phone.of("transcript")[-1] == {"type": "transcript", "who": "agent", "text": "One. Two."}
    assert rig.phone.states()[-2:] == ["agent_speaking", "listening"]

async def test_a_piece_with_no_letter_or_digit_is_not_sent_to_the_speaking_server(rig):
    r = await rig.call.say("Okay. ... Next.")
    assert rig.tts.asked == ["Okay.", "Next."]                 # never the lone "..."
    assert (r.status, r.spoken_text) == ("spoken", "Okay. Next.")

async def test_speech_over_the_agent_never_interrupts_it(rig):
    rig.tts.delay = 0.05
    say = asyncio.create_task(rig.call.say("One. Two. Three. Four."))
    await until(lambda: "agent_speaking" in rig.phone.states())
    rig.phone.push(*[SPEECH] * 40)
    assert (await say).status == "spoken" and rig.phone.of("flush") == []

async def test_the_users_words_over_speech_are_kept_and_marked(rig):
    rig.stt.text = "wait not that one"
    rig.tts.delay = 0.05
    say = asyncio.create_task(rig.call.say("One. Two. Three. Four."))
    await until(lambda: "agent_speaking" in rig.phone.states())
    await talk(rig, 20, 45)
    await say
    item = (await rig.call.listen(0, 2)).items[0]
    assert item.over_speech is True
    assert [m for m in rig.phone.of("transcript") if m["who"] == "you"]

async def test_echo_over_speech_is_dropped(rig, caplog):
    caplog.set_level("INFO")
    rig.stt.text = "two three four"
    rig.tts.delay = 0.05
    say = asyncio.create_task(rig.call.say("One. Two. Three. Four."))
    await until(lambda: "agent_speaking" in rig.phone.states())
    await talk(rig, 20, 45)
    await say
    assert (await rig.call.listen(0, 0.5)).status == "silence"
    assert not [m for m in rig.phone.of("transcript") if m["who"] == "you"]
    lines = [r.getMessage() for r in caplog.records if "echo dropped" in r.getMessage()]
    assert lines and not any("two" in l.lower() for l in lines)

async def test_the_agents_own_words_without_its_voice_in_the_turn_are_the_users(rig, caplog):
    # "yes" to "yes or no?": every word is one the agent was saying, but the sound has no agent voice in it
    caplog.set_level("INFO")
    rig.sound.value = (0.29, 2.5, -190)
    rig.stt.text = "two three four"
    rig.tts.delay = 0.05
    say = asyncio.create_task(rig.call.say("One. Two. Three. Four."))
    await until(lambda: "agent_speaking" in rig.phone.states())
    await talk(rig, 20, 45)
    await say
    item = (await rig.call.listen(0, 2)).items[0]
    assert item.text == "two three four" and item.over_speech is True
    assert [m["text"] for m in rig.phone.of("transcript") if m["who"] == "you"] == ["two three four"]
    lines = [r.getMessage() for r in caplog.records]
    assert not any("echo dropped" in line for line in lines)
    assert any("was over the agent's voice; likeness 0.29, peak 2.5, delay -190 ms" in line for line in lines)


async def test_a_sharp_peak_with_a_low_likeness_is_still_the_user(rig, caplog):
    # measured: the user's "yes" on speakers once peaked at 5.3 with a likeness of 0.31
    caplog.set_level("INFO")
    rig.sound.value = (0.31, 5.3, 590)
    rig.stt.text = "two three four"
    rig.tts.delay = 0.05
    say = asyncio.create_task(rig.call.say("One. Two. Three. Four."))
    await until(lambda: "agent_speaking" in rig.phone.states())
    await talk(rig, 20, 45)
    await say
    assert (await rig.call.listen(0, 2)).items[0].text == "two three four"
    assert not any("echo dropped" in r.getMessage() for r in caplog.records)


async def test_both_numbers_at_their_thresholds_count_as_the_agents_voice(rig, caplog):
    caplog.set_level("INFO")
    rig.sound.value = (0.38, 6.0, 230)
    rig.stt.text = "two three four"
    rig.tts.delay = 0.05
    say = asyncio.create_task(rig.call.say("One. Two. Three. Four."))
    await until(lambda: "agent_speaking" in rig.phone.states())
    await talk(rig, 20, 45)
    await say
    assert any("echo dropped" in r.getMessage() for r in caplog.records)


async def test_a_run_of_speech_too_short_for_a_turn_is_logged_with_its_length(rig, caplog):
    caplog.set_level("INFO")
    await talk(rig, 9, 10)  # 180 ms: a word cut short
    await talk(rig, 2, 20)  # 40 ms: a click, not worth a line
    lines = [r.getMessage() for r in caplog.records if "passed over" in r.getMessage()]
    assert len(lines) == 1
    assert lines[0].startswith("call c1: speech of 180 ms passed over, shorter than 250 ms; level 0.0%; probabilities ")
    trace = lines[0].split("probabilities ")[1].split()
    assert trace.count("0.90") >= 9 and set(trace) == {"0.00", "0.90"}
    assert (await rig.call.listen(0, 0.2)).status == "silence"


async def test_speech_after_the_guard_is_not_over_speech(rig):
    await rig.call.say("One.")
    await asyncio.sleep(0.5)                                 # past the 300 ms guard, with margin
    await talk(rig, 30, 45)
    item = (await rig.call.listen(0, 2)).items[0]
    assert item.text == "hello" and item.over_speech is False

async def test_a_turn_open_when_the_agent_starts_is_kept_and_marked(rig):
    await talk(rig, 20, 0)
    await until(lambda: "hearing" in rig.phone.states())
    await rig.call.say("One.")
    await talk(rig, 0, 60)
    items = (await rig.call.listen(0, 2)).items
    assert len(items) == 1 and items[0].over_speech is True

async def test_unplayed_sentences_after_an_interrupt_are_not_echo(rig):
    rig.tts.delay = 0                                        # synthesis runs ahead: all six sentences are logged at once
    say = asyncio.create_task(rig.call.say("One. Two. Three. Four. Five. Six."))
    await until(lambda: len(rig.tts.asked) == 6)
    rig.phone.push({"type": "interrupt"})
    assert (await say).status == "interrupted"
    rig.stt.text = "five six five six"                       # queued for playback, never played
    await asyncio.sleep(0.4)                                 # past the guard: only a sentence still logged could match
    await talk(rig, 20, 45)
    item = (await rig.call.listen(0, 2)).items[0]
    assert item.text == "five six five six" and item.over_speech is False

async def test_hearing_speech_during_a_say_keeps_the_page_in_agent_speaking(rig):
    rig.tts.delay = 0.05
    say = asyncio.create_task(rig.call.say("One. Two. Three. Four."))
    await until(lambda: "agent_speaking" in rig.phone.states())
    seen = len(rig.phone.states())
    await talk(rig, 5, 0)
    assert not {"hearing", "transcribing"} & set(rig.phone.states()[seen:])
    await say

async def test_hold_to_talk_over_a_say_is_kept_and_not_marked(rig):
    rig.stt.text = "one"                                    # the playing sentence, word for word
    rig.tts.delay = 0.05
    say = asyncio.create_task(rig.call.say("One. Two. Three. Four."))
    await until(lambda: "agent_speaking" in rig.phone.states())
    rig.phone.push({"type": "talk", "down": True})
    await talk(rig, 10, 0)
    rig.phone.push({"type": "talk", "down": False})
    await say
    item = (await rig.call.listen(0, 2)).items[0]
    assert item.text == "one" and item.over_speech is False

async def test_a_sentence_cut_mid_stream_is_still_echo(rig):
    rig.tts.delay, rig.tts.chunks = 0.1, 10
    rig.stt.text = "one two three"
    say = asyncio.create_task(rig.call.say("One two three four five six."))
    await until(lambda: "agent_speaking" in rig.phone.states())
    talking = asyncio.create_task(talk(rig, 20, 45))
    await asyncio.sleep(0.3)
    rig.phone.push({"type": "interrupt"})
    assert (await say).status == "interrupted"
    await talking
    assert (await rig.call.listen(0, 0.5)).status == "silence"

async def test_a_short_reply_is_kept_when_a_sentence_starts_in_its_endpoint_silence(rig):
    rig.stt.text = "okay"
    rig.tts.delay = 0.01
    await talk(rig, 15, 40)                                  # 800 ms of the 900 ms endpoint silence passed
    say = asyncio.create_task(rig.call.say("Okay then."))
    await talk(rig, 0, 10)
    await say
    item = (await rig.call.listen(0, 2)).items[0]
    assert item.text == "okay" and item.over_speech is False

async def test_escape_while_agent_audio_plays_speaks_the_cue_even_with_a_turn_open(rig):
    rig.tts.delay = 0.05
    say = asyncio.create_task(rig.call.say("One. Two. Three. Four. Five. Six."))
    await until(lambda: "agent_speaking" in rig.phone.states())
    rig.phone.push(*[SPEECH] * 15)
    await until(lambda: "hearing" in rig.phone.states())
    rig.call.escape()
    await say
    await until(lambda: {"type": "transcript", "who": "agent", "text": ESCAPE_CUE["en"]} in rig.phone.sent)
    await talk(rig, 0, 50)                                   # the open turn ends and is not dropped
    assert (await rig.call.wait_wake(2)).status == "wake"

async def test_the_cue_echo_is_dropped(rig, caplog):
    caplog.set_level("INFO")
    rig.stt.text = ESCAPE_CUE["en"]
    rig.call.escape()
    await until(lambda: "agent_speaking" in rig.phone.states())
    await talk(rig, 20, 45)
    await asyncio.sleep(0.1)
    assert (await rig.call.wait_wake(0.5)).status != "wake"
    assert any("echo dropped" in r.getMessage() for r in caplog.records)

async def test_the_interrupt_button_still_cuts_the_agent(rig):
    rig.tts.delay = 0.05
    say = asyncio.create_task(rig.call.say("One. Two. Three. Four."))
    await until(lambda: "agent_speaking" in rig.phone.states())
    rig.phone.push({"type": "interrupt"})
    assert (await say).status == "interrupted" and len(rig.phone.of("flush")) == 1

async def test_an_old_page_mode_message_is_ignored(rig):
    rig.tts.delay = 0.05
    rig.phone.push({"type": "mode", "duplex": "full"})
    say = asyncio.create_task(rig.call.say("One. Two. Three. Four."))
    await until(lambda: "agent_speaking" in rig.phone.states())
    rig.phone.push(*[SPEECH] * 40)
    assert (await say).status == "spoken" and rig.phone.of("flush") == []

async def test_mute_drops_microphone_audio(rig):
    rig.phone.push({"type": "mute", "on": True}, *[SPEECH] * 30, *[SILENCE] * 45)
    assert (await rig.call.listen(0, 0.3)).status == "silence"

async def test_tap_to_talk_ends_the_turn_on_release(rig):
    rig.phone.push({"type": "talk", "down": True}, *[SPEECH] * 10, {"type": "talk", "down": False})
    r = await rig.call.listen(0, 2)
    assert r.items[0].endpoint_ms == 0

async def test_an_empty_transcript_is_a_notice_not_an_utterance(rig):
    rig.stt.text = ""
    rig.phone.push(*[SPEECH] * 30, *[SILENCE] * 45)
    await until(lambda: rig.phone.of("notice"))
    assert rig.phone.of("notice") == [{"type": "notice", "code": "not_understood"}]
    assert (await rig.call.listen(0, 0)).status == "silence" and rig.phone.states()[-1] == "listening"

async def test_stt_failure_is_a_notice_and_the_call_goes_on(rig):
    rig.stt.fail = True
    rig.phone.push(*[SPEECH] * 30, *[SILENCE] * 45)
    await until(lambda: rig.phone.of("notice"))
    assert rig.phone.of("notice")[0]["code"] == "stt_failed" and rig.call.status == "active"

async def test_tts_failure_reports_error_keeps_call(rig):
    rig.tts.fail = True
    r = await rig.call.say("Hi.")
    assert (r.status, r.spoken_text) == ("error", "")
    assert rig.phone.of("notice") == [{"type": "notice", "code": "tts_failed"}]
    assert rig.call.status == "active" and rig.phone.states()[-1] == "listening"
    rig.tts.fail = False
    assert (await rig.call.say("Again.")).status == "spoken"

async def test_say_in_flight_resolves_when_the_phone_drops():
    r = build(); r.phone.push({"type": "answer"}); await until(lambda: r.call.status == "active")
    r.tts.delay = 0.05
    say = asyncio.create_task(r.call.say("One. Two. Three. Four."))
    await until(lambda: "agent_speaking" in r.phone.states())
    r.phone.inbox.put_nowait(None)
    assert (await say).status == "interrupted" and r.call.status == "active"
    await r.task

async def test_bad_input_from_the_phone_is_ignored(rig):
    rig.phone.push(b"\x00" * 100, "not json", {"type": "nope"}, {"no_type": 1}, *[SPEECH] * 30, *[SILENCE] * 45)
    assert (await rig.call.listen(0, 2)).items[0].text == "hello" and not rig.task.done()

async def test_hangup_ends_the_call():
    r = build(); r.phone.push({"type": "answer"}, {"type": "hangup"})
    await r.task
    assert r.call.ended_reason == "user_left" and r.phone.states()[-1] == "ended"

async def test_the_quiet_farewell_is_spoken_then_the_call_ends():
    r = build(); r.phone.push({"type": "answer"}); await until(lambda: r.call.status == "active")
    r.clock.t = 120; r.call.heartbeat(); r.call.tick()
    await r.task
    assert r.call.ended_reason == "agent_quiet"
    assert {"type": "transcript", "who": "agent", "text": QUIET_FAREWELL["en"]} in r.phone.of("transcript")


class StallingPhone(FakePhone):
    """Blocks forever when asked to send `flush`: a socket that died at that moment."""
    async def send_json(self, m):
        if m.get("type") == "flush":
            await asyncio.Event().wait()
        await super().send_json(m)

async def test_a_say_is_resolved_when_the_socket_dies_after_playback_stopped():
    r = build(phone=StallingPhone())
    r.phone.push({"type": "answer"}); await until(lambda: r.call.status == "active")
    r.tts.delay = 0.05
    say = asyncio.create_task(r.call.say("One. Two. Three. Four."))
    await until(lambda: "agent_speaking" in r.phone.states())
    r.phone.push({"type": "interrupt"})
    await asyncio.sleep(0.05)                      # the session is now stuck sending flush
    r.phone.inbox.put_nowait(None)                 # the socket closes
    assert (await asyncio.wait_for(say, 1)).status == "interrupted"
    await asyncio.wait_for(r.task, 1)
    assert r.call.status == "active"

async def test_a_silent_phone_is_treated_as_gone_once_the_call_is_active():
    r = build(settings=Settings(phone_silence_s=0.2))
    r.phone.push({"type": "answer"}); await until(lambda: r.call.status == "active")
    await asyncio.wait_for(r.task, 2)                        # no frame arrives: run() returns by itself
    assert r.call.status == "active"

async def test_a_ringing_call_waits_without_a_silence_timeout():
    r = build(settings=Settings(phone_silence_s=0.2))
    await asyncio.sleep(0.5)
    assert not r.task.done() and r.call.status == "ringing"
    r.phone.inbox.put_nowait(None); await r.task

async def test_log_lines_about_the_call_carry_its_id(caplog):
    caplog.set_level("DEBUG")
    r = build(settings=Settings(phone_silence_s=0.5))
    r.phone.push({"type": "answer"}); await until(lambda: r.call.status == "active")
    r.stt.fail = True
    r.phone.push(*[SPEECH] * 30, *[SILENCE] * 45)
    await until(lambda: r.phone.of("notice"))
    await asyncio.wait_for(r.task, 2)                        # then nothing more: the phone is treated as gone
    about = [x for x in caplog.records if "call c1" in x.getMessage()]
    assert len(about) >= 3 and all(getattr(x, "call_id", None) == "c1" for x in about)

@pytest.mark.parametrize("cut", ["socket_drop", "replaced"])
async def test_a_farewell_cut_short_still_ends_the_call(cut):
    r = build(); r.phone.push({"type": "answer"}); await until(lambda: r.call.status == "active")
    r.tts.delay = 0.05
    r.clock.t = 120; r.call.heartbeat(); r.call.tick()                           # the quiet-agent farewell is queued
    await until(lambda: "agent_speaking" in r.phone.states())
    if cut == "socket_drop":
        r.phone.inbox.put_nowait(None)
        await asyncio.wait_for(r.task, 2)
    else:                                                    # a new phone connection cancels this session
        r.task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await r.task
    assert (r.call.status, r.call.ended_reason) == ("ended", "agent_quiet")

async def test_run_can_be_cancelled_while_speaking():
    r = build(); r.phone.push({"type": "answer"}); await until(lambda: r.call.status == "active")
    r.tts.delay = 0.05
    say = asyncio.create_task(r.call.say("One. Two. Three. Four."))
    await until(lambda: "agent_speaking" in r.phone.states())
    r.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await r.task
    assert (await asyncio.wait_for(say, 1)).status == "interrupted" and r.call.status == "active"


# --- voice choice, previews, audio_end, budgets, answer callback -----------------------------------------------------

async def test_voice_message_changes_next_say(rig):
    await rig.call.say("One.")
    rig.phone.push({"type": "voice", "id": "bm_george"})
    await until(lambda: rig.call.voice_for("en") == "bm_george")
    await rig.call.say("Two.")
    assert rig.tts.spoken_in == ["af_heart", "bm_george"]

async def test_each_say_is_spoken_in_its_languages_voice(rig):
    rig.call.speakable = ("en", "it"); rig.call.voices["it"] = "if_sara"
    await rig.call.say("Hi.", language="en")
    await rig.call.say("Ciao.", language="it")
    assert rig.tts.spoken_in == ["af_heart", "if_sara"]

async def test_voice_change_applies_from_the_next_sentence(rig):
    rig.tts.delay = 0.05
    say = asyncio.create_task(rig.call.say("One. Two. Three."))
    await until(lambda: rig.tts.spoken_in)
    rig.phone.push({"type": "voice", "id": "bm_george"})
    await say
    assert rig.tts.spoken_in[0] == "af_heart" and rig.tts.spoken_in[-1] == "bm_george" and len(rig.tts.spoken_in) == 3

async def test_a_refused_answer_does_not_start_the_away_timer():
    r = build(answer_ok=False); r.phone.push({"type": "answer"})
    await asyncio.wait_for(r.task, 2)
    assert r.call._away_since is None                          # the stale page's end is not the phone leaving

async def test_a_preview_asked_while_a_say_starts_is_refused():
    class SlowFlush(FakePhone):
        async def send_json(self, m):
            if m.get("type") == "flush": await asyncio.sleep(0.1)
            await super().send_json(m)
    r = build(phone=SlowFlush()); r.phone.push({"type": "answer"}); await until(lambda: r.call.status == "active")
    r.tts.delay = 0.05
    r.phone.push({"type": "preview", "id": "af_heart"})
    await until(lambda: r.tts.asked)
    say = asyncio.create_task(r.call.say("One. Two."))
    await asyncio.sleep(0.03)                                  # the say is stopping the preview; flush is slow
    r.phone.push({"type": "preview", "id": "af_heart"})
    assert (await say).status == "spoken"
    assert r.phone.of("notice") == [{"type": "notice", "code": "preview_busy"}]
    assert r.tts.asked == [PREVIEW_TEXT["en"], "One.", "Two."]
    r.phone.inbox.put_nowait(None); await r.task

async def test_a_second_preview_waits_for_the_first_to_play_out(rig):
    rig.phone.push({"type": "preview", "id": "af_heart"})
    await until(lambda: rig.phone.of("audio_end"))
    rig.phone.push({"type": "preview", "id": "af_heart"})      # streamed in a blink, but 80 ms of audio is still playing
    await until(lambda: rig.phone.of("notice"))
    assert rig.phone.of("notice") == [{"type": "notice", "code": "preview_busy"}] and len(rig.tts.asked) == 1

async def test_an_agent_say_flushes_a_preview_still_playing(rig):
    rig.phone.push({"type": "preview", "id": "af_heart"})
    await until(lambda: rig.phone.of("audio_end"))
    await rig.call.say("Hello.")
    assert rig.phone.of("flush") == [{"type": "flush"}]

async def test_unknown_voice_notice(rig):
    rig.phone.push({"type": "voice", "id": "xx_nobody"}, {"type": "voice", "id": ["bm_george"]}, {"type": "voice"})
    await until(lambda: len(rig.phone.of("notice")) == 3)
    assert rig.phone.of("notice") == [{"type": "notice", "code": "unknown_voice"}] * 3
    assert rig.call.voice_for("en") == "af_heart"

async def test_preview_streams_and_ends(rig):
    rig.phone.push({"type": "preview", "id": "bm_george"})
    await until(lambda: rig.phone.of("audio_end"))
    assert rig.phone.of("audio_end") == [{"type": "audio_end", "preview": True}]
    assert rig.tts.asked == [PREVIEW_TEXT["en"]] and rig.tts.spoken_in == ["bm_george"]
    assert sum(isinstance(m, bytes) for m in rig.phone.sent) == 2
    assert rig.phone.of("transcript") == [] and rig.call.voice_for("en") == "af_heart"
    assert (await rig.call.listen(0, 0)).status == "silence"

async def test_preview_speaks_in_the_voices_language(rig):
    rig.phone.push({"type": "preview", "id": "if_sara"})
    await until(lambda: rig.phone.of("audio_end"))
    assert rig.tts.asked == [PREVIEW_TEXT["it"]] and rig.tts.spoken_in == ["if_sara"]

async def test_preview_of_an_unknown_voice_is_refused(rig):
    rig.phone.push({"type": "preview", "id": "nope"})
    await until(lambda: rig.phone.of("notice"))
    assert rig.phone.of("notice")[0]["code"] == "unknown_voice" and rig.tts.asked == []

async def test_preview_limit(rig):
    for done in range(1, 7):
        rig.phone.push({"type": "preview", "id": "af_heart"})
        await until(lambda n=done: len(rig.phone.of("audio_end")) >= n)
        await asyncio.sleep(0.1)                              # its 80 ms of audio must play out first
    rig.phone.push({"type": "preview", "id": "af_heart"})
    await until(lambda: rig.phone.of("notice"))
    assert rig.phone.of("notice") == [{"type": "notice", "code": "preview_busy"}] and len(rig.tts.asked) == 6

async def test_only_one_preview_at_a_time(rig):
    rig.tts.delay = 0.05
    rig.phone.push({"type": "preview", "id": "af_heart"}, {"type": "preview", "id": "af_heart"})
    await until(lambda: rig.phone.of("notice"))
    assert rig.phone.of("notice") == [{"type": "notice", "code": "preview_busy"}]
    await until(lambda: rig.phone.of("audio_end"))
    assert len(rig.tts.asked) == 1

async def test_preview_refused_while_speaking(rig):
    rig.tts.delay = 0.05
    say = asyncio.create_task(rig.call.say("One. Two. Three."))
    await until(lambda: "agent_speaking" in rig.phone.states())
    rig.phone.push({"type": "preview", "id": "af_heart"})
    await until(lambda: rig.phone.of("notice"))
    assert rig.phone.of("notice") == [{"type": "notice", "code": "preview_busy"}]
    assert (await say).status == "spoken" and PREVIEW_TEXT["en"] not in rig.tts.asked

async def test_an_agent_say_cancels_a_preview(rig):
    rig.tts.delay = 0.05
    rig.phone.push({"type": "preview", "id": "bm_george"})
    await until(lambda: rig.tts.asked)
    r = await rig.call.say("Hello.")
    assert r.status == "spoken" and rig.phone.of("flush") == [{"type": "flush"}]
    assert rig.phone.of("audio_end") == [{"type": "audio_end"}]       # the say's, not the preview's

async def test_audio_end_after_say(rig):
    await rig.call.say("One. Two.")
    assert rig.phone.of("audio_end") == [{"type": "audio_end"}]
    assert isinstance(rig.phone.sent[rig.phone.sent.index({"type": "audio_end"}) - 1], bytes)

async def test_no_audio_end_for_an_interrupted_say(rig):
    rig.tts.delay = 0.05
    say = asyncio.create_task(rig.call.say("One. Two. Three. Four."))
    await until(lambda: "agent_speaking" in rig.phone.states())
    rig.phone.push({"type": "interrupt"})
    assert (await say).status == "interrupted" and rig.phone.of("audio_end") == []

async def test_budget_close_1008(rig):
    rig.phone.push(*[SILENCE] * 700)                          # 300 frames pass, 300 more are dropped, then the socket closes
    await asyncio.wait_for(rig.task, 2)
    assert rig.phone.closed == 1008 and rig.call.status == "active"

async def test_text_over_budget_closes_1008(rig):
    rig.phone.push(*[{"type": "nope"}] * 60)
    await asyncio.wait_for(rig.task, 2)
    assert rig.phone.closed == 1008

async def test_an_oversized_message_closes_1008(rig):
    rig.phone.push(bytes(40_000))
    await asyncio.wait_for(rig.task, 2)
    assert rig.phone.closed == 1008

async def test_answer_refused_when_not_current():
    r = build(answer_ok=False); r.phone.push({"type": "answer"})
    await asyncio.wait_for(r.task, 2)
    assert r.phone.of("error") == [{"type": "error", "code": "already_answered"}]
    assert r.call.status == "ringing" and "listening" not in r.phone.states() and r.phone.closed == 1000
    r.call.end("agent_gone")

async def test_a_preview_asked_as_a_say_ends_does_not_change_its_result(rig):
    rig.tts.delay = 0.02
    say = asyncio.create_task(rig.call.say("One. Two."))
    await until(lambda: rig.phone.of("audio_end"))             # all frames sent; the say is playing out
    rig.phone.push({"type": "preview", "id": "af_heart"})
    r = await say
    rig.phone.push({"type": "preview", "id": "af_heart"})
    assert (r.status, r.spoken_text) == ("spoken", "One. Two.") and r.first_audio_ms is not None
    assert rig.phone.of("notice")[:1] == [{"type": "notice", "code": "preview_busy"}]


# --- speech choices: speed, pace, listening ---------------------------------------------------------------------------

async def test_a_speech_message_sets_the_call(rig):
    rig.phone.push({"type": "speech", "setting": "speed", "value": "fast"},
                   {"type": "speech", "setting": "pace", "value": "long"},
                   {"type": "speech", "setting": "listening", "value": "fast"})
    await until(lambda: rig.call.speech.as_dict() == {"speed": "fast", "pace": "long", "listening": "fast"})
    assert rig.phone.of("notice") == []

@pytest.mark.parametrize("m", [{"setting": "volume", "value": "loud"}, {"setting": "speed", "value": "warp"},
                               {"setting": "speed"}, {"value": "slow"}, {"setting": 5, "value": None}])
async def test_an_unknown_speech_setting_or_value_gets_a_notice(rig, m):
    rig.phone.push({"type": "speech", **m})
    await until(lambda: rig.phone.of("notice"))
    assert rig.phone.of("notice") == [{"type": "notice", "code": "unknown_setting"}]
    assert rig.call.speech.as_dict() == {"speed": "normal", "pace": "normal", "listening": "accurate"}

async def test_an_oversized_speech_message_changes_nothing(rig):
    rig.phone.push({"type": "speech", "setting": "speed", "value": "x" * 10_000})   # over the control size: ignored
    rig.phone.push({"type": "speech", "setting": "pace", "value": "long"})          # the session still listens after it
    await until(lambda: rig.call.speech.pace == "long")
    assert rig.call.speech.speed == "normal" and rig.phone.of("notice") == []

async def test_speed_applies_from_the_next_sentence(rig):
    rig.tts.delay = 0.05
    say = asyncio.create_task(rig.call.say("One. Two."))
    await until(lambda: rig.tts.speeds)
    rig.phone.push({"type": "speech", "setting": "speed", "value": "fast"})
    await say
    assert rig.tts.speeds == [1.0, 1.2]

async def test_a_preview_is_spoken_at_the_call_speed(rig):
    rig.phone.push({"type": "speech", "setting": "speed", "value": "slow"})
    await until(lambda: rig.call.speech.speed == "slow")
    rig.phone.push({"type": "preview", "id": "af_heart"})
    await until(lambda: rig.phone.of("audio_end"))
    assert rig.tts.speeds == [0.85]

async def test_the_escape_cue_is_spoken_at_the_call_speed(rig):
    rig.call.set_speech("speed", "fast")
    rig.call.escape()
    await until(lambda: {"type": "transcript", "who": "agent", "text": ESCAPE_CUE["en"]} in rig.phone.sent)
    await until(lambda: rig.phone.of("audio_end"))            # the cue is two sentences: wait for both
    assert rig.tts.speeds == [1.2, 1.2]

async def test_pace_changes_the_open_detector(rig):
    rig.phone.push({"type": "speech", "setting": "pace", "value": "short"})
    await until(lambda: rig.call.speech.pace == "short")
    rig.phone.push(*[SPEECH] * 30, *[SILENCE] * 30)           # 600 ms: enough only at the short pace
    assert (await rig.call.listen(after=0, wait_s=2)).items[0].text == "hello"

async def test_a_new_session_starts_at_the_call_pace():
    r = build(pace="long")
    r.phone.push({"type": "answer"})
    await until(lambda: r.call.status == "active")
    r.phone.push(*[SPEECH] * 30, *[SILENCE] * 45)             # 900 ms: the normal pace would end the turn
    await asyncio.sleep(0.3)
    assert r.stt.beams == []
    r.phone.push(*[SILENCE] * 35)                             # 1500 ms in all
    await until(lambda: r.stt.beams)
    r.phone.inbox.put_nowait(None)
    await r.task

async def test_listening_sets_the_beam(rig):
    rig.phone.push(*[SPEECH] * 30, *[SILENCE] * 45)
    await rig.call.listen(after=0, wait_s=2)
    rig.phone.push({"type": "speech", "setting": "listening", "value": "fast"})
    await until(lambda: rig.call.speech.listening == "fast")
    rig.phone.push(*[SPEECH] * 30, *[SILENCE] * 45)
    await rig.call.listen(after=1, wait_s=2)
    assert rig.stt.beams == [5, 1]

async def test_a_speech_change_is_logged_without_content(rig, caplog):
    with caplog.at_level(logging.INFO, logger="mvc_server.session"):
        rig.phone.push({"type": "speech", "setting": "speed", "value": "slow"})
        await until(lambda: rig.call.speech.speed == "slow")
    lines = [r.getMessage() for r in caplog.records if "speech" in r.getMessage()]
    assert lines == ["call c1: speech speed=slow"]


# --- speech choices set by the agent ----------------------------------------------------------------------------------

async def test_a_choice_from_the_agent_is_sent_to_the_page(rig):
    rig.call.agent_set_speech("speed", "fast")
    await until(lambda: rig.phone.of("speech"))
    assert rig.phone.of("speech") == [{"type": "speech", "setting": "speed", "value": "fast"}]
    assert rig.phone.of("notice") == [] and rig.call.speech.speed == "fast"

async def test_a_pace_from_the_agent_changes_the_open_detector(rig):
    rig.call.agent_set_speech("pace", "short")
    rig.phone.push(*[SPEECH] * 30, *[SILENCE] * 30)           # 600 ms: enough only at the short pace
    assert (await rig.call.listen(after=0, wait_s=2)).items[0].text == "hello"

async def test_a_pace_from_the_agent_during_a_pause_keeps_the_turn(rig):
    rig.phone.push(*[SPEECH] * 30, *[SILENCE] * 5)
    await asyncio.sleep(0.1)
    rig.call.agent_set_speech("pace", "long")
    rig.phone.push(*[SILENCE] * 50, *[SPEECH] * 30, *[SILENCE] * 80)  # a 1000 ms pause: the normal pace would end the turn
    r = await rig.call.listen(after=0, wait_s=2)
    assert len(r.items) == 1 and r.dropped == 0
    await asyncio.sleep(0.1)
    assert rig.stt.beams == [5]                               # the one turn held both parts

async def test_a_choice_from_the_page_is_not_echoed(rig):
    rig.phone.push({"type": "speech", "setting": "speed", "value": "fast"})
    await until(lambda: rig.call.speech.speed == "fast")
    await asyncio.sleep(0.1)
    assert rig.phone.of("speech") == []

async def test_a_session_that_has_not_run_yet_already_hears_the_agent():
    r = build()
    r.task.cancel()                                           # the session exists, but its run() never started
    assert r.call.on_speech is not None                       # a change landing now is announced by it

async def test_the_speech_hook_is_cleared_when_the_session_ends():
    r = build(); r.phone.push({"type": "answer"})
    await until(lambda: r.call.status == "active")
    assert r.call.on_speech is not None
    r.phone.inbox.put_nowait(None)
    await r.task
    assert r.call.on_speech is None


# --- the sound of a turn, with the real measure --------------------------------------------------------------

class _LoudVad:
    """Speech is any frame with sound in it."""
    def prob(self, frame): return 0.9 if max(abs(v) for v in memoryview(frame).cast("h")) > 200 else 0.0


async def _heard_back(mic_of, text):
    """A call whose agent speaks three seconds of speech-like sound; the phone sends mic_of(agent) at 16 kHz, one
    frame per 20 ms of the session's clock. Returns the log lines and what the agent heard."""
    import numpy as np
    from test_likeness import resample, voice
    agent = voice(3.0, 24000, seed=1)
    now = [0.0]
    settings = Settings()
    call = Call("c1", caller="box · test", reason=None, languages=("en",), ring_timeout_s=120, quiet_timeout_s=120,
                settings=settings, clock=lambda: now[0])
    phone, stt, tts = FakePhone(), FakeStt(), FakeTts()
    stt.text, tts.audio = text, (agent * 32767).astype("<i2").tobytes()
    session = PhoneSession(call, phone, vad=_LoudVad(), stt=stt, tts=tts, settings=settings, voices=VOICES,
                           budget=SocketBudget(time.monotonic), on_answer=lambda: True, clock=lambda: now[0])
    task = asyncio.create_task(session.run())
    phone.push({"type": "answer"})
    await until(lambda: call.status == "active")
    say = asyncio.create_task(call.say("One two three four five six."))
    await until(lambda: sum(isinstance(m, bytes) for m in phone.sent) * 1920 >= len(tts.audio))  # all of it is sent
    mic = (np.clip(mic_of(resample(agent, 24000, 16000)), -1, 1) * 32767).astype("<i2").tobytes()
    frames = [mic[i:i + 640] for i in range(0, len(mic) - 639, 640)] + [SILENCE] * 60
    for frame in frames:
        now[0] += 0.02
        phone.push(frame)
        await until(phone.inbox.empty)
        await asyncio.sleep(0)
    now[0] = 10.0  # the say's wait for the phone to play it out is over
    await say
    heard = await call.listen(0, 1)
    phone.inbox.put_nowait(None)
    await task
    return heard


async def test_the_agents_own_sound_coming_back_is_dropped_as_echo(caplog):
    import numpy as np
    caplog.set_level("INFO")

    def echo(agent):  # second 0.5 to 2.5 of the agent, 200 ms late and quieter
        return np.concatenate([np.zeros(int(0.7 * 16000), np.float32), agent[int(0.5 * 16000):int(2.5 * 16000)] * 0.2])

    heard = await _heard_back(echo, "one two three four five six")
    assert heard.status == "silence"
    line = next(r.getMessage() for r in caplog.records if "echo dropped" in r.getMessage())
    numbers = {name: value for name, value, *_unit in (part.split() for part in line.split("; ")[1].split(", "))}
    assert float(numbers["likeness"]) > 0.8 and float(numbers["peak"]) >= 7 and abs(int(numbers["delay"]) - 200) <= 40


async def test_another_voice_saying_the_agents_words_reaches_the_agent(caplog):
    caplog.set_level("INFO")
    from test_likeness import voice

    def user(agent):  # the user says the same words half a second into the agent's speech
        import numpy as np
        return np.concatenate([np.zeros(int(0.5 * 16000), np.float32), voice(1.2, 16000, seed=9)])

    heard = await _heard_back(user, "one two three")
    assert heard.items[0].text == "one two three" and heard.items[0].over_speech is True
    assert not any("echo dropped" in r.getMessage() for r in caplog.records)
