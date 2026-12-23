import json
import threading
import time

import pytest
from mcp_voice_call.api import ServerError
from mcp_voice_call.calls import POLL_S, RING_WAIT_S, SAY_FLOOR_S, TOOL_BUDGET_S, CallDesk, ToolInputError

from tests.conftest import ID, JOIN_URL, OPEN_URL
from tests.fakes import ScriptedServer

OPENING = "Hello, this is the customs session. I have one question."
SILENCE = {"call": "active", "heard": None, "language": None, "interrupted": False, "call_id": ID}
SAID = dict(SILENCE, first_audio_ms=120)  # a say result with nothing heard: it carries the first-audio time
NO_CALL = {"call": "ended", "heard": None, "reason": None}
SAY_CUT = {"call": "failed", "detail": "timeout: the speech was not confirmed in time and may not have been heard"}
LAST_WORDS = "stop, do not run it. bye"


# --- placing the call and waiting for the answer ---------------------------------------------------------------------

def test_call_user_creates_the_call_and_returns_the_link(desk, gw):
    r = desk.call_user("cp", OPENING, reason="Gate is green on 1938")
    assert r == {"call": "ringing", "call_id": ID, "seconds_left": 120, "page": "opened"}
    assert gw.created == {"caller": "cp", "reason": "Gate is green on 1938", "ring_timeout_s": 120, "owner_pid": None}
    assert gw.status_calls == 0 and gw.said == []


def test_call_user_sends_owner_pid_when_the_desk_has_one(clock, gw):
    CallDesk(gw, clock=clock, owner_pid=4321).call_user("cp", OPENING)
    assert gw.created["owner_pid"] == 4321


def test_call_user_omits_owner_pid_when_the_desk_has_none(desk, gw):
    desk.call_user("cp", OPENING)
    assert gw.created["owner_pid"] is None


def test_listen_waits_for_the_answer_speaks_the_opening_and_returns_the_first_reply(desk, gw):
    desk.call_user("cp", OPENING)
    gw.answer_after(20)
    gw.hear(1, "da, slušam", "sr")
    assert desk.listen(60) == {"call": "active", "call_id": ID, "heard": "da, slušam", "language": "sr", "interrupted": False,
                                "stt_ms": 200}
    desk.listen(0)
    assert gw.said == [OPENING]


def test_listen_while_still_ringing(desk, gw, clock):
    desk.call_user("cp", OPENING)
    r = desk.listen(90)
    assert r["call"] == "ringing" and 35 <= r["seconds_left"] <= 45 and "join_url" not in r
    assert clock.now <= RING_WAIT_S + POLL_S and gw.said == []


def test_answer_between_two_listens_is_not_lost(desk, gw):
    desk.call_user("cp", OPENING)
    gw.answer_after(RING_WAIT_S + 1)  # answered just after the first listen stopped waiting
    assert desk.listen(90)["call"] == "ringing"
    gw.hear(1, "tu sam", "sr")
    assert desk.listen(30)["heard"] == "tu sam" and gw.said == [OPENING]


@pytest.mark.parametrize("reason,expected", [("ring_timeout", {"call": "no_answer"}), ("declined", {"call": "declined"}),
                                             ("error", {"call": "failed", "detail": "error"})])
def test_a_call_that_ends_while_ringing(desk, gw, reason, expected):
    desk.call_user("cp", OPENING)
    gw.end_after(30, reason)
    assert desk.listen(60) == expected
    gw.reset()
    assert desk.call_user("cp", OPENING)["call"] == "ringing"  # the desk is free again


def test_listen_zero_while_ringing_asks_once_and_returns(desk, gw, clock):
    desk.call_user("cp", OPENING)
    assert desk.listen(0) == {"call": "ringing", "call_id": ID, "seconds_left": 120}
    assert gw.status_calls == 1 and clock.now == 0


# --- speaking and listening on an active call ------------------------------------------------------------------------

def test_say_then_listen(desk_active, gw):
    _reply_after_say(gw, 1, "ok")
    assert desk_active.say("Is the gate green?") == {"heard": "ok", "language": "en", "interrupted": False, "call": "active", "call_id": ID,
                                                               "first_audio_ms": 120, "stt_ms": 200}
    assert gw.said[-1] == "Is the gate green?"


def test_say_with_listen_zero_does_not_listen(desk_active, gw):
    before = len(gw.listen_calls)
    _reply_after_say(gw, 1, "ok")
    assert desk_active.say("One moment.", listen_s=0) == SAID
    assert all(wait == 0 for _after, wait in gw.listen_calls[before:]) and gw.said[-1] == "One moment."


def test_say_listens_only_inside_the_budget(desk_active, gw, clock):
    gw.say_takes = 80
    start, n = clock.now, len(gw.listen_calls)
    assert desk_active.say("A long explanation.", listen_s=30) == SAID
    assert sum(wait for _, wait in gw.listen_calls[n:]) == TOOL_BUDGET_S - 80
    assert clock.now - start == TOOL_BUDGET_S


# --- the budget covers speaking ----------------------------------------------------------------------------------------

def test_a_say_held_too_long_is_cut_at_the_budget_and_the_call_is_kept(desk_active, gw, clock):
    gw.say_takes = 118
    start = clock.now
    assert desk_active.say("Is the gate green?") == SAY_CUT
    assert clock.now - start <= TOOL_BUDGET_S and gw.say_timeouts[-1] == TOOL_BUDGET_S
    gw.say_takes = 0
    gw.hear(1, "ok", "en")
    assert desk_active.listen(10)["heard"] == "ok"  # the call was kept
    assert gw.ended == []


def test_an_opening_held_after_a_late_answer_is_cut_and_spoken_by_the_next_listen(desk, gw, clock):
    desk.call_user("cp", OPENING)
    gw.answer_after(74)
    gw.say_takes = 60
    assert desk.listen(90) == SAY_CUT
    assert clock.now <= TOOL_BUDGET_S and gw.say_timeouts == [TOOL_BUDGET_S - 74]
    gw.say_takes = 0
    gw.hear(1, "da", "sr")
    assert desk.listen(30)["heard"] == "da"
    assert gw.said == [OPENING]


def test_a_say_late_in_the_budget_still_gets_the_floor(desk, gw):
    desk.call_user("cp", OPENING)
    gw.answer_after(0)
    gw.say_takes = 97  # the opening is confirmed after 97 s; 3 s of the budget are left for the text
    assert desk.say("Go on.", listen_s=0) == SAY_CUT
    assert gw.say_timeouts == [TOOL_BUDGET_S, SAY_FLOOR_S] and gw.said == [OPENING]


def test_a_farewell_held_too_long_does_not_keep_hang_up(desk_active, gw, clock):
    gw.say_takes = 200
    start = clock.now
    assert desk_active.hang_up("Bye.") == {"call": "ended"}
    assert clock.now - start <= TOOL_BUDGET_S and gw.ended == [ID]
    assert desk_active.listen(0) == NO_CALL


def test_interrupted_say_reports_it(desk_active, gw):
    gw.say_status = "interrupted"
    assert desk_active.say("Let me explain the whole thing.", listen_s=0) == dict(
        SAID, interrupted=True, played="Let me explain the whole thing.")


def test_several_utterances_are_joined_and_seq_advances(desk_active, gw):
    gw.hear(5, "second", "en")
    gw.hear(4, "first", "sr")
    r = desk_active.listen(30)
    assert (r["heard"], r["language"]) == ("first second", "en")
    desk_active.listen(0)
    assert gw.listen_calls[-1] == (5, 0)


def test_dropped_utterances_are_reported(desk_active, gw):
    gw.next_dropped = 2
    gw.hear(1, "still here", "en")
    assert desk_active.listen(30) == {"call": "active", "call_id": ID, "heard": "still here", "language": "en", "interrupted": False,
                                      "missed": 2, "stt_ms": 200}


def test_silence(desk_active, gw, clock):
    start = clock.now
    assert desk_active.listen(30) == SILENCE
    assert clock.now - start == 30
    assert [wait for _, wait in gw.listen_calls[1:]] == [POLL_S] * 3


def test_call_ended_while_listening(desk_active, gw):
    gw.end_after(5, "user_left")
    assert desk_active.listen(30) == {"call": "ended", "heard": None, "reason": "user_left"}
    assert desk_active.listen(0) == NO_CALL
    assert desk_active.call_user("cp", OPENING)["call"] == "ringing"  # the desk is free


def test_say_on_a_call_that_has_ended(desk_active, gw):
    gw.end_after(0, "agent_quiet")  # the server answers the say with 409
    assert desk_active.say("Are you still there?") == {"call": "ended", "heard": None, "reason": "agent_quiet"}
    assert "Are you still there?" not in gw.said
    assert desk_active.listen(0) == NO_CALL


def test_say_on_a_call_that_has_ended_returns_the_last_words(desk_active, gw):
    gw.hear(1, LAST_WORDS, "en")
    gw.end_after(0, "user_left")  # the say is answered with 409; the status says ended
    assert desk_active.say("Running it now.") == {"call": "ended", "heard": LAST_WORDS, "language": "en",
                                                  "reason": "user_left", "stt_ms": 200}
    assert desk_active.listen(0) == NO_CALL


def test_say_on_a_call_that_is_gone_returns_the_last_words(desk_active, gw):
    gw.hear(1, LAST_WORDS, "en")
    gw.fail_next("call_not_found", 404, "No such call.")
    gw.end_after(0, "agent_quiet")
    assert desk_active.say("Running it now.") == {"call": "ended", "heard": LAST_WORDS, "language": "en",
                                                  "reason": "agent_quiet", "stt_ms": 200}


def test_a_say_answered_ended_returns_the_last_words(desk_active, gw):
    gw.hear(1, LAST_WORDS, "sr")
    gw.say_status, gw.say_takes = "ended", 5
    gw.end_after(3, "user_left")  # the user hung up while the text was spoken
    assert desk_active.say("Running it now.") == {"call": "ended", "heard": LAST_WORDS, "language": "sr",
                                                  "reason": "user_left", "stt_ms": 200}
    assert gw.listen_calls[-1] == (0, 0)


def test_a_failing_last_words_request_is_ignored(desk_active, gw, monkeypatch):
    gw.end_after(0, "user_left")

    def broken(call_id, after, wait_s):
        raise ServerError(None, "unreachable", "down")

    monkeypatch.setattr(gw, "listen", broken)
    assert desk_active.say("Running it now.") == {"call": "ended", "heard": None, "reason": "user_left"}


def test_a_create_reply_without_open_url_is_bad_response_and_the_call_is_ended(clock, log):
    gw = ScriptedServer(clock, call_id=ID, join_url=JOIN_URL, open_url="")
    desk = CallDesk(gw, clock=clock, log=log.append)
    assert desk.call_user("cp", OPENING) == {"call": "failed", "detail": "bad_response"}
    assert gw.ended == [ID]


def test_a_create_reply_without_join_url_is_bad_response_and_the_call_is_ended(clock, log):
    gw = ScriptedServer(clock, call_id=ID, join_url="", open_url=OPEN_URL)
    desk = CallDesk(gw, clock=clock, log=log.append)
    assert desk.call_user("cp", OPENING) == {"call": "failed", "detail": "bad_response"}
    assert gw.ended == [ID]


def test_conflict_on_a_call_that_is_still_live_is_a_failure(desk_active, gw):
    gw.fail_next("call_not_active", 409, "The call is not active.")
    assert desk_active.listen(10) == {"call": "failed", "detail": "call_not_active: The call is not active."}
    gw.hear(1, "ok", "en")
    assert desk_active.listen(10)["heard"] == "ok"  # the call was kept


def test_say_while_ringing_does_not_speak(desk, gw):
    desk.call_user("cp", OPENING)
    assert desk.say("Are you there?") == {"call": "ringing", "call_id": ID, "seconds_left": 120}
    assert gw.said == []


def test_say_right_after_the_answer_speaks_the_opening_first(desk, gw):
    desk.call_user("cp", OPENING)
    gw.answer_after(0)
    assert desk.say("And one more thing.", listen_s=0)["call"] == "active"
    assert gw.said == [OPENING, "And one more thing."]


def test_listen_and_say_without_a_call(desk):
    assert desk.listen(10) == NO_CALL
    assert desk.say("Anyone?") == NO_CALL


# --- refusals and server failures -----------------------------------------------------------------------------------

IN_PROGRESS = {"call": "failed", "detail": "a call is already in progress: use say, listen or hang_up"}


def test_second_call_while_one_is_live_is_refused(desk_active, gw):
    assert desk_active.call_user("cp", OPENING) == IN_PROGRESS
    assert gw.create_count == 1 and gw.ended == []


def test_second_call_while_one_rings_is_refused(desk, gw):
    desk.call_user("cp", OPENING)
    assert desk.call_user("cp", OPENING) == {
        "call": "failed", "detail": "a call is already ringing: call listen to wait for the answer, or hang_up and call again"}
    assert gw.create_count == 1 and gw.ended == []


def test_a_call_that_ended_unseen_does_not_block_the_next(desk_active, gw, log):
    gw.end_after(0, "user_left")  # ended while the agent was not listening
    assert desk_active.call_user("cp", OPENING) == {"call": "ringing", "call_id": ID, "seconds_left": 120, "page": "opened"}
    assert gw.create_count == 2
    assert [e.get("reason") for e in log if e["event"] == "call.ended"] == ["user_left"]


def test_a_failed_status_check_keeps_the_held_call(desk_active, gw):
    gw.fail_next("unreachable")
    assert desk_active.call_user("cp", OPENING) == IN_PROGRESS
    assert gw.create_count == 1
    gw.hear(1, "ok", "en")
    assert desk_active.listen(10)["heard"] == "ok"  # the call was kept


def test_a_held_call_the_server_no_longer_knows_does_not_block_the_next(desk_active, gw, log):
    gw.forget_call()  # the server dropped the ended call: its status answers 404
    assert desk_active.call_user("cp", OPENING) == {"call": "ringing", "call_id": ID, "seconds_left": 120, "page": "opened"}
    assert gw.create_count == 2
    assert [e.get("reason") for e in log if e["event"] == "call.ended"] == [None]


@pytest.mark.parametrize("status,kind", [(500, "server_error"), (503, "unavailable")])
def test_a_status_check_that_fails_with_a_server_error_keeps_the_held_call(desk_active, gw, status, kind):
    gw.fail_next(kind, status, "boom")
    assert desk_active.call_user("cp", OPENING) == IN_PROGRESS
    assert gw.create_count == 1


def test_409_maps_to_call_in_progress_detail(desk, gw):
    gw.fail_next("call_in_progress", 409, "another call is in progress")
    assert desk.call_user("cp", OPENING) == {"call": "failed", "detail": "another call is in progress"}
    assert desk.call_user("cp", OPENING)["call"] == "ringing"  # nothing was kept from the refused call


def test_voice_unavailable_is_plain(desk, gw):
    gw.fail_next("voice_unavailable", 503, "a voice dependency is down")
    assert desk.call_user("cp", OPENING) == {
        "call": "failed", "detail": "the voice service is not ready; try again in a minute"}


def test_other_create_refusals_keep_the_server_text(desk, gw):
    gw.fail_next("unauthorized", 401, "Bad key.")
    assert desk.call_user("cp", OPENING) == {"call": "failed", "detail": "unauthorized: Bad key."}


@pytest.mark.parametrize("reason", ["", "   "])
def test_an_empty_reason_is_no_reason(desk, gw, reason):
    assert desk.call_user("cp", OPENING, reason=reason)["call"] == "ringing"
    assert gw.created["reason"] is None


def test_server_down_mid_call(desk_active, gw, clock):
    start = clock.now
    gw.fail_next("unreachable", 0, "the voice server is not running at http://x")
    assert desk_active.listen(30) == {"call": "failed", "detail": "the voice server is not running at http://x"}
    assert clock.now == start
    gw.hear(1, "back", "en")
    assert desk_active.listen(30)["heard"] == "back"


# --- hanging up and closing ------------------------------------------------------------------------------------------

def test_hang_up_speaks_the_farewell_then_ends(desk_active, gw):
    assert desk_active.hang_up("Bye.") == {"call": "ended"}
    assert gw.said[-1] == "Bye." and gw.ended == [ID]
    assert desk_active.listen(0) == NO_CALL


def test_hang_up_while_ringing_ends_the_call(desk, gw):
    desk.call_user("cp", OPENING)
    assert desk.hang_up("Bye.") == {"call": "ended"}
    assert gw.said == [] and gw.ended == [ID]
    assert desk.listen(0) == NO_CALL


def test_hang_up_ignores_server_errors(desk_active, gw):
    gw.fail_next("unreachable")
    assert desk_active.hang_up("Bye.") == {"call": "ended"}
    assert desk_active.listen(0) == NO_CALL


def test_hang_up_without_a_call_is_fine(desk, gw):
    assert desk.hang_up() == {"call": "ended"}
    assert gw.ended == []


def test_close_ends_a_live_call(desk_active, gw):
    desk_active.close()
    assert gw.ended == [ID]
    desk_active.close()
    assert gw.ended == [ID]  # once


def test_close_says_the_session_closed_and_hang_up_does_not(desk_active, gw):
    # close() runs when the agent session ends or the client is stopped: the page then reads "The agent's session closed"
    desk_active.close()
    assert gw.end_reasons == ["agent_gone"]


def test_hang_up_ends_with_the_default_reason(desk_active, gw):
    desk_active.hang_up()
    assert gw.end_reasons == [None]


def test_close_swallows_server_errors(desk_active, gw):
    gw.fail_next("unreachable")
    desk_active.close()
    assert gw.ended == []


def test_close_during_a_wait_ends_the_call_and_the_wait(desk_active, gw, clock):
    gw.on_wait = desk_active.close
    start = clock.now
    assert desk_active.listen(60)["call"] == "ended"
    assert clock.now - start <= POLL_S and gw.ended == [ID]


# --- cancelling ------------------------------------------------------------------------------------------------------

def test_cancel_makes_a_wait_return_early(desk_active, gw, clock):
    gw.on_wait = desk_active.cancel
    start = clock.now
    assert desk_active.listen(60) == dict(SILENCE, cancelled=True)
    assert clock.now - start <= POLL_S and gw.ended == []
    gw.on_wait = None
    gw.hear(1, "ok", "en")
    assert desk_active.listen(10)["heard"] == "ok"  # the call stays


def test_cancel_mid_listen_tells_the_server_the_agent_is_paused_once(desk_active, gw):
    gw.on_wait = desk_active.cancel
    assert desk_active.listen(60)["cancelled"] is True
    assert gw.paused_seen.wait(5)
    assert gw.paused_calls == [ID]


def test_cancel_mid_say_tells_the_server_too(desk_active, gw):
    gw.on_wait = desk_active.cancel
    assert desk_active.say("Is the gate green?", listen_s=30)["cancelled"] is True
    assert gw.paused_seen.wait(5)


def test_cancel_outside_a_wait_sends_nothing(desk_active, gw):
    desk_active.cancel()
    assert not gw.paused_seen.wait(0.2)


def test_a_slow_paused_notice_does_not_delay_the_cancelled_result(desk_active, gw):
    gw.paused_gate = threading.Event()
    gw.on_wait = desk_active.cancel
    try:
        start = time.monotonic()
        assert desk_active.listen(60)["cancelled"] is True
        assert time.monotonic() - start < 2
    finally:
        gw.paused_gate.set()


def test_a_failing_paused_notice_never_raises(desk_active, gw):
    gw.paused_error = ServerError(None, "unreachable", "down")
    gw.on_wait = desk_active.cancel
    assert desk_active.listen(60)["cancelled"] is True
    assert gw.paused_seen.wait(5)
    desk_active.close()


def test_cancel_while_ringing_tells_the_server(desk, gw, clock):
    desk.call_user("cp", OPENING)
    gw.paused_gate = threading.Event()  # the server answers the notice only after the wait has returned
    gw.on_wait = desk.cancel
    assert desk.listen(60) == {"call": "ringing", "seconds_left": 120 - POLL_S, "cancelled": True, "call_id": ID}
    assert gw.paused_seen.wait(5) and gw.paused_calls == [gw.call_id]
    assert gw.ended == [] and clock.now <= POLL_S and gw.said == []  # the desk never ends the call itself
    gw.paused_gate.set()


def test_after_a_withdrawn_ring_the_next_listen_reports_agent_stopped(desk, gw, clock):
    desk.call_user("cp", OPENING)
    gw.paused_gate = threading.Event()
    gw.on_wait = desk.cancel
    desk.listen(60)
    assert gw.paused_seen.wait(5)
    gw.on_wait = None
    gw.paused_gate.set()
    gw.end_after(0, "agent_stopped")  # what the server does with the notice
    assert desk.listen(5) == {"call": "ended", "heard": None, "reason": "agent_stopped"}
    assert gw.ended == []


def test_results_of_a_live_call_carry_its_id(desk, gw, clock):
    assert desk.call_user("cp", OPENING)["call_id"] == gw.call_id
    assert desk.listen(0)["call_id"] == gw.call_id  # still ringing
    gw.answer_after(1)
    assert desk.listen(30)["call_id"] == gw.call_id
    assert desk.say("Hi.", listen_s=0)["call_id"] == gw.call_id
    assert desk.listen(0)["call_id"] == gw.call_id


def test_ended_and_failed_results_carry_no_call_id(desk, gw, clock):
    gw.fail_next("call_in_progress", 409, "x")
    assert "call_id" not in desk.call_user("cp", OPENING)
    assert desk.call_user("cp", OPENING)["call_id"] == gw.call_id
    gw.answer_after(1)
    gw.end_after(2, "user_hangup")
    r = desk.listen(30)
    assert r["call"] == "ended" and "call_id" not in r
    assert "call_id" not in desk.listen(0)  # no call at all


def test_heard_words_are_acknowledged_and_cancelled_ones_are_not(desk_active, gw):
    gw.hear(1, "one", "en")
    gw.hear(2, "two", "en")
    assert desk_active.listen(10)["heard"] == "one two"
    assert gw.acks == [(gw.call_id, 2)]
    gw.hear(3, "three", "en")
    gw.on_wait = desk_active.cancel
    gw.next_dropped = 0
    assert desk_active.listen(10)["heard"] is None
    assert gw.acks == [(gw.call_id, 2)]  # the cancelled words stay on the server


def test_a_failing_ack_never_breaks_the_result(desk_active, gw):
    gw.ack_error = ServerError(None, "timeout", "slow")
    gw.hear(1, "one", "en")
    assert desk_active.listen(10)["heard"] == "one"


def test_cancel_outside_a_wait_is_forgotten(desk_active, clock):
    desk_active.cancel()
    start = clock.now
    assert desk_active.listen(20) == SILENCE
    assert clock.now - start == 20


# --- arguments -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kwargs", [{"caller": ""}, {"caller": "x" * 81}, {"opening": ""}, {"opening": "x" * 301},
                                    {"reason": "x" * 201}, {"ring_timeout_s": 9}, {"ring_timeout_s": 301},
                                    {"ring_timeout_s": "300"}, {"ring_timeout_s": True}, {"caller": 7}])
def test_bad_call_arguments(desk, gw, kwargs):
    with pytest.raises(ToolInputError):
        desk.call_user(**{"caller": "cp", "opening": OPENING, **kwargs})
    assert gw.create_count == 0


def test_caller_may_fill_the_label_to_80_characters(desk, gw):
    assert desk.call_user("x" * 80, OPENING, ring_timeout_s=10)["call"] == "ringing"
    assert len(gw.created["caller"]) == 80 and gw.created["ring_timeout_s"] == 10


@pytest.mark.parametrize("call", [lambda d: d.say(""), lambda d: d.say("x" * 1001), lambda d: d.say("hi", listen_s=91),
                                  lambda d: d.listen(-1), lambda d: d.listen("30"), lambda d: d.say("hi", listen_s=True),
                                  lambda d: d.hang_up(7)])
def test_bad_say_and_listen_arguments(desk_active, gw, call):
    said, listened = list(gw.said), list(gw.listen_calls)
    with pytest.raises(ToolInputError):
        call(desk_active)
    assert gw.said == said and gw.listen_calls == listened and gw.ended == []


@pytest.mark.parametrize("call,name", [
    (lambda d: d.call_user("cp", "... ?!"), "opening"),
    (lambda d: d.say("?!"), "text"),
    (lambda d: d.hang_up("— …"), "farewell"),
])
def test_text_with_no_letter_or_digit_is_refused(desk_active, gw, call, name):
    said = list(gw.said)
    with pytest.raises(ToolInputError) as e:
        call(desk_active)
    assert str(e.value) == f"{name} must contain at least one letter or digit"
    assert gw.said == said and gw.ended == [] and gw.create_count == 1


def test_a_blank_farewell_is_no_farewell(desk_active, gw):
    said = list(gw.said)
    assert desk_active.hang_up("   ") == {"call": "ended"}
    assert gw.said == said and gw.ended == [ID]


def test_non_ascii_text_passes_unchanged(desk_active, gw):
    _reply_after_say(gw, 1, "čekaj, ne još")
    assert desk_active.say("Đorđe je tu, šta kažeš?")["heard"] == "čekaj, ne još"
    assert gw.said[-1] == "Đorđe je tu, šta kažeš?"


# --- a server that answers at once --------------------------------------------------------------------------------

class _Instant(ScriptedServer):
    """Answers every long poll at once, as a server that does not hold it would."""

    def _wait(self, seconds, changed):
        self._apply()


def test_a_server_that_answers_at_once_is_not_hammered(clock):
    gw = _Instant(clock, call_id=ID, join_url=JOIN_URL)
    desk = CallDesk(gw, clock=clock, pause=clock.advance)
    desk.call_user("cp", OPENING)
    gw.answer_after(0)
    desk.listen(0)
    start, n = clock.now, len(gw.listen_calls)
    assert desk.listen(30)["heard"] is None
    assert len(gw.listen_calls) - n <= 31 and clock.now - start == 30


def test_the_default_pause_waits_on_the_cancel(clock):
    gw = _Instant(clock, call_id=ID, join_url=JOIN_URL)
    desk = CallDesk(gw)  # the real clock and the real pause: listen(3) lasts about 3 s unless cancelled
    desk.call_user("cp", OPENING)
    gw.answer_after(0)
    assert desk.listen(0)["call"] == "active"
    n = len(gw.listen_calls)
    timer = threading.Timer(0.1, desk.cancel)
    timer.start()
    try:
        t0 = time.monotonic()
        assert desk.listen(3) == dict(SILENCE, cancelled=True)
        assert time.monotonic() - t0 < 0.9 and len(gw.listen_calls) - n <= 2
    finally:
        timer.cancel()
        timer.join(5)


# --- logging ---------------------------------------------------------------------------------------------------------

def test_nothing_spoken_or_heard_is_logged(desk, gw, log):
    desk.call_user("customs-session", OPENING, reason="Gate is green on 1938")
    gw.answer_after(5)
    gw.hear(1, "da, slušam", "sr")
    desk.listen(30)
    desk.say("Thank you, that settles it.", listen_s=0)
    desk.hang_up("Goodbye for now.")
    text = json.dumps(log, ensure_ascii=False)
    for secret in (OPENING, "da, slušam", "customs-session", "Gate is green", JOIN_URL, OPEN_URL, "Thank you", "Goodbye"):
        assert secret not in text
    events = [e["event"] for e in log]
    assert events == ["call.created", "call.answered", "say.done", "listen.heard", "say.done", "say.done", "call.ended"]
    assert all(e["call_id"] == ID for e in log)
    assert log[1]["waited_ms"] == 5000 and log[3]["items"] == 1 and log[3]["chars"] == len("da, slušam")
    assert log[2]["chars"] == len(OPENING) and log[2]["first_audio_ms"] == 120


def test_a_broken_log_never_breaks_a_tool_call(gw, clock):
    def broken(entry):
        raise OSError("stderr is gone")

    desk = CallDesk(gw, opener=lambda url: True, clock=clock, log=broken, pause=clock.advance)
    assert desk.call_user("cp", OPENING) == {"call": "ringing", "call_id": ID, "seconds_left": 120, "page": "opened"}
    gw.answer_after(0)
    gw.hear(1, "ok", "en")
    assert desk.listen(10)["heard"] == "ok"
    assert desk.hang_up("Bye.") == {"call": "ended"} and gw.ended == [ID]


def test_server_errors_are_logged_without_their_message(desk, gw, log):
    gw.fail_next("call_in_progress", 409, "another call is in progress")
    desk.call_user("cp", OPENING)
    assert [e for e in log if e["event"] == "server.error"] == [
        {"level": "warning", "event": "server.error", "kind": "call_in_progress", "status": 409}]
    assert "in progress" not in json.dumps(log)


# --- opening the page ------------------------------------------------------------------------------------------------

def test_call_user_opens_open_url_not_join_url(desk, opened):
    assert desk.call_user("cp", OPENING)["page"] == "opened"
    assert opened.urls == [OPEN_URL]
    assert JOIN_URL not in opened.urls


def test_join_url_only_when_not_opened(desk, gw, opened):
    opened.result = False
    r = desk.call_user("cp", OPENING)
    assert r == {"call": "ringing", "call_id": ID, "seconds_left": 120, "page": "not_opened", "join_url": JOIN_URL}
    assert "join_url" not in desk.listen(0)  # a later answer does not repeat the link


def test_an_opener_that_raises_counts_as_not_opened(gw, clock):
    def broken(url):
        raise OSError("no browser")

    desk = CallDesk(gw, opener=broken, clock=clock, pause=clock.advance)
    r = desk.call_user("cp", OPENING)
    assert r["page"] == "not_opened" and r["join_url"] == JOIN_URL


# --- heartbeat -------------------------------------------------------------------------------------------------------

def test_heartbeat_runs_while_live_and_stops_on_end(desk, gw, beats):
    desk.call_user("cp", OPENING)
    assert beats.events == [("start", ID)]
    gw.answer_after(0)
    desk.listen(0)
    assert beats.events == [("start", ID)]  # the answer does not restart it
    gw.end_after(5, "user_left")
    assert desk.listen(30)["call"] == "ended"
    assert beats.events == [("start", ID), ("stop",)]


def test_heartbeat_stops_on_hang_up_and_on_close(desk, gw, beats):
    desk.call_user("cp", OPENING)
    desk.hang_up()
    assert beats.events == [("start", ID), ("stop",)]
    gw.reset()
    desk.call_user("cp", OPENING)
    desk.close()
    assert beats.events[-1] == ("stop",) and beats.events.count(("start", ID)) == 2


def test_no_heartbeat_for_a_call_that_was_never_created(desk, gw, beats):
    gw.fail_next("call_in_progress", 409, "another call is in progress")
    desk.call_user("cp", OPENING)
    assert beats.events == []


def test_close_gives_the_hang_up_a_few_seconds(desk_active, gw):
    desk_active.close()
    assert gw.end_timeouts == [3]


# --- a say the server could not speak --------------------------------------------------------------------------------

def test_say_error_status_reported(desk_active, gw):
    gw.say_status = "error"
    assert desk_active.say("Hello again.") == {"heard": None, "interrupted": False, "call": "active", "call_id": ID,
                                               "detail": "speaking failed"}
    gw.say_status = "spoken"
    gw.hear(1, "ok", "en")
    assert desk_active.listen(10)["heard"] == "ok"  # the call goes on


def test_a_queued_say_counts_as_spoken(desk_active, gw):
    gw.say_status = "queued"
    assert desk_active.say("Hello again.", listen_s=0) == SAID


# --- Escape ----------------------------------------------------------------------------------------------------------

def test_escape_keeps_call_and_queue(desk_active, gw):
    def cancel_then_hear():  # Escape lands while the poll is in flight, and the user speaks before it returns
        desk_active.cancel()
        gw.hear(1, "words said after Escape", "en")

    gw.on_wait = cancel_then_hear
    r = desk_active.listen(60)
    assert r["cancelled"] is True and r["heard"] is None  # the cancelled request carries no words
    assert gw.ended == []
    gw.on_wait = None
    assert desk_active.listen(30) == {"call": "active", "call_id": ID, "heard": "words said after Escape", "language": "en",
                                      "interrupted": False, "stt_ms": 200}


def test_hang_up_keeps_heartbeat_and_call_through_the_farewell(desk_active, gw, beats):
    seen = {}
    real_say = gw.say

    def say(call_id, text, timeout_s=None):
        seen["events"] = list(beats.events)
        seen["held"] = desk_active._call
        return real_say(call_id, text, timeout_s)

    gw.say = say
    assert desk_active.hang_up("Bye.") == {"call": "ended"}
    assert seen["events"] == [("start", ID)] and seen["held"] == ID  # still beating, still closable
    assert beats.events == [("start", ID), ("stop",)] and gw.ended == [ID]


def test_a_spoken_say_has_no_played_text(desk_active, gw):
    assert desk_active.say("Hello.", listen_s=0) == SAID


def test_an_interrupted_say_without_spoken_text_or_timing_leaves_them_out(desk_active, gw, monkeypatch):
    monkeypatch.setattr(gw, "say", lambda call_id, text, timeout_s=None: {"status": "interrupted"})
    assert desk_active.say("Hello.", listen_s=0) == dict(SILENCE, interrupted=True)


def test_an_utterance_without_stt_time_has_no_stt_ms(desk_active, gw):
    gw.hear(1, "ok", "en")
    gw._heard[0].pop("stt_ms")
    assert "stt_ms" not in desk_active.listen(10)


def test_words_over_speech_come_apart_from_heard(desk_active, gw):
    gw.hear(1, "wait", "en", over_speech=True)
    gw.hear(2, "use the other one", "en")
    r = desk_active.listen(10)
    assert r["heard"] == "use the other one" and r["heard_over_speech"] == "wait"


def test_only_words_over_speech_leave_heard_none(desk_active, gw):
    gw.hear(1, "x", "en", over_speech=True)
    r = desk_active.listen(10)
    assert r["heard"] is None and r["heard_over_speech"] == "x" and r["call"] == "active"
    assert desk_active._seq == 1 and gw.acks[-1][1] == 1


def test_no_overlap_leaves_the_result_as_before(desk_active, gw):
    gw.hear(1, "ok", "en")
    assert "heard_over_speech" not in desk_active.listen(10)


def test_a_non_bool_over_speech_counts_as_false(desk_active, gw):
    gw.hear(1, "ok", "en", over_speech="yes")
    r = desk_active.listen(10)
    assert r["heard"] == "ok" and "heard_over_speech" not in r


def test_ended_result_carries_words_over_speech(desk_active, gw):
    gw.hear(1, LAST_WORDS, "en", over_speech=True)
    gw.end_after(0, "user_left")
    r = desk_active.say("Running it now.")
    assert r["call"] == "ended" and r["heard"] is None and r["heard_over_speech"] == LAST_WORDS


def test_an_interrupted_opening_reports_what_was_played(desk, gw):
    gw.say_status = "interrupted"
    desk.call_user("cp", OPENING)
    gw.answer_after(0)
    gw.hear(1, "wait", "en")
    r = desk.listen(30)
    assert r["interrupted"] is True and r["played"] == OPENING and "first_audio_ms" not in r


# --- the reply language ----------------------------------------------------------------------------------------------

def test_say_passes_language_when_given(desk_active, gw):
    desk_active.say("Ciao.", listen_s=0, language="it")
    assert gw.said_languages[-1] == "it"


def test_say_omits_language_when_not_given(desk_active, gw):
    desk_active.say("Hello.", listen_s=0)
    assert gw.said_languages[-1] is None


def test_results_carry_reply_language(desk_active, gw):
    gw.reply_language = "it"
    _reply_after_say(gw, 1, "buongiorno")
    r = desk_active.say("Ciao.", listen_s=5)
    assert r["reply_language"] == "it" and r["heard"] == "buongiorno"
    assert desk_active.listen(0)["reply_language"] == "it"


def test_results_have_no_reply_language_when_the_server_gave_none(desk_active):
    assert "reply_language" not in desk_active.say("Hello.", listen_s=0)


def test_opening_without_language_is_spoken_as_english(desk, gw):
    desk.call_user("cp", "Hello, it is me.")
    gw.answer_after(0)
    desk.listen(0)
    assert gw.said_languages == ["en"]


@pytest.mark.parametrize("language", [None, "de"])
def test_a_refused_opening_language_is_spoken_again_without_one(desk, gw, language):
    gw.refused_languages = {"en", "de"}
    desk.call_user("cp", "Hallo.", **({"language": language} if language else {}))
    gw.answer_after(0)
    gw.hear(1, "ciao", "it")
    r = desk.listen(30)
    assert r["call"] == "active" and r["heard"] == "ciao"
    assert gw.said == ["Hallo."] and gw.said_languages == [None]
    assert desk.say("Ciao.", listen_s=0)["call"] == "active"  # the opening is not kept: later says are not tripped


def test_say_without_language_sends_the_last_reported_reply_language(desk_active, gw):
    gw.reply_language = "it"
    gw.hear(1, "buongiorno", "it")
    desk_active.listen(5)
    gw.reply_language = "en"  # the server moved on; the agent was told it
    desk_active.say("Ciao.", listen_s=0)
    assert gw.said_languages[-1] == "it"
    desk_active.say("Hello.", listen_s=0, language="en")
    assert gw.said_languages[-1] == "en"


def test_a_say_before_any_reply_language_sends_none(desk_active, gw):
    desk_active.say("Hello.", listen_s=0)
    assert gw.said_languages[-1] is None


def test_the_farewell_uses_the_last_reported_reply_language(desk_active, gw):
    gw.reply_language = "it"
    gw.hear(1, "ciao", "it")
    desk_active.listen(5)
    desk_active.hang_up("Arrivederci.")
    assert gw.said_languages[-1] == "it"


def test_reply_language_is_reset_between_calls(desk, gw):
    gw.reply_language = "it"
    desk.call_user("cp", "Ciao.")
    gw.answer_after(0)
    gw.hear(1, "ciao", "it")
    assert desk.listen(5)["reply_language"] == "it"
    desk.hang_up()
    gw.reply_language = None
    desk.call_user("cp", "Hello.")
    gw.answer_after(0)
    desk.listen(0)
    desk.say("Hello again.", listen_s=0)
    assert gw.said_languages[-1] is None


def test_an_ended_result_carries_reply_language(desk_active, gw):
    gw.reply_language = "it"
    gw.hear(1, "ciao", "it")
    desk_active.listen(5)
    gw.end_after(0, "user_left")
    r = desk_active.say("Running it now.")
    assert r["call"] == "ended" and r["reply_language"] == "it"


def test_opening_spoken_with_call_user_language(desk, gw):
    desk.call_user("cp", "Ciao, sono io.", language="it")
    gw.answer_after(0)
    desk.listen(0)
    assert gw.said == ["Ciao, sono io."] and gw.said_languages == ["it"]


def test_unspeakable_language_error_is_plain(desk_active, gw):
    gw.refused_languages = {"sr"}
    assert desk_active.say("Zdravo.", listen_s=0, language="sr") == {"call": "failed", "detail": "language: one of it, en"}


@pytest.mark.parametrize("good", ["it", "pt-BR", "zh-Hans", "es-419", "zh_Hans"])
def test_a_wide_language_tag_is_accepted(desk_active, good):
    assert desk_active.say("Ciao.", listen_s=0, language=good)["call"] == "active"


@pytest.mark.parametrize("bad", ["italian", "i", "it-", "it-x", 5])
def test_a_malformed_language_is_refused(desk_active, bad):
    with pytest.raises(ToolInputError, match="language"):
        desk_active.say("Ciao.", language=bad)


# --- words said while the agent prepared its say ------------------------------------------------------------------


def _reply_after_say(gw, seq, text, over_speech=False):
    """The next say is followed by an utterance, as a user answering it would be."""
    real_say = gw.say

    def say_then_reply(*args, **kwargs):
        out = real_say(*args, **kwargs)
        gw.hear(seq, text, "en", over_speech=over_speech)
        return out

    gw.say = say_then_reply


def test_words_said_while_preparing_come_back_as_over_speech(desk_active, gw):
    gw.hear(1, "and the second file too", "en")  # said after the agent's last listen, before its say
    _reply_after_say(gw, 2, "yes do it")
    r = desk_active.say("I'll fix the first file.")
    assert r["heard"] == "yes do it" and r["heard_over_speech"] == "and the second file too"
    assert desk_active._seq == 2


def test_words_said_while_preparing_alone_leave_heard_none(desk_active, gw):
    gw.hear(1, "one more thing", "en")
    r = desk_active.say("Done.", listen_s=0)
    assert r["heard"] is None and r["heard_over_speech"] == "one more thing" and r["call"] == "active"
    assert gw.acks[-1][1] == 1


def test_words_said_while_preparing_join_words_over_speech(desk_active, gw):
    gw.hear(1, "wait", "en")
    _reply_after_say(gw, 2, "no the other one", over_speech=True)
    r = desk_active.say("Running the tests now.")
    assert r["heard"] is None and r["heard_over_speech"] == "wait no the other one"


def test_no_words_while_preparing_leave_the_say_result_as_before(desk_active, gw):
    r = desk_active.say("Done.", listen_s=0)
    assert "heard_over_speech" not in r and gw.said[-1] == "Done."


def test_words_while_preparing_do_not_change_the_say_language(desk_active, gw):
    desk_active._reply_language = "en"
    gw.reply_language = "it"  # the server already switched on the early words
    gw.hear(1, "come stai oggi amico mio", "it")
    desk_active.say("Fine, thanks.", listen_s=0)
    assert gw.said_languages[-1] == "en"  # the text was written for English


def test_words_before_a_say_the_call_ended_on_stay_plain_words(desk_active, gw):
    gw.hear(1, "one more thing", "en")
    gw.end_after(0, "user_left")
    r = desk_active.say("Done.")
    assert r["call"] == "ended" and r["heard"] == "one more thing" and "heard_over_speech" not in r  # never spoken


# --- the background listen (MCP tasks) and the say that does not block ------------------------------------------------

def _background(desk):
    desk.background_mode = True
    return desk


def test_background_listen_returns_on_words_without_moving_the_cursor_until_commit(desk_active, gw):
    desk = _background(desk_active)
    gw.hear(1, "hello there", "en")
    result, commit = desk.listen_background(threading.Event())
    assert result == {"call": "active", "call_id": ID, "heard": "hello there", "language": "en", "interrupted": False,
                      "stt_ms": 200}
    assert desk._seq == 0 and gw.acks == []  # taken, not received: the host has not fetched the result yet
    commit()
    assert desk._seq == 1
    assert gw.ack_seen.wait(5) and gw.acks == [(ID, 1)]


def test_background_listen_ends_with_the_call(desk_active, gw):
    desk = _background(desk_active)
    gw.end_after(500, "user_hangup")
    result, commit = desk.listen_background(threading.Event())
    assert result == {"call": "ended", "heard": None, "reason": "user_hangup"} and commit is None
    gw.reset()
    assert desk.call_user("cp", OPENING)["call"] == "ringing"  # the desk is free again


def test_hang_up_ends_a_background_listen_promptly(desk_active, gw, clock):
    desk = _background(desk_active)
    gw.on_wait = desk.hang_up
    start = clock.now
    result, commit = desk.listen_background(threading.Event())
    assert result == {"call": "ended", "heard": None, "reason": "hangup"} and commit is None
    assert clock.now - start <= POLL_S and gw.ended == [ID]


def test_hang_up_ends_a_background_listen_even_when_the_server_missed_it(desk_active, gw, clock):
    desk = _background(desk_active)

    def hang_up_unheard():
        gw.on_wait = None
        gw.fail_next("unreachable")  # the end request is lost: the server still thinks the call is live
        desk.hang_up()

    gw.on_wait = hang_up_unheard
    start = clock.now
    result, commit = desk.listen_background(threading.Event())
    assert result == {"call": "ended", "heard": None, "reason": "hangup"} and commit is None
    assert clock.now - start <= POLL_S and len(gw.listen_calls) == 2  # the poll in flight, then nothing more


class _Live(ScriptedServer):
    """A ScriptedServer whose long polls wait in real time (at most a few seconds), for tests with real threads."""

    def _wait(self, seconds, changed):
        until = time.monotonic() + min(seconds, 5)
        while time.monotonic() < until:
            self._apply()
            if changed():
                return
            time.sleep(0.01)


def test_hang_up_from_another_thread_ends_a_background_listen_at_once(clock):
    gw = _Live(clock, call_id=ID, join_url=JOIN_URL)
    desk = _background(CallDesk(gw))
    desk.call_user("cp", "Hello.")
    gw.answer_after(0)
    assert desk.listen(0)["call"] == "active"
    out = []
    thread = threading.Thread(target=lambda: out.append(desk.listen_background(threading.Event())))
    thread.start()
    time.sleep(0.2)
    start = time.monotonic()
    assert desk.hang_up() == {"call": "ended"}
    thread.join(5)
    assert not thread.is_alive() and time.monotonic() - start < 2
    assert out == [({"call": "ended", "heard": None, "reason": "hangup"}, None)]


def test_words_heard_during_the_hang_up_farewell_end_a_background_listen_as_ended(clock):
    gw = _Live(clock, call_id=ID, join_url=JOIN_URL)
    desk = _background(CallDesk(gw))
    desk.call_user("cp", "Hello.")
    gw.answer_after(0)
    assert desk.listen(0)["call"] == "active"
    out = []
    thread = threading.Thread(target=lambda: out.append(desk.listen_background(threading.Event())))
    thread.start()
    time.sleep(0.2)
    real_say = gw.say

    def farewell_answered(call_id, text, *args, **kwargs):
        gw.hear(1, "bye", "en")  # the user says goodbye over the farewell
        time.sleep(0.3)  # the background poll returns the words while the farewell is still spoken
        return real_say(call_id, text, *args, **kwargs)

    gw.say = farewell_answered
    assert desk.hang_up("Bye for now.") == {"call": "ended"}
    thread.join(5)
    assert not thread.is_alive()
    assert out == [({"call": "ended", "heard": None, "reason": "hangup"}, None)]


def test_close_ends_a_background_listen(desk_active, gw, clock):
    desk = _background(desk_active)
    gw.on_wait = desk.close
    start = clock.now
    result, commit = desk.listen_background(threading.Event())
    assert result["call"] == "ended" and commit is None and clock.now - start <= POLL_S


def test_uncommitted_words_reach_the_next_listen(desk_active, gw):
    desk = _background(desk_active)
    gw.hear(1, "are you there", "en")
    first, _commit = desk.listen_background(threading.Event())  # the host never fetches it (exit, /clear)
    assert first["heard"] == "are you there"
    second, commit = desk.listen_background(threading.Event())
    assert second["heard"] == "are you there" and gw.acks == []
    commit()
    assert desk._seq == 1


def test_uncommitted_words_reach_a_plain_listen_too(desk_active, gw):
    desk = _background(desk_active)
    gw.hear(1, "are you there", "en")
    assert desk.listen_background(threading.Event())[0]["heard"] == "are you there"
    assert desk.listen(5)["heard"] == "are you there"  # a listen run without a task takes them over
    assert desk._seq == 1


def test_background_listen_never_returns_silence(desk_active, gw, clock):
    desk = _background(desk_active)
    start = clock.now
    gw.hear_after(400, 1, "finally", "en")
    result, commit = desk.listen_background(threading.Event())
    assert result["heard"] == "finally" and commit is not None
    assert clock.now - start >= 400 and len(gw.listen_calls) > 30


def test_background_listen_answers_the_ring_and_speaks_the_opening(desk, gw, clock):
    _background(desk)
    desk.call_user("cp", OPENING, ring_timeout_s=300)
    gw.answer_after(RING_WAIT_S + 50)  # longer than one plain listen waits for the answer
    gw.hear_after(RING_WAIT_S + 60, 1, "da, slušam", "sr")
    result, commit = desk.listen_background(threading.Event())
    assert result == {"call": "active", "call_id": ID, "heard": "da, slušam", "language": "sr", "interrupted": False,
                      "stt_ms": 200}
    assert gw.said == [OPENING] and commit is not None


def test_background_listen_reports_a_ring_that_ends(desk, gw):
    _background(desk)
    desk.call_user("cp", OPENING, ring_timeout_s=200)
    assert desk.listen_background(threading.Event()) == ({"call": "no_answer"}, None)


def test_every_background_poll_carries_the_flag_and_the_first_also_the_first_poll_mark(desk_active, gw):
    desk = _background(desk_active)
    n = len(gw.listen_calls)
    gw.hear_after(2 * POLL_S + 1, 1, "ok", "en")
    desk.listen_background(threading.Event())
    assert gw.listen_backgrounds[n:] == [True, True, True]
    assert gw.listen_fresh[n:] == [True, False, False]  # the first poll is the agent acting
    assert all(after == 0 for after, _wait in gw.listen_calls[n:])  # the cursor stays until commit


def test_say_in_background_mode_does_not_wait_or_take_words(desk_active, gw, clock):
    desk = _background(desk_active)
    seen = {}

    def say_while_listening():
        gw.on_wait = None
        gw.hear(1, "words for the listener", "en")
        n, t = len(gw.listen_calls), clock.now
        seen["say"] = desk.say("Working on it.", listen_s=30)
        seen["listens"], seen["waited"] = len(gw.listen_calls) - n, clock.now - t

    gw.on_wait = say_while_listening
    result, commit = desk.listen_background(threading.Event())
    assert seen == {"say": SAID, "listens": 0, "waited": 0}
    assert gw.said[-1] == "Working on it."
    assert result["heard"] == "words for the listener" and commit is not None


def test_say_in_background_mode_without_a_listener_returns_at_once(desk_active, gw, clock):
    desk = _background(desk_active)
    gw.hear(1, "one more thing", "en")  # said while the agent prepared its say
    start = clock.now
    r = desk.say("Done.", listen_s=30)
    assert r["heard"] is None and r["heard_over_speech"] == "one more thing" and clock.now == start
    assert all(wait == 0 for _after, wait in gw.listen_calls[-2:]) and desk._seq == 1
    gw.hear(2, "a reply for the next listen", "en")
    assert desk.listen_background(threading.Event())[0]["heard"] == "a reply for the next listen"


def test_say_does_not_take_words_of_a_result_not_yet_fetched(desk_active, gw):
    desk = _background(desk_active)
    gw.hear(1, "keep these for the task", "en")
    _result, commit = desk.listen_background(threading.Event())
    n = len(gw.listen_calls)
    r = desk.say("Right.", listen_s=0)
    assert "heard_over_speech" not in r and len(gw.listen_calls) == n
    commit()
    assert desk._seq == 1


def test_cancel_event_ends_the_background_listen_without_commit(desk_active, gw, clock):
    desk = _background(desk_active)
    cancel = threading.Event()

    def stop_the_task():
        gw.on_wait = None
        gw.hear(1, "late words", "en")
        cancel.set()

    gw.on_wait = stop_the_task
    start = clock.now
    result, commit = desk.listen_background(cancel)
    assert commit is None and result["heard"] is None and clock.now - start <= POLL_S
    assert desk._seq == 0 and gw.acks == []
    assert desk.listen_background(threading.Event())[0]["heard"] == "late words"  # left for the next listen


def test_a_listen_that_replaces_one_still_in_its_poll_owns_the_words(desk_active, gw):
    desk = _background(desk_active)
    old_cancel, new = threading.Event(), {}

    def replaced_during_the_poll():  # the host left the old task behind; a new listen replaces it
        gw.on_wait = None
        old_cancel.set()
        gw.hear(1, "for the new listen", "en")
        new["out"] = desk.listen_background(threading.Event())

    gw.on_wait = replaced_during_the_poll
    old_result, old_commit = desk.listen_background(old_cancel)
    new_result, new_commit = new["out"]
    assert old_commit is None and old_result["heard"] is None
    assert new_result["heard"] == "for the new listen" and new_commit is not None
    assert desk.say("Right.", listen_s=0).get("heard_over_speech") is None  # still the new listen's to deliver
    new_commit()
    assert desk._seq == 1 and gw.ack_seen.wait(5) and gw.acks == [(ID, 1)]


def test_a_stale_commit_after_the_next_call_moves_nothing(desk_active, gw):
    desk = _background(desk_active)
    gw.hear(5, "old call", "en")
    _result, commit = desk.listen_background(threading.Event())
    desk.hang_up()
    gw.reset()
    gw.call_id = "B" * 22  # a server never gives two calls one id
    desk.call_user("cp", OPENING)
    commit()
    assert desk._seq == 0 and not gw.ack_seen.wait(0.2)


def test_hang_up_while_ringing_ends_a_background_listen(desk, gw, clock):
    _background(desk)
    desk.call_user("cp", OPENING)
    gw.on_wait = desk.hang_up
    result, commit = desk.listen_background(threading.Event())
    assert result == {"call": "ended", "heard": None, "reason": "hangup"} and commit is None
    assert clock.now <= POLL_S and gw.said == []


def test_the_opening_is_spoken_once_when_a_say_finds_the_call_answered_too(desk, gw):
    _background(desk)
    desk.call_user("cp", OPENING)
    gw.answer_after(1)
    real_say, other = gw.say, []

    def say(call_id, text, *args, **kwargs):
        if text == OPENING and not other:  # while the listen speaks the opening, a say arrives on another thread
            other.append(threading.Thread(target=lambda: desk.say("Hi.")))
            other[0].start()
            other[0].join(0.3)
        return real_say(call_id, text, *args, **kwargs)

    gw.say = say
    gw.hear_after(5, 1, "yes", "en")
    result, _commit = desk.listen_background(threading.Event())
    other[0].join(5)
    assert gw.said == [OPENING, "Hi."] and result["heard"] == "yes"


# --- changing a speech setting ---------------------------------------------------------------------------------------

def test_set_speech_changes_a_choice_on_the_active_call(desk_active, gw):
    r = desk_active.set_speech("speed", "fast")
    assert r == {"call": "active", "speech": {"speed": "fast", "pace": "normal", "listening": "accurate"}, "call_id": ID}
    assert gw.speeches == [(ID, "speed", "fast")]


@pytest.mark.parametrize("setting, value", [("speed", "long"), ("listening", "slow"), ("pace", "accurate"),
                                            ("volume", "normal"), ("speed", None), (3, "fast")])
def test_set_speech_refuses_a_value_of_another_setting(desk_active, gw, setting, value):
    with pytest.raises(ToolInputError) as caught:
        desk_active.set_speech(setting, value)
    assert "must be one of" in str(caught.value)
    assert gw.speeches == []


def test_set_speech_names_the_allowed_values(desk_active):
    with pytest.raises(ToolInputError, match="pace must be one of short, normal, long"):
        desk_active.set_speech("pace", "slow")


def test_set_speech_without_a_call(desk, gw):
    assert desk.set_speech("speed", "slow") == NO_CALL
    assert gw.speeches == [] and gw.status_calls == 0


def test_set_speech_while_the_call_rings(desk, gw):
    desk.call_user("cp", OPENING)
    r = desk.set_speech("speed", "slow")
    assert r["call"] == "ringing" and gw.speeches == []


def test_set_speech_after_an_escape_still_finds_the_call_answered(desk, gw):
    desk.call_user("cp", OPENING)
    gw.paused_gate = threading.Event()  # the server learns of the stop only later: the call is answered meanwhile
    gw.on_wait = desk.cancel
    assert desk.listen(60)["cancelled"] is True  # an Escape: the cancel flag stays set until the next wait
    gw.on_wait = None
    gw.answer_after(0)
    r = desk.set_speech("speed", "slow")
    gw.paused_gate.set()
    assert r["call"] == "active" and gw.speeches == [(ID, "speed", "slow")]


def test_set_speech_after_the_call_ended(desk_active, gw):
    gw.end_after(0, "user_hangup")
    r = desk_active.set_speech("speed", "slow")
    assert r["call"] == "ended" and gw.speeches == []


def test_set_speech_with_a_server_error_fails_with_a_detail(desk_active, gw):
    gw.fail_next("unknown_setting", 400, "No such value.")
    assert desk_active.set_speech("speed", "fast") == {"call": "failed", "detail": "unknown_setting: No such value."}
    gw.fail_next("timeout")
    assert desk_active.set_speech("speed", "fast")["call"] == "failed"
