import re
import time

import pytest
import segno
from conftest import UTTERANCE, Opened, answer, build, dial, drain_to_close, hello, joined, new_call, until
from mvc_server import phone_socket, session
from mvc_server.budgets import PendingSlots
from mvc_server.config import Settings
from starlette.websockets import WebSocketDisconnect

# --- joining -------------------------------------------------------------------

def test_join_answers_with_the_call_and_the_voices(api):
    call = new_call(api)
    ws, m, state = joined(api, call)
    with ws:
        assert set(m) == {"type", "caller", "reason", "resume", "voices", "voice_by_language", "speech", "answered", "can_move"}
        assert m["can_move"] is False                                    # no MVC_PUBLIC_URL: nowhere to move to
        assert m["answered"] is False                                    # the first page of a ringing call
        assert (m["caller"], m["reason"]) == ("box · test", "one design question")
        assert m["voice_by_language"] == {"en": "af_heart"}
        assert [v["id"] for v in m["voices"]] == ["af_heart", "bm_george"]
        assert len(m["resume"]) == 43 and m["resume"] not in (call.secret, call.ticket)
        assert state == {"type": "state", "state": "ringing"}

def test_joined_carries_voice_by_language(api):
    ws, m, _ = joined(api, new_call(api))
    with ws:
        assert m["voice_by_language"] == {"en": "af_heart"} and "voice" not in m

def test_joined_carries_the_speech_choices(api, tmp_path):
    ws, m, _ = joined(api, new_call(api))
    with ws:
        assert m["speech"] == {"speed": "normal", "pace": "normal", "listening": "accurate"}
    rig = build(tmp_path, Settings(speaking_speed="fast"))
    with rig.c:
        ws, m, _ = joined(rig, new_call(rig))
        with ws:
            assert m["speech"] == {"speed": "fast", "pace": "normal", "listening": "accurate"}

def test_only_english_voices_are_offered(api):
    api.tts.voice_list = {"default": "af_heart", "defaults": {"en": "af_heart", "ja": "jf_alpha"}, "voices": [
        {"id": "af_heart", "name": "Heart", "language": "en"}, {"id": "jf_alpha", "name": "Alpha", "language": "ja"},
        {"id": "bm_george", "name": "George", "language": "en"}, {"id": 5}, "junk"]}
    ws, m, _ = joined(api, new_call(api))
    with ws:
        assert [v["id"] for v in m["voices"]] == ["af_heart", "bm_george"]

def test_a_wrong_secret_gets_an_error_and_a_4401(api):
    call = new_call(api)
    with dial(api, call.id) as ws:
        assert hello(ws, "join", call.secret[:-1] + ("A" if call.secret[-1] != "A" else "B")) == {
            "type": "error", "code": "bad_secret"}
        assert drain_to_close(ws) == ([], 4401)

def test_a_non_string_secret_is_a_failed_join(api):
    call = new_call(api)
    for _ in range(5):
        with dial(api, call.id) as ws:
            assert hello(ws, "join", 5) == {"type": "error", "code": "bad_secret"}
    with dial(api, call.id) as ws:                                   # five failures close the call's join for good
        assert hello(ws, "join", call.secret) == {"type": "error", "code": "closed"}

@pytest.mark.parametrize("first", ["hello", b"\x00" * 640, '{"type":"answer"}', "[]",
                                   '{"type":"join","secret":"' + "a" * 2000 + '"}'])
def test_a_first_message_that_is_not_a_join_closes_1008_and_counts_nothing(api, first):
    call = new_call(api)
    with dial(api, call.id) as ws:
        ws.send_bytes(first) if isinstance(first, bytes) else ws.send_text(first)
        assert drain_to_close(ws) == ([], 1008)
    ws, _, _ = joined(api, call)
    with ws:
        pass

def test_silence_for_the_join_timeout_closes(api, monkeypatch):
    monkeypatch.setattr(phone_socket, "JOIN_TIMEOUT_S", 0.2)
    call = new_call(api)
    with dial(api, call.id) as ws:
        assert drain_to_close(ws) == ([], 1008)

def test_an_unknown_call_is_refused_at_once(api):
    with dial(api, "A" * 22) as ws:
        assert drain_to_close(ws) == ([{"type": "error", "code": "bad_secret"}], 4401)

def test_an_ended_call_is_closed_at_once(api):
    call = new_call(api)
    api.c.delete(f"/v1/calls/{call.id}")
    with dial(api, call.id) as ws:
        assert drain_to_close(ws) == ([{"type": "error", "code": "closed"}], 4401)

def test_no_free_slot_is_busy(api, monkeypatch):
    monkeypatch.setattr(api.app.state.phones, "slots", PendingSlots(1))
    call = new_call(api)
    with dial(api, call.id) as waiting:
        with dial(api, call.id) as extra:
            assert drain_to_close(extra) == ([{"type": "error", "code": "busy"}], 1013)
        assert hello(waiting, "join", call.secret)["type"] == "joined"   # the slot is given back at the join
        with dial(api, call.id) as next_one:
            assert hello(next_one, "join", call.secret)["type"] == "joined"

# --- open ticket, Answer, takeover ------------------------------------------------

def test_socket_open_ticket_then_join_url_refused_after_answer(api):
    call = new_call(api)
    ws, _, _ = joined(api, call, "open", call.ticket)
    with ws:
        with dial(api, call.id) as again:                                # the ticket is single use
            assert hello(again, "open", call.ticket) == {"type": "error", "code": "spent"}
        answer(api, ws, call)
        with dial(api, call.id) as other:
            assert hello(other, "join", call.secret) == {"type": "error", "code": "already_answered"}
            assert drain_to_close(other) == ([], 4401)
        ws.send_json({"type": "mute", "on": False})                      # the answered page keeps the call
        assert api.c.get(f"/v1/calls/{call.id}").json()["status"] == "active"

def test_the_join_link_works_until_answer_even_after_the_open_tab_closed(api):
    call = new_call(api)
    ws, _, _ = joined(api, call, "open", call.ticket)
    with ws:
        pass
    ws, _, _ = joined(api, call)
    with ws:
        answer(api, ws, call)

def test_socket_takeover_before_answer_4409(api):
    call = new_call(api)
    old, _, _ = joined(api, call, "open", call.ticket)
    with old:
        old.send_json({"type": "mute", "on": False})                     # the old page confirmed its line
        new, _, state = joined(api, call)
        with new:
            assert state["state"] == "ringing"
            got, code = drain_to_close(old)
            assert (got[-1], code) == ({"type": "error", "code": "taken_over"}, 4409)
            assert api.c.get(f"/v1/calls/{call.id}").json()["status"] == "ringing"
            answer(api, new, call)
            for f in UTTERANCE:
                new.send_bytes(f)
            assert api.c.get(f"/v1/calls/{call.id}/listen?after=0&wait=5").json()["items"][0]["text"] == "hello"

def test_a_tab_whose_line_another_tab_took_cannot_resume_it(api):
    call = new_call(api)
    a, first, _ = joined(api, call)
    with a:
        b, _, _ = joined(api, call)
        with b:
            assert drain_to_close(a)[1] == 4409
            b.send_json({"type": "mute", "on": False})
            with dial(api, call.id) as again:
                assert hello(again, "resume", first["resume"]) == {"type": "error", "code": "bad_secret"}
            answer(api, b, call)

# --- resume ---------------------------------------------------------------------

def test_resume_after_drop(api):
    call = new_call(api)
    a, first, _ = joined(api, call)
    with a:
        answer(api, a, call)
    ws, m, state = joined(api, call, "resume", first["resume"])
    with ws:
        assert m["resume"] != first["resume"] and state["state"] == "listening"
        for f in UTTERANCE:
            ws.send_bytes(f)
        assert api.c.get(f"/v1/calls/{call.id}/listen?after=0&wait=5").json()["items"][0]["text"] == "hello"

def test_a_resumed_page_gets_the_current_choices(api):
    call = new_call(api)
    a, first, _ = joined(api, call)
    with a:
        answer(api, a, call)
        a.send_json({"type": "speech", "setting": "pace", "value": "long"})
        for _ in range(200):                                             # the socket thread applies it
            if api.registry.get(call.id).speech.pace == "long":
                break
            time.sleep(0.01)
    ws, m, _ = joined(api, call, "resume", first["resume"])
    with ws:
        assert m["speech"] == {"speed": "normal", "pace": "long", "listening": "accurate"}

def test_resume_while_the_old_socket_still_looks_connected_supersedes_it(api):
    call = new_call(api)
    a, first, _ = joined(api, call)
    with a:
        answer(api, a, call)
        b, _, _ = joined(api, call, "resume", first["resume"])
        with b:
            got, code = drain_to_close(a)
            assert (got[-1], code) == ({"type": "error", "code": "taken_over"}, 4409)
            assert api.c.get(f"/v1/calls/{call.id}").json()["status"] == "active"

def test_a_wrong_resume_leaves_the_line_alone(api):
    call = new_call(api)
    a, first, _ = joined(api, call)
    with a:
        answer(api, a, call)
        with dial(api, call.id) as b:
            assert hello(b, "resume", first["resume"][::-1]) == {"type": "error", "code": "bad_secret"}
        for f in UTTERANCE:
            a.send_bytes(f)
        assert api.c.get(f"/v1/calls/{call.id}/listen?after=0&wait=5").json()["items"][0]["text"] == "hello"

def test_a_drop_starts_the_resume_window(tmp_path):
    rig = build(tmp_path, Settings(heartbeat_timeout_s=1000, phone_away_s=1000))   # only the resume window runs out
    with rig.c:
        call = new_call(rig)
        a, first, _ = joined(rig, call)
        with a:
            answer(rig, a, call)
        link = rig.app.state.phones._links[call.id]
        for _ in range(500):                                             # the socket thread notes the drop, and its time
            if link.line is None:
                break
            time.sleep(0.01)
        assert link.line is None
        rig.clock.offset += 61                                           # only now: the window counts from the drop
        with dial(rig, call.id) as b:
            assert hello(b, "resume", first["resume"]) == {"type": "error", "code": "closed"}
        assert rig.c.get(f"/v1/calls/{call.id}").json()["status"] == "active"

# --- the end of a line -------------------------------------------------------------

def test_the_end_of_the_call_closes_the_phone_normally(api):
    call = new_call(api)
    ws, _, _ = joined(api, call)
    with ws:
        answer(api, ws, call)
        api.c.delete(f"/v1/calls/{call.id}")
        got, code = drain_to_close(ws)
        assert ({"type": "state", "state": "ended", "reason": "hangup"} in got, code) == (True, 1000)

def test_decline_ends_the_call_and_the_link(api):
    call = new_call(api)
    ws, _, _ = joined(api, call)
    with ws:
        ws.send_json({"type": "decline"})
        assert drain_to_close(ws)[1] == 1000
    assert api.c.get(f"/v1/calls/{call.id}").json()["ended_reason"] == "declined"
    with dial(api, call.id) as again:
        assert hello(again, "join", call.secret) == {"type": "error", "code": "closed"}

def test_a_phone_that_hangs_up_ends_the_call(api):
    call = new_call(api)
    ws, _, _ = joined(api, call)
    with ws:
        answer(api, ws, call)
        ws.send_json({"type": "hangup"})
        assert drain_to_close(ws)[1] == 1000
    assert api.c.get(f"/v1/calls/{call.id}").json()["ended_reason"] == "user_left"

def test_a_frame_over_32_kb_closes_1008(api):
    call = new_call(api)
    ws, _, _ = joined(api, call)
    with ws:
        answer(api, ws, call)
        ws.send_bytes(b"\x00" * (32 * 1024 + 1))
        assert drain_to_close(ws)[1] == 1008

def test_text_faster_than_20_a_second_closes_1008(api):
    call = new_call(api)
    ws, _, _ = joined(api, call)
    with ws:
        with pytest.raises(WebSocketDisconnect) as e:
            for _ in range(200):
                ws.send_json({"type": "mute", "on": False})
            while True:
                ws.receive_json()
        assert e.value.code == 1008

def test_a_bad_host_socket_is_closed_4400(api):
    with dial(api, "x", headers={"Host": "evil.example:8765"}) as ws:
        assert drain_to_close(ws) == ([], 4400)


# --- the Origin check ------------------------------------------------------------

PUBLIC = "192.168.1.50:8443"


@pytest.fixture
def public_api(tmp_path):
    rig = build(tmp_path, Settings(public_url=f"https://{PUBLIC}"))
    with rig.c:
        yield rig


def test_socket_refuses_foreign_origin(public_api):
    with dial(public_api, "x", headers={"Origin": "https://evil.example"}) as ws:
        assert drain_to_close(ws) == ([], 4400)


def test_socket_refuses_a_missing_origin_on_the_network_host(public_api):
    with dial(public_api, "x", headers={"Host": PUBLIC}) as ws:
        assert drain_to_close(ws) == ([], 4400)


def test_socket_accepts_public_and_loopback_origins(public_api):
    for origin, host in ((f"https://{PUBLIC}", PUBLIC), ("http://127.0.0.1:8765", "127.0.0.1:8765"),
                         ("http://localhost:8765", "127.0.0.1:8765")):
        with dial(public_api, "x", headers={"Origin": origin, "Host": host}) as ws:
            assert hello(ws, "join", "s") == {"type": "error", "code": "bad_secret"}  # got as far as the hello


def test_socket_without_origin_is_allowed_on_loopback(public_api):
    with dial(public_api, "x") as ws:
        assert hello(ws, "join", "s") == {"type": "error", "code": "bad_secret"}


# --- failed secrets from the network slow down ---------------------------------------

def test_bad_socket_secret_counts(public_api):
    slept = []

    async def sleep(s): slept.append(s)
    public_api.app.state.sleep = sleep
    gate = public_api.app.state.failures
    for _ in range(11):
        with dial(public_api, "x", headers={"Origin": f"https://{PUBLIC}", "Host": PUBLIC}) as ws:
            assert hello(ws, "join", "s") == {"type": "error", "code": "bad_secret"}
    assert gate.delay_s() == 0.25
    assert slept[-1] == 0.25


def test_loopback_bad_socket_secret_not_counted(public_api):
    with dial(public_api, "x") as ws:
        hello(ws, "join", "s")
    assert public_api.app.state.failures.delay_s() == 0


def test_spent_tickets_are_not_counted_as_guesses(public_api):
    gate = public_api.app.state.failures
    call = new_call(public_api)
    ws, _, _ = joined(public_api, call, "open", call.ticket)
    with ws:
        for _ in range(11):
            with dial(public_api, call.id, headers={"Origin": f"https://{PUBLIC}", "Host": PUBLIC}) as again:
                assert hello(again, "open", call.ticket) == {"type": "error", "code": "spent"}
                assert drain_to_close(again) == ([], 4401)
        assert gate.delay_s() == 0
        with dial(public_api, call.id) as other:                         # nor by the call's own failure limit
            assert hello(other, "join", call.secret)["type"] == "joined"


# --- moving a call between two pages ---------------------------------------------------

MOVE_URL = re.compile(r"https://192\.168\.1\.50:8443/call/#move\.([A-Za-z0-9_-]{22})\.([A-Za-z0-9_-]{43})")
NORMAL_SPEECH = {"speed": "normal", "pace": "normal", "listening": "accurate"}
EN_VOICE = {"en": "af_heart"}
HOLDER = {"type": "line", "role": "holder", "peer": True, "speech": NORMAL_SPEECH, "voice_by_language": EN_VOICE}
WAITING = {"type": "line", "role": "waiting", "peer": True}


def ask_ticket(ws) -> dict:
    ws.send_json({"type": "move_ticket"})
    return until(ws, "move_ticket")


def ticket_of(message: dict, call) -> str:
    m = MOVE_URL.fullmatch(message["url"])
    assert m and m[1] == call.id, message["url"]
    return m[2]


def moved_in(rig, call, ticket):
    """A page that took the call with a move ticket, its joined message read. Use it in `with`."""
    ws = Opened(dial(rig, call.id).__enter__())
    try:
        m = hello(ws, "move", ticket)
        assert m["type"] == "joined", m
    except BaseException:
        ws.__exit__(None, None, None)
        raise
    return ws, m


def heard(rig, call, after=0, wait=5) -> list:
    r = rig.c.get(f"/v1/calls/{call.id}/listen?after={after}&wait={wait}").json()
    return [u["text"] for u in r.get("items", [])]


def answered_page(rig):
    call = new_call(rig)
    a, first, _ = joined(rig, call)
    answer(rig, a, call)
    return call, a, first


def test_move_makes_b_holder_and_a_waiting(public_api):
    call, a, first = answered_page(public_api)
    with a:
        assert first["can_move"] is True
        offer = ask_ticket(a)
        assert set(offer) == {"type", "url", "qr", "expires_s"} and offer["expires_s"] == 60
        b, m = moved_in(public_api, call, ticket_of(offer, call))
        with b:
            assert m["resume"] != first["resume"] and m["can_move"] is True
            assert m["answered"] is True                                 # the call was answered on another page
            assert until(b, "line") == HOLDER
            assert until(b, "state")["state"] == "listening"
            assert until(a, "line") == WAITING
            for f in UTTERANCE:
                a.send_bytes(f)                                          # the waiting page is not heard
            for f in UTTERANCE:
                b.send_bytes(f)
            assert heard(public_api, call) == ["hello"]
            assert heard(public_api, call, after=1, wait=1) == []
            assert public_api.c.get(f"/v1/calls/{call.id}").json()["status"] == "active"


def test_take_and_give_swap_roles(public_api):
    call, a, _ = answered_page(public_api)
    with a:
        b, _ = moved_in(public_api, call, ticket_of(ask_ticket(a), call))
        with b:
            assert (until(b, "line"), until(a, "line")) == (HOLDER, WAITING)
            a.send_json({"type": "take"})
            assert (until(a, "line"), until(b, "line")) == (HOLDER, WAITING)
            for f in UTTERANCE:
                a.send_bytes(f)
            assert heard(public_api, call) == ["hello"]
            a.send_json({"type": "give"})
            assert (until(b, "line"), until(a, "line")) == (HOLDER, WAITING)
            for f in UTTERANCE:
                b.send_bytes(f)
            assert heard(public_api, call, after=1) == ["hello"]
            b.send_json({"type": "take"})                                # the holder cannot take what it holds
            a.send_json({"type": "give"})                                # nor the waiting page give it
            for f in UTTERANCE:
                b.send_bytes(f)
            assert heard(public_api, call, after=2) == ["hello"]


def test_the_holder_line_carries_a_choice_the_agent_made_while_the_page_waited(public_api):
    call, a, _ = answered_page(public_api)
    with a:
        b, _ = moved_in(public_api, call, ticket_of(ask_ticket(a), call))
        with b:
            assert (until(b, "line"), until(a, "line")) == (HOLDER, WAITING)
            r = public_api.c.post(f"/v1/calls/{call.id}/speech", json={"setting": "speed", "value": "slow"})
            assert r.status_code == 200
            a.send_json({"type": "take"})
            taken = until(a, "line")
            assert taken == {"type": "line", "role": "holder", "peer": True,
                             "speech": {**NORMAL_SPEECH, "speed": "slow"}, "voice_by_language": EN_VOICE}


def test_holder_drop_offers_take_back(public_api):
    call, a, _ = answered_page(public_api)
    with a:
        b, _ = moved_in(public_api, call, ticket_of(ask_ticket(a), call))
        with b:
            assert (until(b, "line"), until(a, "line")) == (HOLDER, WAITING)
        assert until(a, "line") == {"type": "line", "role": "waiting", "peer": False}
        assert public_api.c.get(f"/v1/calls/{call.id}").json()["status"] == "active"
        a.send_json({"type": "take"})
        assert until(a, "line") == {"type": "line", "role": "holder", "peer": False, "speech": NORMAL_SPEECH, "voice_by_language": EN_VOICE}
        a.send_json({"type": "give"})                                    # nobody to give it to: ignored
        for f in UTTERANCE:
            a.send_bytes(f)
        assert heard(public_api, call) == ["hello"]
        assert public_api.c.get(f"/v1/calls/{call.id}").json()["status"] == "active"


def test_third_page_closes_old_waiting_with_moved(public_api):
    call, a, first = answered_page(public_api)
    with a:
        b, _ = moved_in(public_api, call, ticket_of(ask_ticket(a), call))
        with b:
            assert (until(b, "line"), until(a, "line")) == (HOLDER, WAITING)
            c, _ = moved_in(public_api, call, ticket_of(ask_ticket(b), call))
            with c:
                got, code = drain_to_close(a)
                assert (got[-1], code) == ({"type": "error", "code": "moved"}, 4409)
                assert (until(c, "line"), until(b, "line")) == (HOLDER, WAITING)
                with dial(public_api, call.id) as again:                 # the closed page cannot come back
                    assert hello(again, "resume", first["resume"]) == {"type": "error", "code": "bad_secret"}
                for f in UTTERANCE:
                    c.send_bytes(f)
                assert heard(public_api, call) == ["hello"]


def test_a_spent_move_ticket_is_refused(public_api):
    call, a, _ = answered_page(public_api)
    with a:
        ticket = ticket_of(ask_ticket(a), call)
        b, _ = moved_in(public_api, call, ticket)
        with b, dial(public_api, call.id) as again:
            assert hello(again, "move", ticket) == {"type": "error", "code": "spent"}
            assert drain_to_close(again) == ([], 4401)


def test_waiting_page_resumes_as_waiting(public_api):
    call, a, first = answered_page(public_api)
    with a:
        b, _ = moved_in(public_api, call, ticket_of(ask_ticket(a), call))
        with b:
            assert (until(b, "line"), until(a, "line")) == (HOLDER, WAITING)
            a.close()
            assert until(b, "line") == {"type": "line", "role": "holder", "peer": False, "speech": NORMAL_SPEECH, "voice_by_language": EN_VOICE}
            with dial(public_api, call.id) as back:
                assert hello(back, "resume", first["resume"])["type"] == "joined"
                assert until(back, "line") == WAITING
                assert until(b, "line") == HOLDER


def test_a_waiting_page_is_told_the_call_is_answered(public_api):
    call, a, first = answered_page(public_api)
    with a:
        b, _ = moved_in(public_api, call, ticket_of(ask_ticket(a), call))
        with b:
            assert (until(b, "line"), until(a, "line")) == (HOLDER, WAITING)
            a.close()
            until(b, "line")
            with dial(public_api, call.id) as back:                      # a reload of the waiting page
                assert hello(back, "resume", first["resume"])["type"] == "joined"
                assert until(back, "line") == WAITING
                assert until(back, "state")["state"] == "listening"


def test_waiting_page_hears_pings_and_keeps_its_budget(public_api, monkeypatch):
    monkeypatch.setattr(session, "PING_EVERY_S", 0.05)
    call, a, _ = answered_page(public_api)
    with a:
        b, _ = moved_in(public_api, call, ticket_of(ask_ticket(a), call))
        with b:
            assert (until(b, "line"), until(a, "line")) == (HOLDER, WAITING)
            assert until(a, "ping") == {"type": "ping"}
            with pytest.raises(WebSocketDisconnect) as e:
                for _ in range(200):
                    a.send_json({"type": "mute", "on": False})
                while True:
                    a.receive_json()
            assert e.value.code == 1008
            assert until(b, "line") == {"type": "line", "role": "holder", "peer": False, "speech": NORMAL_SPEECH, "voice_by_language": EN_VOICE}


def test_move_ticket_refused_without_public_url(api):
    _, a, first = answered_page(api)
    with a:
        assert first["can_move"] is False
        a.send_json({"type": "move_ticket"})
        assert until(a, "notice") == {"type": "notice", "code": "move_unavailable"}


def test_move_ticket_only_for_an_answered_call(public_api):
    call = new_call(public_api)
    a, _, _ = joined(public_api, call)
    with a:
        a.send_json({"type": "move_ticket"})
        assert until(a, "notice") == {"type": "notice", "code": "move_unavailable"}


def test_hangup_from_waiting_page_ends_call(public_api):
    call, a, _ = answered_page(public_api)
    with a:
        b, _ = moved_in(public_api, call, ticket_of(ask_ticket(a), call))
        with b:
            assert (until(b, "line"), until(a, "line")) == (HOLDER, WAITING)
            a.send_json({"type": "hangup"})
            ended = {"type": "state", "state": "ended", "reason": "user_left"}
            got, code = drain_to_close(a)
            assert (ended in got, code) == (True, 1000)
            got, code = drain_to_close(b)
            assert (ended in got, code) == (True, 1000)
    assert public_api.c.get(f"/v1/calls/{call.id}").json()["ended_reason"] == "user_left"


def test_the_end_of_the_call_closes_both_pages(public_api):
    call, a, _ = answered_page(public_api)
    with a:
        b, _ = moved_in(public_api, call, ticket_of(ask_ticket(a), call))
        with b:
            assert (until(b, "line"), until(a, "line")) == (HOLDER, WAITING)
            public_api.c.delete(f"/v1/calls/{call.id}")
            for ws in (a, b):
                got, code = drain_to_close(ws)
                assert ({"type": "state", "state": "ended", "reason": "hangup"} in got, code) == (True, 1000)


def test_qr_rows_are_a_qr_matrix(public_api):
    _, a, _ = answered_page(public_api)
    with a:
        offer = ask_ticket(a)
        rows = offer["qr"]
        assert len(rows) == len(rows[0]) >= 21 and all(len(r) == len(rows) and set(r) <= {"0", "1"} for r in rows)
        assert rows == ["".join(str(v) for v in row) for row in segno.make(offer["url"], error="m").matrix]


def test_socket_accepts_the_origin_of_a_port_443_public_url(tmp_path):
    rig = build(tmp_path, Settings(public_url="https://192.168.1.50:443", network_port=443))
    with rig.c, dial(rig, "x", headers={"Origin": "https://192.168.1.50", "Host": "192.168.1.50"}) as ws:
        assert hello(ws, "join", "s") == {"type": "error", "code": "bad_secret"}
