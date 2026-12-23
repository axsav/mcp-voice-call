import asyncio

import pytest
from mvc_server.call import *
from mvc_server.config import Settings
from mvc_server.languages import ESCAPE_CUE, QUIET_FAREWELL


class Clock:
    def __init__(self): self.t = 0.0
    def __call__(self): return self.t

def new(clock=None, **kw):
    args = {"caller": "agent · test", "reason": None, "languages": ("en", "de"), "ring_timeout_s": 120,
            "quiet_timeout_s": 120, "settings": Settings(heartbeat_timeout_s=1e9), "clock": clock or Clock()}
    return Call("c1", **{**args, **kw})

def answered(clock=None):
    c = new(clock); c.answer(); c.phone_attached(True); return c


def test_a_call_starts_from_the_speech_settings():
    assert new().speech.as_dict() == {"speed": "normal", "pace": "normal", "listening": "accurate"}
    c = new(settings=Settings(speaking_speed="slow", listening="fast", heartbeat_timeout_s=1e9))
    assert c.speech.as_dict() == {"speed": "slow", "pace": "normal", "listening": "fast"}

def test_set_speech_changes_one_choice_and_refuses_a_bad_one():
    c = new()
    assert c.set_speech("pace", "long") is True
    assert c.speech.as_dict() == {"speed": "normal", "pace": "long", "listening": "accurate"}
    assert c.set_speech("pace", "never") is False and c.set_speech("colour", "red") is False
    assert c.speech.pace == "long"


async def test_ring_times_out():
    clk = Clock(); c = new(clk)
    clk.t = 119; c.tick(); assert c.status == "ringing"
    clk.t = 120; c.tick(); assert (c.status, c.ended_reason) == ("ended", "ring_timeout")

async def test_decline_only_while_ringing():
    c = new(); c.decline(); assert c.ended_reason == "declined"
    c2 = answered(); c2.decline(); assert c2.status == "active"

async def test_wait_status_returns_when_the_phone_answers():
    c = new()
    waiter = asyncio.create_task(c.wait_status("ringing", 5))
    await asyncio.sleep(0); c.answer()
    assert await waiter == "active" and c.answered_at is not None

async def test_say_before_the_answer_is_refused():
    with pytest.raises(CallNotActive):
        await new().say("Hi.")

async def test_say_returns_what_the_phone_session_reports():
    c = answered()
    task = asyncio.create_task(c.say("Hello there."))
    item = await c.next_say()
    assert (item.text, item.final) == ("Hello there.", None)
    item.done.set_result(SayResult("spoken", "Hello there.", 420))
    assert await task == SayResult("spoken", "Hello there.", 420)

async def test_say_limits():
    c = answered()
    with pytest.raises(BlankText): await c.say("  \n")
    with pytest.raises(TextTooLong): await c.say("x" * 1001)
    for _ in range(20):
        assert await c.say("ok", wait=False) == SayResult("queued", "", None)
    with pytest.raises(SayRateLimited): await c.say("ok", wait=False)

async def test_a_say_with_no_letter_or_digit_is_refused_like_blank_text():
    c = answered()
    for text in ("...", " - ", "?! …"):
        with pytest.raises(BlankText): await c.say(text, wait=False)
    assert (await c.say("Đ.", wait=False)).status == "queued"       # one letter is enough, diacritics too

async def test_listen_returns_what_was_heard_after_the_cursor():
    c = answered()
    c.heard("one", "en", 800, 210, 900); c.heard("two", "en", 700, 190, 900)
    r = await c.listen(after=1, wait_s=0)
    assert r.status == "utterance" and r.items == (Utterance(2, "two", "en", 700, 190, 900),) and r.dropped == 0

async def test_heard_keeps_over_speech():
    c = answered()
    c.heard("plain", "en", 1, 1, 1); c.heard("over", "en", 1, 1, 1, over_speech=True)
    r = await c.listen(after=0, wait_s=0)
    assert [u.over_speech for u in r.items] == [False, True]

async def test_listen_waits_then_reports_silence():
    assert (await answered().listen(after=0, wait_s=0.05)).status == "silence"

async def test_listen_wakes_when_something_is_heard():
    c = answered()
    waiter = asyncio.create_task(c.listen(after=0, wait_s=5))
    await asyncio.sleep(0); c.heard("da", "en", 300, 150, 900)
    assert (await waiter).items[0].text == "da"

async def test_only_20_undelivered_utterances_are_kept():
    c = answered()
    for i in range(25): c.heard(str(i), "en", 100, 10, 900)
    r = await c.listen(after=0, wait_s=0)
    assert (len(r.items), r.items[0].seq, r.dropped) == (20, 6, 5)

async def test_quiet_agent_gets_a_farewell():
    clk = Clock(); c = answered(clk)
    clk.t = 119; c.tick(); clk.t = 120; c.tick()
    item = await c.next_say()
    assert (item.text, item.final, c.status) == (QUIET_FAREWELL["en"], "agent_quiet", "active")

async def test_quiet_agent_without_a_phone_ends_at_once():
    clk = Clock(); c = answered(clk)
    clk.t = 100; c.phone_attached(False)      # the phone dropped 20 s before the quiet timeout: nobody to say goodbye to
    clk.t = 120; c.tick()
    assert (c.status, c.ended_reason) == ("ended", "agent_quiet")

async def test_say_and_listen_count_as_agent_activity():
    clk = Clock(); c = answered(clk)
    clk.t = 100; await c.listen(0, 0)
    clk.t = 200; c.tick()
    assert c.status == "active"
    with pytest.raises(asyncio.TimeoutError):           # no farewell was queued
        await asyncio.wait_for(c.next_say(), 0.01)

async def no_say_queued(c):
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(c.next_say(), 0.01)

async def test_an_agent_waiting_on_its_own_say_is_not_quiet():
    clk = Clock(); c = answered(clk)
    say = asyncio.create_task(c.say("A long sentence."))
    item = await c.next_say()                                # the phone session is playing it
    clk.t = 200; c.tick()
    await no_say_queued(c)                                   # no farewell while the say is in flight
    item.done.set_result(SayResult("spoken", "A long sentence.", 10)); await say
    clk.t = 319; c.tick(); await no_say_queued(c)            # quiet time counts from the say's end
    clk.t = 320; c.tick()
    assert (await c.next_say()).final == "agent_quiet"

async def test_an_agent_waiting_on_its_own_listen_is_not_quiet():
    clk = Clock(); c = answered(clk)
    listen = asyncio.create_task(c.listen(0, 5))
    await asyncio.sleep(0)
    clk.t = 200; c.tick()
    await no_say_queued(c)                                   # no farewell while the listen is in flight
    c.heard("da", "en", 300, 150, 900); await listen
    clk.t = 319; c.tick(); await no_say_queued(c)            # quiet time counts from the listen's end
    clk.t = 320; c.tick()
    assert (await c.next_say()).final == "agent_quiet"

async def test_only_say_and_listen_hold_off_the_quiet_timer():
    clk = Clock(); c = answered(clk)
    status = asyncio.create_task(c.wait_status("active", 5))  # a status wait is not a say or a listen
    await asyncio.sleep(0)
    clk.t = 120; c.tick()
    assert (await c.next_say()).final == "agent_quiet"
    status.cancel()
    with pytest.raises(asyncio.CancelledError):
        await status

async def test_the_farewell_is_queued_once():
    clk = Clock(); c = answered(clk)
    for t in (120, 121, 150, 200):
        clk.t = t; c.tick()
    assert (await c.next_say()).final == "agent_quiet"
    await no_say_queued(c)

async def test_a_call_lasts_30_minutes_at_most():
    clk = Clock(); c = answered(clk)
    for t in range(60, 1800, 60):
        clk.t = t; await c.listen(0, 0); c.tick()
    clk.t = 1800; c.tick()
    assert c.ended_reason == "max_duration"

async def test_phone_away_for_60_s_ends_the_call():
    clk = Clock(); c = answered(clk)
    clk.t = 10; c.phone_attached(False)
    clk.t = 69; c.tick(); assert c.status == "active"
    clk.t = 70; c.tick(); assert c.ended_reason == "user_left"

async def test_end_resolves_pending_says_and_wakes_listeners():
    c = answered()
    say = asyncio.create_task(c.say("Hello.")); listen = asyncio.create_task(c.listen(0, 5))
    await asyncio.sleep(0); c.end("hangup")
    assert await say == SayResult("ended", "", None)
    assert await listen == ListenResult("ended", reason="hangup")
    assert await c.next_say() is None
    c.end("error"); assert c.ended_reason == "hangup"       # idempotent: the first reason stays


async def test_a_say_cancelled_while_queued_is_never_spoken():
    c = answered()
    first = asyncio.create_task(c.say("First."))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    second = asyncio.create_task(c.say("Second."))
    item = await c.next_say()
    assert item.text == "Second."
    item.done.set_result(SayResult("spoken", "Second.", 10))
    assert (await second).status == "spoken"

async def test_a_say_cancelled_after_the_session_took_it_can_still_be_resolved():
    c = answered()
    task = asyncio.create_task(c.say("Hello there."))
    item = await c.next_say()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    item.done.set_result(SayResult("spoken", "Hello there.", 10))      # must not raise InvalidStateError
    assert item.done.result().status == "spoken"


def with_heartbeats(clk, c, until, every=5):
    while clk.t + every <= until:
        clk.t += every; c.heartbeat(); c.tick()


async def test_heartbeat_loss_ends_call():
    clk = Clock(); c = new(clk, settings=Settings(heartbeat_timeout_s=15.0))
    clk.t = 14.9; c.tick(); assert c.status == "ringing"
    clk.t = 15.1; c.tick()
    assert (c.status, c.ended_reason) == ("ended", "agent_gone")

async def test_a_heartbeat_restarts_the_window():
    clk = Clock(); c = new(clk, settings=Settings(heartbeat_timeout_s=15.0)); c.answer()
    clk.t = 14; c.heartbeat(); clk.t = 28; c.tick(); assert c.status == "active"
    clk.t = 29.1; c.tick(); assert c.ended_reason == "agent_gone"

async def test_heartbeat_not_activity():
    clk = Clock(); c = new(clk, settings=Settings(heartbeat_timeout_s=15.0)); c.answer(); c.phone_attached(True)
    with_heartbeats(clk, c, 115)
    assert c.status == "active"
    clk.t = 120; c.heartbeat(); c.tick()
    item = await c.next_say()
    assert (item.text, item.final, c.status) == (QUIET_FAREWELL["en"], "agent_quiet", "active")

async def test_pause_marks_an_active_call_and_the_next_say_or_listen_clears_it():
    c = answered(); assert c.paused is False
    c.pause(); assert c.paused is True
    await c.listen(0, 0); assert c.paused is False
    c.pause()
    await c.say("Hi.", wait=False); assert c.paused is False

async def test_a_pause_during_a_listen_in_flight_survives_its_end():
    c = answered()
    t = asyncio.create_task(c.listen(0, 0.05)); await asyncio.sleep(0)
    c.pause(); assert (await t).status == "silence"
    assert c.paused is True
    t = asyncio.create_task(c.listen(0, 5)); await asyncio.sleep(0)
    c.pause()          # already clear? the new listen cleared it at its start
    c.heard("hi", "en", 1, 1, 1); assert (await t).status == "utterance"
    assert c.paused is True
    await c.listen(0, 0); assert c.paused is False

async def test_pause_is_ignored_unless_the_call_is_active():
    c = answered(); c.end("hangup"); c.pause(); assert c.paused is False

async def test_pause_wakes_waiters_and_the_clearing_request_does_too():
    c = answered()
    seen = asyncio.create_task(c.wait_pause_state_change((False, False, False)))
    await asyncio.sleep(0); c.pause(); await asyncio.wait_for(seen, 1)
    assert c.paused is True
    seen = asyncio.create_task(c.wait_pause_state_change((True, False, False)))
    await asyncio.sleep(0); await c.listen(0, 0); await asyncio.wait_for(seen, 1)

async def test_pausing_is_not_agent_activity_the_quiet_timer_runs_on():
    clk = Clock(); c = answered(clk)
    clk.t = 100; c.pause(); clk.t = 120; c.tick()
    item = await c.next_say()
    assert (item.text, item.final) == (QUIET_FAREWELL["en"], "agent_quiet")

async def test_set_voice_changes_only_its_language():
    c = italian(); c.set_voice("bm_george")
    assert (c.voice_for("en"), c.voice_for("it")) == ("bm_george", "if_sara")
    c.set_voice("im_nicola")
    assert (c.voice_for("en"), c.voice_for("it")) == ("bm_george", "im_nicola")


# --- stage 2: Escape, awaiting words, wake ----------------------------------

def test_pause_while_ringing_withdraws_the_call():
    c = new(); c.pause()
    assert (c.status, c.ended_reason) == ("ended", "agent_stopped")

def test_escape_while_ringing_withdraws_the_call():
    c = new(); c.escape()
    assert (c.status, c.ended_reason) == ("ended", "agent_stopped")

async def test_escape_awaits_words_and_calls_on_escape():
    c = answered(); calls = []; c.on_escape = lambda: calls.append(1)
    c.escape()
    assert (c.paused, c.awaiting_words, c.resumed, calls) == (True, True, False, [1])

async def test_a_second_escape_does_not_queue_a_second_cue():
    c = answered(); calls = []; c.on_escape = lambda: calls.append(1)
    c.escape(); c.escape()
    assert calls == [1]

async def test_paused_then_escape_still_awaits():
    c = answered(); c.pause(); c.escape()
    assert c.awaiting_words is True

async def test_the_first_turn_after_escape_wakes_with_all_undelivered_words():
    c = answered()
    c.heard("a", "en", 1, 1, 1); c.escape(); c.heard("b", "en", 1, 1, 1)
    r = await c.wait_wake(1)
    assert r.status == "wake" and [(u.text, before) for u, before in r.items] == [("a", True), ("b", False)]
    assert (c.awaiting_words, c.resumed) == (False, True)

async def test_a_turn_in_progress_at_escape_counts():
    c = answered(); c.escape(); c.heard("x", "en", 1, 1, 1)
    r = await c.wait_wake(1)
    assert r.status == "wake" and [(u.text, before) for u, before in r.items] == [("x", False)]

async def test_delivered_words_never_come_back_from_listen():
    c = new(settings=Settings(heartbeat_timeout_s=1e9, heard_keep=2)); c.answer()
    c.heard("a", "en", 1, 1, 1); c.escape(); c.heard("b", "en", 1, 1, 1)
    await c.wait_wake(1)
    assert (await c.listen(0, 0)).status == "silence"
    c.heard("c", "en", 1, 1, 1)
    r = await c.listen(0, 0)
    assert [u.text for u in r.items] == ["c"] and r.dropped == 0

async def test_words_wait_when_no_watcher_and_the_next_wake_takes_them():
    c = answered(); c.escape()
    assert (await c.wait_wake(0)).status == "none"
    c.heard("late", "en", 1, 1, 1)
    r = await c.wait_wake(0)
    assert r.status == "wake" and [u.text for u, _ in r.items] == ["late"]

async def test_a_newer_wake_wait_supersedes_the_older():
    c = answered(); c.escape()
    old = asyncio.create_task(c.wait_wake(5)); await asyncio.sleep(0)
    new_ = asyncio.create_task(c.wait_wake(5)); await asyncio.sleep(0)
    assert (await asyncio.wait_for(old, 1)).status == "superseded"
    c.heard("x", "en", 1, 1, 1)
    assert (await asyncio.wait_for(new_, 1)).status == "wake"

async def test_binding_another_session_supersedes_the_waiter():
    c = answered(); c.bind("s1"); c.escape()
    t = asyncio.create_task(c.wait_wake(5)); await asyncio.sleep(0)
    c.bind("s1"); await asyncio.sleep(0); assert not t.done()
    c.bind("s2")
    assert (await asyncio.wait_for(t, 1)).status == "superseded" and c.session_id == "s2"

async def test_wait_wake_returns_none_after_wait_s_and_ended_when_the_call_ends():
    c = answered(); c.escape()
    assert (await c.wait_wake(0.05)).status == "none"
    t = asyncio.create_task(c.wait_wake(5)); await asyncio.sleep(0)
    c.end("hangup")
    assert (await asyncio.wait_for(t, 1)).status == "ended"

async def test_a_wake_wait_holds_the_quiet_timer():
    clk = Clock(); c = answered(clk); c.escape()
    t = asyncio.create_task(c.wait_wake(1000)); await asyncio.sleep(0)
    clk.t = 500; c.tick()
    assert c.status == "active" and not c._farewell_queued
    t.cancel(); await asyncio.gather(t, return_exceptions=True)

async def test_a_wake_wait_while_not_awaiting_does_not_hold_the_quiet_timer():
    clk = Clock(); c = answered(clk)
    t = asyncio.create_task(c.wait_wake(1000)); await asyncio.sleep(0)
    clk.t = 500; c.tick()
    assert (await c.next_say()).text == QUIET_FAREWELL["en"]
    t.cancel(); await asyncio.gather(t, return_exceptions=True)

async def test_a_listen_in_flight_at_escape_does_not_lose_the_wake():
    c = answered()
    t = asyncio.create_task(c.listen(0, 5)); await asyncio.sleep(0)
    c.escape(); c.heard("x", "en", 1, 1, 1)
    assert [u.text for u in (await t).items] == ["x"]     # the abandoned request got it, the client never saw it
    r = await c.wait_wake(0)
    assert r.status == "wake" and [(u.text, b) for u, b in r.items] == [("x", False)]

async def test_an_abandoned_listens_words_come_back_without_a_wake():
    c = answered(); c.heard("x", "en", 1, 1, 1)
    await c.listen(0, 0)                                  # the client dropped this result
    r = await c.listen(0, 0)
    assert [u.text for u in r.items] == ["x"] and r.dropped == 0

async def test_a_wake_does_not_repeat_acknowledged_words():
    c = answered(); c.heard("a", "en", 1, 1, 1); c.escape(); c.heard("b", "en", 1, 1, 1)
    c.ack(1)
    r = await c.wait_wake(0)
    assert [(u.text, b) for u, b in r.items] == [("b", False)]

async def test_ack_beyond_the_latest_seq_is_clamped():
    c = answered(); c.heard("a", "en", 1, 1, 1); c.ack(99); c.heard("b", "en", 1, 1, 1)
    assert [u.text for u in (await c.listen(0, 0)).items] == ["a", "b"]    # ack only counts through seq 1: listen(0) unaffected
    c.escape(); c.heard("c", "en", 1, 1, 1)
    assert [u.text for u, _ in (await c.wait_wake(0)).items] == ["b", "c"]

async def test_say_or_listen_while_awaiting_ends_the_wait():
    c = answered(); c.escape()
    await c.listen(0, 0)
    assert (c.awaiting_words, c.resumed) == (False, False)
    c.escape(); await c.say("Hi.", wait=False)
    assert (c.awaiting_words, c.resumed) == (False, False)

def test_typed_ends_awaiting_and_marks_resumed():
    c = answered(); c.escape(); c.typed()
    assert (c.awaiting_words, c.resumed) == (False, True)

async def test_queue_cue_ignores_the_say_rate_limit():
    c = answered()
    for _ in range(20): await c.say("ok", wait=False)
    c.queue_cue()
    items = [await c.next_say() for _ in range(21)]
    assert items[-1].text == ESCAPE_CUE["en"]

async def test_pause_state_change_is_seen():
    c = answered()
    t = asyncio.create_task(c.wait_pause_state_change((False, False, False))); await asyncio.sleep(0)
    c.escape()
    assert await asyncio.wait_for(t, 1) == (True, True, False) == c.pause_state


async def test_typing_after_a_long_wait_does_not_trigger_an_instant_farewell():
    clk = Clock(); c = answered(clk); c.escape()
    t = asyncio.create_task(c.wait_wake(1000)); await asyncio.sleep(0)
    clk.t = 500; c.typed()
    t.cancel(); await asyncio.gather(t, return_exceptions=True)
    c.tick()
    await no_say_queued(c)

async def test_a_listen_after_beyond_what_was_heard_does_not_suppress_a_later_wake():
    c = answered(); c.heard("a", "en", 1, 1, 1)
    await c.listen(999, 0)
    c.escape(); c.heard("b", "en", 1, 1, 1)
    r = await c.wait_wake(0)
    assert r.status == "wake" and [u.text for u, _ in r.items] == ["b"]


async def test_the_gap_between_two_wake_polls_is_not_quiet():
    clk = Clock(); c = answered(clk); c.escape()
    clk.t = 124
    assert (await c.wait_wake(0)).status == "none"      # a poll ended; the next one is not in yet
    clk.t = 125; c.tick()
    assert c.status == "active" and not c._farewell_queued
    await no_say_queued(c)

async def test_without_a_watcher_the_awaiting_call_still_goes_quiet():
    clk = Clock(); c = answered(clk); c.escape()
    assert (await c.wait_wake(0)).status == "none"
    clk.t = 130; c.tick()                               # the last poll is 130 s old: no watcher
    assert (await c.next_say()).text == QUIET_FAREWELL["en"]


# --- languages ---------------------------------------------------------------

def italian(**kw):
    c = new(speakable=("it", "en"), voices={"en": "af_heart", "it": "if_sara"}, **kw)
    c.answer(); c.phone_attached(True); return c

def hear(c, text, language):
    c.heard(text, language, 100, 100, 100)

def test_call_defaults_reply_language_to_first_speakable():
    assert italian().reply_language == "it"
    assert new().reply_language == "en"

async def test_say_without_language_uses_reply_language_voice():
    c = italian()
    hear(c, "how are you today", "en")
    assert c.reply_language == "en"
    hear(c, "come stai oggi amico", "it")
    await c.say("Bene.", wait=False)
    item = await c.next_say()
    assert (item.language, c.voice_for(item.language)) == ("it", "if_sara")

async def test_say_with_language_speaks_it_whatever_the_reply_language():
    c = italian()
    await c.say("Hi.", wait=False, language="en")
    assert (await c.next_say()).language == "en"

async def test_say_refuses_unspeakable_language():
    c = italian()
    with pytest.raises(LanguageNotSpeakable) as e:
        await c.say("Hallo.", language="de")
    assert str(e.value) == "language: one of it, en"

async def test_say_normalises_language():
    c = italian()
    for code in ("IT", "it-IT", "en_GB"):
        await c.say("Hi.", wait=False, language=code)
    assert [(await c.next_say()).language for _ in range(3)] == ["it", "it", "en"]

async def test_escape_cue_in_reply_language():
    c = italian(); c.queue_cue()
    item = await c.next_say()
    assert (item.text, item.language) == (ESCAPE_CUE["it"], "it")

async def test_quiet_farewell_in_reply_language():
    clk = Clock(); c = new(clk, speakable=("it", "en"), voices={"en": "af_heart", "it": "if_sara"})
    c.answer(); c.phone_attached(True)
    clk.t = 121; c.tick()
    item = await c.next_say()
    assert (item.text, item.language) == (QUIET_FAREWELL["it"], "it")


# --- background mode ---------------------------------------------------------

async def test_background_poll_keeps_escape_state():
    c = answered(); c.escape(); before = c.pause_state
    poll = asyncio.create_task(c.listen(0, 5, background=True))
    await asyncio.sleep(0)
    assert c.pause_state == before == (True, True, False)
    c.heard("x", "en", 1, 1, 1); await poll
    assert c.pause_state == before

async def test_plain_listen_still_clears_escape_state():
    c = answered(); c.escape()
    poll = asyncio.create_task(c.listen(0, 5))
    await asyncio.sleep(0)
    assert c.pause_state == (False, False, False)
    c.heard("x", "en", 1, 1, 1); await poll

async def test_background_mode_has_no_quiet_timeout():
    clk = Clock(); c = answered(clk)
    assert (await c.listen(0, 0, background=True)).status == "silence"
    clk.t = 300; c.tick()
    assert c.status == "active" and c.background
    await no_say_queued(c)

async def test_plain_calls_keep_the_quiet_timeout():
    clk = Clock(); c = answered(clk)
    assert (await c.listen(0, 0)).status == "silence"
    clk.t = 300; c.tick()
    assert (await c.next_say()).final == "agent_quiet"

async def test_wake_hands_nothing_while_a_background_listen_waits():
    c = answered(); c.escape()
    poll = asyncio.create_task(c.listen(0, 5, background=True))
    await asyncio.sleep(0)
    c.heard("x", "en", 1, 1, 1)
    r = await c.wait_wake(0)  # the poll has not run yet: it still counts as in flight
    assert r.status == "none" and c.awaiting_words
    assert [u.text for u in (await poll).items] == ["x"]

async def test_ack_in_background_mode_clears_escape_state():
    c = answered(); c.escape(); c.heard("x", "en", 1, 1, 1)
    await c.listen(0, 0, background=True)
    assert c.pause_state == (True, True, False)
    c.ack(1)
    assert c.pause_state == (False, False, False)

async def test_ack_outside_background_mode_leaves_escape_state():
    c = answered(); c.escape(); c.heard("x", "en", 1, 1, 1)
    c.ack(1)
    assert c.pause_state == (True, True, False)

async def test_a_wake_does_not_hand_words_a_background_poll_returned_before_its_ack():
    c = answered(); c.escape(); c.heard("x", "en", 1, 1, 1)
    assert [u.text for u in (await c.listen(0, 0, background=True)).items] == ["x"]
    assert (await c.wait_wake(0)).status == "none"
    assert c.pause_state == (True, True, False)
    c.ack(1)
    assert c.pause_state == (False, False, False)

async def test_words_a_background_poll_returned_without_an_ack_reach_the_next_listen():
    c = answered(); c.heard("x", "en", 1, 1, 1)
    await c.listen(0, 0, background=True)
    assert [u.text for u in (await c.listen(0, 0)).items] == ["x"]

async def test_the_first_poll_of_a_background_listen_is_the_agent_acting():
    c = answered(); c.escape()
    poll = asyncio.create_task(c.listen(0, 5, background=True, fresh=True))
    await asyncio.sleep(0)
    assert c.pause_state == (False, False, False) and c.background
    c.heard("x", "en", 1, 1, 1); await poll

async def test_a_reply_to_the_first_poll_then_long_work_is_not_quiet():
    clk = Clock(); c = answered(clk)
    c.heard("yes, run the tests", "en", 1, 1, 1)
    assert [u.text for u in (await c.listen(0, 0, background=True, fresh=True)).items] == ["yes, run the tests"]
    c.ack(1)
    clk.t = 300; c.tick()
    assert c.status == "active"
    await no_say_queued(c)

async def test_escape_during_a_first_poll_hands_the_words_once():
    c = answered()
    poll = asyncio.create_task(c.listen(0, 5, background=True, fresh=True))
    await asyncio.sleep(0)
    c.escape(); c.heard("x", "en", 1, 1, 1)
    assert (await c.wait_wake(0)).status == "none"  # the poll has not run yet: it hands the words
    assert [u.text for u in (await poll).items] == ["x"]
    assert (await c.wait_wake(0)).status == "none"  # returned before its ack: still not the wake's
    c.ack(1)
    assert c.pause_state == (False, False, False)
