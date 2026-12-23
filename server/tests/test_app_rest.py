import asyncio
import hashlib
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from conftest import BODY, HOST, UTTERANCE, answer, build, dial, err, joined, link, new_call
from fakes import FakeStt, FakeTts, FakeVad
from fastapi.testclient import TestClient
from mvc_server.app import HEALTH_CACHE_S, create_app
from mvc_server.config import Settings
from mvc_server.keys import KeyStore
from mvc_server.registry import CallRegistry

# --- create ------------------------------------------------------------------

def test_create_returns_open_and_join_urls(api):
    before = datetime.now(timezone.utc).replace(microsecond=0)
    r = api.c.post("/v1/calls", json={**BODY, "ring_timeout_s": 30})
    assert r.status_code == 201
    body = r.json()
    assert set(body) == {"id", "status", "join_url", "open_url", "join_expires_at"} and body["status"] == "ringing"
    call = link(body)
    assert call.secret != call.ticket
    expires = datetime.strptime(body["join_expires_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert before + timedelta(seconds=29) <= expires <= before + timedelta(seconds=31)
    assert api.c.get(f"/v1/calls/{call.id}").json() == {"id": call.id, "status": "ringing", "ended_reason": None,
                                                         "answered_at": None}

def test_urls_use_the_configured_bind(tmp_path):
    rig = build(tmp_path, Settings(bind="localhost:9000"))
    with TestClient(rig.app, base_url="http://localhost:9000", headers={"Authorization": f"Bearer {rig.key}"}) as c:
        body = c.post("/v1/calls", json=BODY).json()
    assert body["join_url"].startswith("http://localhost:9000/call/#") and body["open_url"].startswith(
        "http://localhost:9000/call/#open.")

def test_second_call_409(api):
    first = new_call(api)
    r = api.c.post("/v1/calls", json=BODY)
    assert (r.status_code, r.json()) == (409, {"error": {"type": "call_in_progress",
                                                          "message": "another call is in progress"}})
    assert api.c.get(f"/v1/calls/{first.id}").json()["status"] == "ringing"
    assert api.c.delete(f"/v1/calls/{first.id}").status_code == 204
    assert api.c.post("/v1/calls", json=BODY).status_code == 201         # an ended call frees the place

@pytest.mark.parametrize("down", ["stt", "tts"])
def test_create_503_when_tts_down(api, down):
    getattr(api, down).fail = True
    r = api.c.post("/v1/calls", json=BODY)
    assert (r.status_code, r.json()) == (503, {"error": {"type": "voice_unavailable",
                                                          "message": "a voice dependency is down"}})
    assert api.registry.live() == 0                                    # nothing was created

def test_languages_default_to_the_settings_and_must_be_a_subset(tmp_path):
    rig = build(tmp_path, Settings(listen_languages=("en", "de")))
    with rig.c:
        call = new_call(rig)
        assert rig.registry.get(call.id).languages == ("en", "de")
        rig.c.delete(f"/v1/calls/{call.id}")
        call = new_call(rig, languages=["de", "de"])
        assert rig.registry.get(call.id).languages == ("de",)
        rig.c.delete(f"/v1/calls/{call.id}")
        r = rig.c.post("/v1/calls", json={**BODY, "languages": ["fr"]})
        assert (r.status_code, err(r)) == (400, "invalid_request_error")

@pytest.mark.parametrize("body", [
    {}, {"caller": ""}, {"caller": "   "}, {"caller": "line\nbreak"}, {"caller": "x" * 81},
    {"caller": "x", "reason": "r" * 201}, {"caller": "x\u202ey"}, {"caller": "x\U000e0001y"},
    {"caller": "x", "reason": "a\u202eb"}, {"caller": "x", "reason": "a\U000e0041b"}, {"caller": 5},
    {"caller": "x", "languages": []}, {"caller": "x", "languages": "en"}, {"caller": "x", "languages": ["en", None]},
    {"caller": "x", "ring_timeout_s": 0}, {"caller": "x", "ring_timeout_s": 301}, {"caller": "x", "ring_timeout_s": 12.5},
    {"caller": "x", "ring_timeout_s": "30"}, {"caller": "x", "ring_timeout_s": True},
    {"caller": "x", "quiet_timeout_s": 0}, {"caller": "x", "quiet_timeout_s": 301},
])
def test_bad_create_bodies_are_400_and_take_no_place(api, body):
    r = api.c.post("/v1/calls", json=body)
    assert (r.status_code, err(r)) == (400, "invalid_request_error")
    assert api.registry.live() == 0

@pytest.mark.parametrize("raw", ["not json", "[]", "null"])
def test_a_body_that_is_not_an_object_is_400(api, raw):
    r = api.c.post("/v1/calls", content=raw, headers={"content-type": "application/json"})
    assert (r.status_code, err(r)) == (400, "invalid_request_error")

def test_the_limits_themselves_are_accepted(api):
    call = new_call(api, caller="a" * 80, reason="b" * 200, languages=["en"], ring_timeout_s=300, quiet_timeout_s=300)
    assert api.registry.get(call.id).caller == "a" * 80

def test_an_oversized_body_is_413(api):
    r = api.c.post("/v1/calls", json={**BODY, "caller": "x" * 20000})
    assert (r.status_code, err(r)) == (413, "request_too_large")

# --- status, say, listen, end -------------------------------------------------

def test_create_status_end(api):
    call = new_call(api)
    assert api.c.delete(f"/v1/calls/{call.id}").status_code == 204
    assert api.c.delete(f"/v1/calls/{call.id}").status_code == 204
    assert api.c.get(f"/v1/calls/{call.id}").json()["ended_reason"] == "hangup"

def test_end_with_a_reason(api):
    # a client whose session closed says so; the page then reads "The agent's session closed"
    call = new_call(api)
    assert api.c.delete(f"/v1/calls/{call.id}?reason=agent_gone").status_code == 204
    assert api.c.get(f"/v1/calls/{call.id}").json()["ended_reason"] == "agent_gone"

def test_end_refuses_other_reasons(api):
    call = new_call(api)
    for reason in ("user_left", "max_duration", "x"):
        r = api.c.delete(f"/v1/calls/{call.id}?reason={reason}")
        assert (r.status_code, err(r)) == (400, "invalid_request_error")
    assert api.c.get(f"/v1/calls/{call.id}").json()["status"] == "ringing"

def test_unknown_call_is_404(api):
    x = "A" * 22
    for r in (api.c.get(f"/v1/calls/{x}"), api.c.post(f"/v1/calls/{x}/say", json={"text": "Hi."}),
              api.c.get(f"/v1/calls/{x}/listen"), api.c.delete(f"/v1/calls/{x}"), api.c.post(f"/v1/calls/{x}/heartbeat")):
        assert (r.status_code, err(r)) == (404, "call_not_found")

def test_say_on_a_ringing_call_is_409(api):
    call = new_call(api)
    r = api.c.post(f"/v1/calls/{call.id}/say", json={"text": "Hi."})
    assert (r.status_code, err(r)) == (409, "call_not_active")

# --- the agent's speech choices -------------------------------------------------------

NORMAL_SPEECH = {"speed": "normal", "pace": "normal", "listening": "accurate"}

def test_the_agent_sets_a_speech_choice(api):
    call = new_call(api)
    api.registry.get(call.id).answer()
    r = api.c.post(f"/v1/calls/{call.id}/speech", json={"setting": "speed", "value": "slow"})
    assert (r.status_code, r.json()) == (200, {"speech": {**NORMAL_SPEECH, "speed": "slow"}})

@pytest.mark.parametrize("body,kind", [({"setting": "volume", "value": "loud"}, "unknown_setting"),
                                       ({"setting": "speed", "value": "long"}, "unknown_setting"),
                                       ({"setting": "speed"}, "invalid_request_error"),
                                       ({"setting": 5, "value": "slow"}, "invalid_request_error"),
                                       ({"setting": "speed", "value": "x" * 33}, "invalid_request_error")])
def test_an_unknown_speech_setting_or_value_is_refused(api, body, kind):
    call = new_call(api)
    live = api.registry.get(call.id)
    live.answer()
    r = api.c.post(f"/v1/calls/{call.id}/speech", json=body)
    assert (r.status_code, err(r)) == (400, kind)
    assert live.speech.as_dict() == NORMAL_SPEECH

def test_a_speech_choice_needs_an_active_call(api):
    call = new_call(api)
    live = api.registry.get(call.id)
    r = api.c.post(f"/v1/calls/{call.id}/speech", json={"setting": "speed", "value": "slow"})   # still ringing
    assert (r.status_code, err(r)) == (409, "call_not_active")
    live.answer()
    live.end("hangup")
    r = api.c.post(f"/v1/calls/{call.id}/speech", json={"setting": "speed", "value": "slow"})
    assert (r.status_code, err(r)) in ((409, "call_not_active"), (404, "call_not_found"))
    assert live.speech.as_dict() == NORMAL_SPEECH

def test_a_choice_set_with_no_page_reaches_the_next_joined(api):
    call = new_call(api)
    a, first, _ = joined(api, call)
    with a:
        answer(api, a, call)
    assert api.c.post(f"/v1/calls/{call.id}/speech", json={"setting": "pace", "value": "long"}).status_code == 200
    ws, m, _ = joined(api, call, "resume", first["resume"])
    with ws:
        assert m["speech"] == {**NORMAL_SPEECH, "pace": "long"}

def test_wait_over_30_and_a_negative_after_are_400(api):
    call = new_call(api)
    for path in (f"/v1/calls/{call.id}?wait=31", f"/v1/calls/{call.id}/listen?wait=31",
                 f"/v1/calls/{call.id}/listen?after=-1"):
        r = api.c.get(path)
        assert (r.status_code, err(r)) == (400, "invalid_request_error")

def test_status_wait_holds_only_while_the_call_rings(api):
    call = new_call(api)
    ws, _, _ = joined(api, call)
    with ws:
        ws.send_json({"type": "answer"})
        body = api.c.get(f"/v1/calls/{call.id}?wait=5").json()
        assert body["status"] == "active"
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", body["answered_at"])

def test_echo_round_trip(api):
    call = new_call(api)
    ws, _, _ = joined(api, call)
    with ws:
        answer(api, ws, call)
        for f in UTTERANCE:
            ws.send_bytes(f)
        heard = api.c.get(f"/v1/calls/{call.id}/listen?after=0&wait=5").json()
        item = heard["items"][0]
        assert heard["status"] == "utterance" and heard["dropped"] == 0 and heard["reply_language"] == "en"
        assert {k: item[k] for k in ("seq", "text", "language", "stt_ms", "endpoint_ms")} == {
            "seq": 1, "text": "hello", "language": "en", "stt_ms": 210, "endpoint_ms": 900}
        said = api.c.post(f"/v1/calls/{call.id}/say", json={"text": "You said hello.", "wait": True}).json()
        assert said["status"] == "spoken" and said["spoken_text"] == "You said hello."
        assert said["reply_language"] == "en"
        assert isinstance(said["first_audio_ms"], int)
        assert api.c.get(f"/v1/calls/{call.id}/listen?after=1&wait=0").json() == {"status": "silence", "reply_language": "en"}

def test_blank_or_long_say_is_400(api):
    call = new_call(api)
    ws, _, _ = joined(api, call)
    with ws:
        answer(api, ws, call)
        blank = api.c.post(f"/v1/calls/{call.id}/say", json={"text": "   "})
        dots = api.c.post(f"/v1/calls/{call.id}/say", json={"text": "... ?! -"})
        long = api.c.post(f"/v1/calls/{call.id}/say", json={"text": "x" * 1001})
    assert (dots.status_code, dots.json()) == (blank.status_code, blank.json()) == (
        400, {"error": {"type": "invalid_request_error", "message": "text is blank"}})
    assert (long.status_code, err(long)) == (400, "invalid_request_error")

def test_tts_failure_reports_error_and_keeps_the_call(api):
    call = new_call(api)
    ws, _, _ = joined(api, call)
    with ws:
        answer(api, ws, call)
        api.tts.fail = True                                             # healthy when the call was created
        r = api.c.post(f"/v1/calls/{call.id}/say", json={"text": "Hi."})
        assert (r.status_code, r.json()["status"]) == (200, "error")
        assert api.c.get(f"/v1/calls/{call.id}").json()["status"] == "active"

def test_listen_after_the_end_says_ended(api):
    call = new_call(api)
    api.c.delete(f"/v1/calls/{call.id}")
    assert api.c.get(f"/v1/calls/{call.id}/listen?after=0").json() == {"status": "ended", "reason": "hangup", "reply_language": "en"}

def test_heartbeat_204_and_404(api):
    call = new_call(api)
    assert api.c.post(f"/v1/calls/{call.id}/heartbeat").status_code == 204
    api.c.delete(f"/v1/calls/{call.id}")
    r = api.c.post(f"/v1/calls/{call.id}/heartbeat")
    assert (r.status_code, err(r)) == (404, "call_not_found")
    r = api.c.post("/v1/calls/" + "B" * 22 + "/heartbeat")
    assert (r.status_code, err(r)) == (404, "call_not_found")

def test_paused_204_marks_an_active_call(api):
    call = new_call(api)
    live = api.registry.get(call.id)
    assert api.c.post(f"/v1/calls/{call.id}/paused").status_code == 204   # ringing: the call is withdrawn
    assert (live.status, live.ended_reason) == ("ended", "agent_stopped")
    call = new_call(api)
    live = api.registry.get(call.id)
    live.answer()
    assert api.c.post(f"/v1/calls/{call.id}/paused").status_code == 204
    assert live.paused is True

def test_paused_404_for_unknown_and_ended_calls(api):
    call = new_call(api)
    api.c.delete(f"/v1/calls/{call.id}")
    r = api.c.post(f"/v1/calls/{call.id}/paused")
    assert (r.status_code, err(r)) == (404, "call_not_found")
    r = api.c.post("/v1/calls/" + "B" * 22 + "/paused")
    assert (r.status_code, err(r)) == (404, "call_not_found")

# --- sessions ---------------------------------------------------------------------

def active_call(api):
    call = new_call(api)
    live = api.registry.get(call.id)
    live.answer(); live.phone_attached(True)
    return call, live

def test_bind_then_escape_then_wake_round_trip(api):
    call, live = active_call(api)
    assert api.c.post(f"/v1/calls/{call.id}/session", json={"session_id": "sess-1"}).status_code == 204
    assert live.session_id == "sess-1"
    assert api.c.post("/v1/sessions/sess-1/escape").status_code == 204
    assert live.awaiting_words is True
    live.heard("do X", "en", 1, 1, 1)
    r = api.c.get("/v1/sessions/sess-1/wake?wait=1")
    assert r.status_code == 200
    assert r.json() == {"status": "wake", "items": [{"seq": 1, "text": "do X", "language": "en",
                                                     "before_escape": False, "over_speech": False}]}
    assert api.c.get("/v1/sessions/sess-1/wake?wait=0").json() == {"status": "none"}

def test_listen_items_carry_over_speech(api):
    call, live = active_call(api)
    live.heard("over", "en", 1, 1, 1, over_speech=True)
    items = api.c.get(f"/v1/calls/{call.id}/listen?after=0&wait=1").json()["items"]
    assert items[0]["over_speech"] is True

def test_wake_items_carry_over_speech(api):
    call, live = active_call(api)
    api.c.post(f"/v1/calls/{call.id}/session", json={"session_id": "sess-1"})
    api.c.post("/v1/sessions/sess-1/escape")
    live.heard("over", "en", 1, 1, 1, over_speech=True)
    items = api.c.get("/v1/sessions/sess-1/wake?wait=1").json()["items"]
    assert items[0]["over_speech"] is True

def test_session_routes_404_without_a_bound_live_call(api):
    for method, path in (("post", "/v1/sessions/nobody/escape"), ("post", "/v1/sessions/nobody/typed"),
                         ("get", "/v1/sessions/nobody/wake")):
        r = getattr(api.c, method)(path)
        assert (r.status_code, err(r)) == (404, "call_not_found"), path

def test_bind_and_ack_to_an_unknown_call_are_404(api):
    r = api.c.post("/v1/calls/" + "B" * 22 + "/session", json={"session_id": "s1"})
    assert (r.status_code, err(r)) == (404, "call_not_found")
    r = api.c.post("/v1/calls/" + "B" * 22 + "/ack", json={"through": 1})
    assert (r.status_code, err(r)) == (404, "call_not_found")

@pytest.mark.parametrize("bad", ["bad id!", "x" * 129, "caf%C3%A9", "a.b"])
def test_session_ids_are_validated(api, bad):
    call, _ = active_call(api)
    for r in (api.c.post(f"/v1/sessions/{bad}/escape"), api.c.post(f"/v1/sessions/{bad}/typed"),
              api.c.get(f"/v1/sessions/{bad}/wake"),
              api.c.post(f"/v1/calls/{call.id}/session", json={"session_id": bad.replace("%C3%A9", "é")})):
        assert (r.status_code, err(r)) == (400, "invalid_request_error")
        assert bad not in r.text

def test_the_session_id_limits_themselves_are_accepted(api):
    call, _ = active_call(api)
    for sid in ("a", "A_z-9" * 25 + "abc"):
        assert api.c.post(f"/v1/calls/{call.id}/session", json={"session_id": sid}).status_code == 204

def test_rebinding_moves_the_call_to_the_new_session(api):
    call, _ = active_call(api)
    api.c.post(f"/v1/calls/{call.id}/session", json={"session_id": "s1"})
    api.c.post(f"/v1/calls/{call.id}/session", json={"session_id": "s2"})
    assert api.c.get("/v1/sessions/s1/wake").status_code == 404
    assert api.c.get("/v1/sessions/s2/wake").json() == {"status": "none"}

def test_typed_stops_awaiting_words(api):
    call, live = active_call(api)
    api.c.post(f"/v1/calls/{call.id}/session", json={"session_id": "s1"})
    api.c.post("/v1/sessions/s1/escape")
    assert api.c.post("/v1/sessions/s1/typed").status_code == 204
    assert (live.awaiting_words, live.resumed) == (False, True)

def test_ack_204_counts_what_the_client_received(api):
    call, live = active_call(api)
    live.heard("a", "en", 1, 1, 1)
    assert api.c.post(f"/v1/calls/{call.id}/ack", json={"through": 1}).status_code == 204
    assert live._received == 1
    for body in ({"through": -1}, {"through": "1"}, {}):
        assert api.c.post(f"/v1/calls/{call.id}/ack", json=body).status_code == 400

def test_escape_on_a_ringing_call_ends_it_with_agent_stopped(api):
    call = new_call(api)
    api.c.post(f"/v1/calls/{call.id}/session", json={"session_id": "s1"})
    assert api.c.post("/v1/sessions/s1/escape").status_code == 204
    assert api.c.get(f"/v1/calls/{call.id}").json()["ended_reason"] == "agent_stopped"

def test_paused_on_a_ringing_call_ends_it_with_agent_stopped(api):
    call = new_call(api)
    assert api.c.post(f"/v1/calls/{call.id}/paused").status_code == 204
    r = api.c.get(f"/v1/calls/{call.id}").json()
    assert (r["status"], r["ended_reason"]) == ("ended", "agent_stopped")

def test_logs_carry_a_session_hash_never_the_id(api, caplog):
    caplog.set_level("DEBUG")
    call, live = active_call(api)
    sid = "secret-session-id-42"
    api.c.post(f"/v1/calls/{call.id}/session", json={"session_id": sid})
    api.c.post(f"/v1/sessions/{sid}/escape")
    live.heard("words", "en", 1, 1, 1)
    api.c.get(f"/v1/sessions/{sid}/wake?wait=1")
    api.c.post(f"/v1/sessions/{sid}/typed")
    api.c.post("/v1/sessions/bad id!/escape")
    ours = [r.getMessage() for r in caplog.records if r.name.startswith("mvc_server.")]  # not the test client's own
    assert not any(sid in m or "bad id" in m for m in ours)
    digest = hashlib.sha256(sid.encode()).hexdigest()[:8]
    mine = [m for m in ours if digest in m]
    assert any("bound" in m for m in mine) and any("escaped" in m for m in mine) and any("woke the session" in m for m in mine)

# --- owner process and adoption -------------------------------------------------

@pytest.mark.parametrize("bad", [0, -1, "x", 2**33, True])
def test_create_accepts_an_owner_pid_and_rejects_a_bad_one(api, bad):
    r = api.c.post("/v1/calls", json={**BODY, "owner_pid": bad})
    assert (r.status_code, err(r)) == (400, "invalid_request_error")
    assert api.c.post("/v1/calls", json={**BODY, "owner_pid": 4242}).status_code == 201

def test_adopt_binds_the_owners_call_to_the_new_session(api):
    call = new_call(api, owner_pid=4242)
    api.c.post(f"/v1/calls/{call.id}/session", json={"session_id": "s1"})
    assert api.c.post("/v1/sessions/s2/adopt", json={"owner_pid": 4242}).status_code == 204
    assert api.c.get("/v1/sessions/s1/wake").status_code == 404
    assert api.c.get("/v1/sessions/s2/wake").json() == {"status": "none"}
    assert api.c.post("/v1/sessions/s2/adopt", json={"owner_pid": 4242}).status_code == 204

def test_adopt_with_another_owner_is_404(api):
    new_call(api, owner_pid=4242)
    r = api.c.post("/v1/sessions/s2/adopt", json={"owner_pid": 4243})
    assert (r.status_code, err(r)) == (404, "call_not_found")

def test_adopt_without_owner_pids_is_404(api):
    new_call(api)
    r = api.c.post("/v1/sessions/s2/adopt", json={"owner_pid": 4242})
    assert (r.status_code, err(r)) == (404, "call_not_found")

def test_adopt_validates_its_body_and_session_id(api):
    new_call(api, owner_pid=4242)
    for body in ({"owner_pid": 0}, {"owner_pid": "4242"}, {}):
        assert api.c.post("/v1/sessions/s2/adopt", json=body).status_code == 400
    assert api.c.post("/v1/sessions/bad id!/adopt", json={"owner_pid": 4242}).status_code == 400

def test_adopt_logs_the_session_hash_not_the_pid(api, caplog):
    new_call(api, owner_pid=4242424)
    with caplog.at_level("DEBUG"):
        api.c.post("/v1/sessions/secret-sid-7/adopt", json={"owner_pid": 4242424})
    ours = [r.getMessage() for r in caplog.records if r.name.startswith("mvc_server.")]
    digest = hashlib.sha256(b"secret-sid-7").hexdigest()[:8]
    assert any("adopted" in m and digest in m for m in ours)
    assert not any("secret-sid-7" in m or "4242424" in m for m in ours)

# --- health --------------------------------------------------------------------

def test_health_reports_its_dependencies(api):
    r = api.c.get("/health", headers={"Authorization": ""})
    body = r.json()
    assert r.status_code == 200 and (body["status"], body["live_calls"]) == ("healthy", 0)
    assert isinstance(body["version"], str) and body["version"]
    assert {k: v["status"] for k, v in body["deps"].items()} == {"stt": "up", "tts": "up"}
    api.stt.fail = True
    api.clock.offset += HEALTH_CACHE_S
    r = api.c.get("/health")
    assert r.status_code == 503 and r.json()["status"] == "unhealthy" and r.json()["deps"]["stt"]["status"] == "down"

def test_health_reads_inside_the_cache_window_probe_each_dependency_once(api):
    api.c.get("/health"); api.c.get("/health"); new_call(api)           # create shares the cache
    assert (api.stt.probes, api.tts.probes) == (1, 1)
    api.clock.offset += HEALTH_CACHE_S - 0.5
    api.c.get("/health")
    assert (api.stt.probes, api.tts.probes) == (1, 1)
    api.clock.offset += 0.5
    api.c.get("/health")
    assert (api.stt.probes, api.tts.probes) == (2, 2)

# --- keys, hosts, CORS ------------------------------------------------------------

def test_every_route_needs_key_but_health(api):
    call = new_call(api)
    for headers in ({"Authorization": ""}, {"Authorization": "Bearer mvc_" + "x" * 43}, {"Authorization": api.key}):
        c = api.c
        for r in (c.post("/v1/calls", json=BODY, headers=headers), c.get(f"/v1/calls/{call.id}", headers=headers),
                  c.post(f"/v1/calls/{call.id}/say", json={"text": "Hi."}, headers=headers),
                  c.get(f"/v1/calls/{call.id}/listen", headers=headers), c.delete(f"/v1/calls/{call.id}", headers=headers),
                  c.post(f"/v1/calls/{call.id}/heartbeat", headers=headers),
                  c.post(f"/v1/calls/{call.id}/paused", headers=headers)):
            assert (r.status_code, err(r)) == (401, "invalid_api_key")
        assert c.get("/health", headers=headers).status_code == 200
        assert c.get("/call/", headers=headers).status_code == 200
    assert api.c.get(f"/v1/calls/{call.id}").json()["status"] == "ringing"   # the refused DELETEs ended nothing
    assert api.registry.live() == 1                                          # and the refused POSTs created nothing

def test_host_check_421(api):
    for host in ("evil.example:8765", "127.0.0.1:9999", "localhost", "evil.example"):
        for r in (api.c.get("/health", headers={"Host": host}), api.c.post("/v1/calls", json=BODY, headers={"Host": host}),
                  api.c.get("/call/", headers={"Host": host})):
            assert (r.status_code, err(r)) == (421, "misdirected_request")
    assert api.registry.live() == 0
    for host in ("127.0.0.1:8765", "localhost:8765", "LOCALHOST:8765"):
        assert api.c.get("/health", headers={"Host": host}).status_code == 200

def test_no_cors_headers(api):
    origin = {"Origin": "http://evil.example"}
    r = api.c.options("/v1/calls", headers={**origin, "Access-Control-Request-Method": "POST"})
    responses = [r, api.c.get("/health", headers=origin), api.c.post("/v1/calls", json=BODY, headers=origin),
                 api.c.get("/call/", headers=origin)]
    for r in responses:
        assert not [h for h in r.headers if h.lower().startswith("access-control-")]

# --- logs ------------------------------------------------------------------------

def test_key_never_in_logs(api, caplog):
    caplog.set_level("DEBUG")
    r = api.c.post("/v1/calls", json={**BODY, "reason": "secret reason words"})
    call = link(r.json())
    ws, first, _ = joined(api, call, "open", call.ticket)
    with ws:
        answer(api, ws, call)
        for f in UTTERANCE:
            ws.send_bytes(f)
        api.c.get(f"/v1/calls/{call.id}/listen?after=0&wait=5")
        api.c.post(f"/v1/calls/{call.id}/say", json={"text": "Spoken words here."})
        api.c.post(f"/v1/calls/{call.id}/heartbeat")
    with dial(api, call.id) as again:   # resume after the drop
        again.send_json({"type": "resume", "secret": first["resume"]})
        resumed = again.receive_json()
    api.c.get("/v1/calls/x", headers={"Authorization": "Bearer " + api.key + "x"})
    api.c.delete(f"/v1/calls/{call.id}")
    for s in (api.key, call.secret, call.ticket, first["resume"], resumed["resume"], "box · test", "secret reason",
              "hello", "Spoken words"):
        assert s not in caplog.text
    about = [rec for rec in caplog.records if rec.name.startswith("mvc_server.") and f"call {call.id}" in rec.getMessage()]
    assert len(about) >= 4 and all(getattr(rec, "call_id", None) == call.id for rec in about)

# --- a say whose caller goes away --------------------------------------------------

async def test_a_queued_say_whose_caller_disconnects_is_cancelled(tmp_path):
    settings = Settings()
    registry = CallRegistry(settings)
    keys = KeyStore(tmp_path / "keys.json"); keys.ensure_first_key(tmp_path / "client.key")
    key = (tmp_path / "client.key").read_text().strip()
    app = create_app(settings, registry=registry, stt=FakeStt(), tts=FakeTts(), vad_factory=FakeVad, key_store=keys)
    call = registry.create("c" * 22, caller="box · test", reason=None, languages=("en",), ring_timeout_s=120,
                           quiet_timeout_s=120, key_name="local")
    call.answer()                                                        # active, and no phone session to take the say
    body = json.dumps({"text": "Queued words.", "wait": True}).encode()
    path = f"/v1/calls/{call.id}/say"
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
             "method": "POST", "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
             "root_path": "", "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8765),
             "headers": [(b"host", HOST.encode()), (b"authorization", f"Bearer {key}".encode()),
                         (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]}
    incoming = [{"type": "http.request", "body": body, "more_body": False}]
    sent = []

    async def receive():
        if incoming:
            return incoming.pop(0)
        await asyncio.sleep(0.05)                                        # the say is queued by now: the caller hangs up
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    await asyncio.wait_for(app(scope, receive, send), 2)
    assert (await call.say("Next.", wait=False)).status == "queued"
    assert (await asyncio.wait_for(call.next_say(), 1)).text == "Next."    # the cancelled say is no longer queued
    assert sent[0]["status"] == 499


def test_rebinding_the_same_session_logs_once(api, caplog):
    call, _ = active_call(api)
    with caplog.at_level("INFO"):
        for _ in range(2):
            api.c.post(f"/v1/calls/{call.id}/session", json={"session_id": "s1"})
    assert len([r for r in caplog.records if "bound" in r.getMessage()]) == 1


# --- the network face: MVC_PUBLIC_URL --------------------------------------------

PUBLIC = "192.168.1.50:8443"


@pytest.fixture
def public_client(tmp_path):
    rig = build(tmp_path, Settings(public_url=f"https://{PUBLIC}"))
    with rig.c:
        yield rig.c


def test_public_request_gets_public_links(public_client):
    r = public_client.post("/v1/calls", json={"caller": "x"}, headers={"host": PUBLIC})
    assert r.json()["join_url"].startswith(f"https://{PUBLIC}/call/#")
    assert r.json()["open_url"].startswith(f"https://{PUBLIC}/call/#open.")


def test_loopback_request_keeps_loopback_links(public_client):
    r = public_client.post("/v1/calls", json={"caller": "x"}, headers={"host": "127.0.0.1:8765"})
    assert r.json()["join_url"].startswith("http://127.0.0.1:8765/call/#")


def test_public_host_is_matched_ignoring_case(public_client):
    r = public_client.post("/v1/calls", json={"caller": "x"}, headers={"host": PUBLIC.upper()})
    assert r.json()["join_url"].startswith(f"https://{PUBLIC}/call/#")


def test_health_through_network_says_only_up(public_client):
    assert public_client.get("/health", headers={"host": PUBLIC}).json() == {"status": "healthy"}


def test_health_through_network_keeps_the_status_code(tmp_path):
    rig = build(tmp_path, Settings(public_url=f"https://{PUBLIC}"))
    rig.tts.fail = True
    with rig.c:
        r = rig.c.get("/health", headers={"host": PUBLIC})
    assert (r.status_code, r.json()) == (503, {"status": "unhealthy"})


def test_health_on_loopback_keeps_the_full_body(public_client):
    assert set(public_client.get("/health").json()) == {"status", "deps", "version", "live_calls"}


def test_unknown_host_still_refused(public_client):
    assert public_client.get("/health", headers={"host": "10.0.0.9:8443"}).status_code == 421


def test_public_host_is_refused_when_no_public_url_is_set(api):
    assert api.c.get("/health", headers={"host": PUBLIC}).status_code == 421

# --- revoking a key ------------------------------------------------------------------

def _wait_until(check, seconds=4.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.05)
    return False


def _laptop(api, tmp_path):
    """A second store (the mvc-keys command's) makes a key "laptop"; the server picks it up at its next tick."""
    other = KeyStore(tmp_path / "keys.json")
    key = other.add("laptop")
    auth = {"Authorization": f"Bearer {key}"}
    assert _wait_until(lambda: api.c.get("/v1/calls/x", headers=auth).status_code != 401)
    return other, auth


def test_revoked_key_refused_and_its_call_ended(tmp_path):
    api = build(tmp_path)
    with api.c:
        other, auth = _laptop(api, tmp_path)
        created = api.c.post("/v1/calls", json=BODY, headers=auth).json()
        assert api.registry.get(created["id"]).key_name == "laptop"
        other.revoke("laptop")
        assert _wait_until(lambda: api.registry.get(created["id"]).status == "ended")
        call = api.registry.get(created["id"])
        assert call.ended_reason == "key_revoked"
        assert api.c.get(f"/v1/calls/{created['id']}", headers=auth).status_code == 401
        assert api.c.get(f"/v1/calls/{created['id']}").status_code == 404      # the local key never saw this call


def test_revoke_leaves_other_keys_calls_alone(tmp_path):
    api = build(tmp_path)
    with api.c:
        other, _ = _laptop(api, tmp_path)
        created = api.c.post("/v1/calls", json=BODY).json()       # made with the "local" key
        other.revoke("laptop")
        time.sleep(2.2)
        assert api.registry.get(created["id"]).status == "ringing"


def test_revoke_during_say_ends_cleanly(tmp_path):
    api = build(tmp_path)
    with api.c:
        other, auth = _laptop(api, tmp_path)
        created = api.c.post("/v1/calls", json=BODY, headers=auth).json()
        live = api.registry.get(created["id"])
        live.answer()                                             # active with no phone: the say waits
        result = {}
        t = threading.Thread(target=lambda: result.update(r=api.c.post(
            f"/v1/calls/{created['id']}/say", json={"text": "Hello there.", "wait": True}, headers=auth)))
        t.start()
        time.sleep(0.3)
        other.revoke("laptop")
        t.join(6)
        assert not t.is_alive() and result["r"].status_code == 200 and result["r"].json()["status"] == "ended"
        assert live.status == "ended" and live.ended_reason == "key_revoked"

# --- calls belong to the key that made them -------------------------------------------

def _two_keys(api):
    """The local key made a call; returns it and the headers of a second key, "laptop"."""
    return new_call(api), {"Authorization": f"Bearer {api.keys.add('laptop')}"}


def test_other_keys_call_is_not_found(api):
    call, other = _two_keys(api)
    gone = [api.c.get(f"/v1/calls/{call.id}", headers=other),
            api.c.post(f"/v1/calls/{call.id}/say", json={"text": "Hi.", "wait": False}, headers=other),
            api.c.get(f"/v1/calls/{call.id}/listen", headers=other),
            api.c.delete(f"/v1/calls/{call.id}", headers=other),
            api.c.post(f"/v1/calls/{call.id}/heartbeat", headers=other),
            api.c.post(f"/v1/calls/{call.id}/speech", json={"setting": "speed", "value": "slow"}, headers=other),
            api.c.post(f"/v1/calls/{call.id}/paused", headers=other),
            api.c.post(f"/v1/calls/{call.id}/session", json={"session_id": "s1"}, headers=other),
            api.c.post(f"/v1/calls/{call.id}/ack", json={"through": 0}, headers=other)]
    assert [(r.status_code, err(r)) for r in gone] == [(404, "call_not_found")] * len(gone)
    assert api.c.get(f"/v1/calls/{call.id}").json()["status"] == "ringing"   # untouched: the owner still sees it


def test_session_routes_scoped_to_key(api):
    call, other = _two_keys(api)
    api.c.post(f"/v1/calls/{call.id}/session", json={"session_id": "s1"})
    assert api.c.get("/v1/sessions/s1/wake?wait=0", headers=other).status_code == 404
    assert api.c.post("/v1/sessions/s1/escape", headers=other).status_code == 404
    assert api.c.post("/v1/sessions/s1/typed", headers=other).status_code == 404
    assert err(api.c.get("/v1/sessions/s1/wake?wait=0", headers=other)) == "call_not_found"
    assert api.c.get("/v1/sessions/s1/wake?wait=0").json() == {"status": "none"}


def test_adopt_scoped_to_key(api):
    call = new_call(api, owner_pid=4242)
    other = {"Authorization": f"Bearer {api.keys.add('laptop')}"}
    r = api.c.post("/v1/sessions/s2/adopt", json={"owner_pid": 4242}, headers=other)
    assert (r.status_code, err(r)) == (404, "call_not_found")
    assert api.registry.get(call.id).session_id is None
    assert api.c.post("/v1/sessions/s2/adopt", json={"owner_pid": 4242}).status_code == 204


# --- failed keys from the network slow down ----------------------------------------

def _slept(rig):
    slept = []

    async def sleep(s): slept.append(s)
    rig.app.state.sleep = sleep
    return slept


@pytest.fixture
def public_rig(tmp_path):
    rig = build(tmp_path, Settings(public_url=f"https://{PUBLIC}"))
    rig.slept = _slept(rig)
    with rig.c:
        yield rig


def test_public_bad_key_is_delayed_good_key_is_not(public_rig):
    rig, bad = public_rig, {"host": PUBLIC, "authorization": "Bearer nope"}
    for _ in range(15):
        assert rig.c.get("/v1/calls/x", headers=bad).status_code == 401
    assert rig.app.state.failures.delay_s() == 0.25 * 2 ** 4
    assert rig.slept[-1] == rig.app.state.failures.delay_s()
    rig.slept.clear()
    assert rig.c.get("/v1/calls/x", headers={"host": PUBLIC}).status_code == 404  # the right key, no call
    assert rig.slept == []


def test_loopback_failures_not_counted(public_rig):
    for _ in range(15):
        assert public_rig.c.get("/v1/calls/x", headers={"authorization": "Bearer nope"}).status_code == 401
    assert public_rig.app.state.failures.delay_s() == 0
    assert public_rig.slept == []


def test_public_url_with_port_443_is_reached_with_the_bare_host(tmp_path):
    rig = build(tmp_path, Settings(public_url="https://192.168.1.50:443", network_port=443, max_live_calls=2))
    with rig.c:
        for host in ("192.168.1.50", "192.168.1.50:443"):
            r = rig.c.post("/v1/calls", json={"caller": "x"}, headers={"host": host})
            assert r.json()["join_url"].startswith("https://192.168.1.50/call/#")
            assert r.json()["open_url"].startswith("https://192.168.1.50/call/#open.")
        assert rig.c.get("/health", headers={"host": "192.168.1.50"}).json() == {"status": "healthy"}


# --- languages ---------------------------------------------------------------

ITALIAN_VOICES = {"default": "af_heart", "defaults": {"en": "af_heart", "it": "if_sara"}, "voices": [
    {"id": "af_heart", "name": "Heart", "language": "en", "gender": "female", "accent": "American"},
    {"id": "if_sara", "name": "Sara", "language": "it", "gender": "female"},
    {"id": "im_nicola", "name": "Nicola", "language": "it", "gender": "male"}]}

def test_rest_say_and_listen_carry_reply_language(tmp_path):
    rig = build(tmp_path, Settings(listen_languages=("it", "en")))
    rig.tts.voice_list = ITALIAN_VOICES
    with rig.c:
        call = new_call(rig, languages=["it", "en"])
        ws, _, _ = joined(rig, call)
        with ws:
            answer(rig, ws, call)
            r = rig.c.post(f"/v1/calls/{call.id}/say", json={"text": "Ciao.", "language": "EN"}).json()
            assert (r["status"], r["reply_language"]) == ("spoken", "it")
            assert rig.tts.spoken_in[-1] == "af_heart"
            r = rig.c.post(f"/v1/calls/{call.id}/say", json={"text": "Ciao."}).json()
            assert rig.tts.spoken_in[-1] == "if_sara"
            assert rig.c.get(f"/v1/calls/{call.id}/listen?after=0&wait=0").json()["reply_language"] == "it"

def test_rest_unspeakable_language_400_names_codes(tmp_path):
    rig = build(tmp_path, Settings(listen_languages=("it", "en")))
    rig.tts.voice_list = ITALIAN_VOICES
    with rig.c:
        call = new_call(rig, languages=["it", "en"])
        ws, _, _ = joined(rig, call)
        with ws:
            answer(rig, ws, call)
            r = rig.c.post(f"/v1/calls/{call.id}/say", json={"text": "Hallo.", "language": "de"})
            assert (r.status_code, r.json()) == (400, {"error": {"type": "invalid_request_error",
                                                                 "message": "language: one of it, en"}})

def test_create_with_mvc_voice_of_unlistened_language(tmp_path):
    rig = build(tmp_path, Settings(voice="if_sara"))
    rig.tts.voice_list = {**ITALIAN_VOICES, "default": "if_sara"}
    with rig.c:
        new_call(rig)
        call = rig.registry.get(next(iter(rig.registry._calls)))
        assert (call.speakable, call.voices) == (("en",), {"en": "af_heart"})

def test_create_when_voice_list_unreadable_speaks_english(tmp_path):
    rig = build(tmp_path)
    async def broken(): raise RuntimeError("down")
    rig.tts.voices = broken
    with rig.c:
        new_call(rig)
        call = rig.registry.get(next(iter(rig.registry._calls)))
        assert (call.speakable, call.voices) == (("en",), {"en": "af_heart"})

def test_english_only_default_unchanged(api):
    new_call(api)
    call = api.registry.get(next(iter(api.registry._calls)))
    assert (call.speakable, call.voices, call.reply_language) == (("en",), {"en": "af_heart"}, "en")

def test_a_language_without_texts_is_not_speakable(tmp_path):
    rig = build(tmp_path, Settings(listen_languages=("ja", "en")))
    rig.tts.voice_list = {"default": "af_heart", "defaults": {"en": "af_heart", "ja": "jf_alpha"}, "voices": [
        {"id": "af_heart", "name": "Heart", "language": "en", "gender": "female", "accent": "American"},
        {"id": "jf_alpha", "name": "Alpha", "language": "ja", "gender": "female"}]}
    with rig.c:
        new_call(rig, languages=["ja", "en"])
        call = rig.registry.get(next(iter(rig.registry._calls)))
        assert call.speakable == ("en",)


def test_rest_listen_accepts_background_flag(api):
    call = new_call(api)
    ws, _, _ = joined(api, call)
    with ws:
        answer(api, ws, call)
        r = api.c.get(f"/v1/calls/{call.id}/listen?after=0&wait=0&background=1")
        assert (r.status_code, r.json()["status"]) == (200, "silence")
        assert api.registry.get(call.id).background is True
        assert api.c.get(f"/v1/calls/{call.id}/listen?background=2").status_code == 400


def test_rest_listen_accepts_the_first_poll_mark(api):
    call = new_call(api)
    ws, _, _ = joined(api, call)
    with ws:
        answer(api, ws, call)
        r = api.c.get(f"/v1/calls/{call.id}/listen?after=0&wait=0&background=1&fresh=1")
        assert (r.status_code, r.json()["status"]) == (200, "silence")
        assert api.registry.get(call.id).background is True
        assert api.c.get(f"/v1/calls/{call.id}/listen?background=1&fresh=2").status_code == 400
