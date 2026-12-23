import asyncio

import pytest
from mvc_server.config import Settings
from mvc_server.registry import CallExists, CallRegistry, TooManyCalls

KW = {"caller": "agent · test", "reason": None, "languages": ("en", "de"), "ring_timeout_s": 120,
      "quiet_timeout_s": 120}

def test_max_live_calls_at_most_and_ended_calls_free_a_slot():
    r = CallRegistry(Settings(max_live_calls=2))
    a = r.create("a", **KW); r.create("b", **KW)
    with pytest.raises(TooManyCalls): r.create("c", **KW)
    a.end("hangup")
    assert r.live() == 1 and r.create("c", **KW).id == "c"

def test_ids_are_unique_and_unknown_ids_are_none():
    r = CallRegistry(Settings(max_live_calls=2)); r.create("a", **KW)
    with pytest.raises(CallExists): r.create("a", **KW)
    assert r.get("zzz") is None and r.get("a").status == "ringing"

async def test_the_reaper_survives_a_tick_that_raises(caplog):
    reg = CallRegistry(Settings(max_live_calls=2)); bad = reg.create("bad", **KW); good = reg.create("good", **KW)
    ticks = []
    bad.tick = lambda: 1 / 0
    good.tick = lambda: ticks.append(1)
    reaper = asyncio.create_task(reg.run_reaper(interval=0.01))
    await asyncio.sleep(0.1)
    reaper.cancel()
    assert len(ticks) >= 2          # the good call was still ticked, round after round, although the bad one raised each time
    assert {getattr(r, "call_id", None) for r in caplog.records if "tick failed" in r.getMessage()} == {"bad"}


def test_one_live_call():
    r = CallRegistry(Settings(max_live_calls=1))
    a = r.create("a", **KW)
    with pytest.raises(TooManyCalls): r.create("b", **KW)
    a.end("hangup")
    assert r.create("b", **KW).id == "b"


async def test_the_reaper_logs_a_call_it_ends_with_the_reason(caplog):
    caplog.set_level("INFO")
    now = [0.0]
    reg = CallRegistry(Settings(max_live_calls=2), clock=lambda: now[0])
    call = reg.create("c", **{**KW, "ring_timeout_s": 5})
    now[0] = 6.0
    reaper = asyncio.create_task(reg.run_reaper(interval=0.01))
    await asyncio.sleep(0.05)
    reaper.cancel()
    assert call.status == "ended"
    lines = [r for r in caplog.records if getattr(r, "call_id", None) == "c" and "ended" in r.getMessage()]
    assert len(lines) == 1 and "ring_timeout" in lines[0].getMessage()


def test_for_session_finds_the_live_call_bound_to_it_and_ignores_ended_ones():
    r = CallRegistry(Settings(max_live_calls=2))
    a = r.create("a", **KW)
    assert r.for_session("s1") is None
    a.bind("s1")
    assert r.for_session("s1") is a and r.for_session("s2") is None
    a.end("hangup")
    assert r.for_session("s1") is None


def test_registry_for_owner_ignores_ended_calls():
    r = CallRegistry(Settings(max_live_calls=2))
    a = r.create("a", owner_pid=4242, key_name="local", **KW)
    assert r.for_owner("local", 4242) is a and r.for_owner("local", 1) is None
    a.end("hangup")
    assert r.for_owner("local", 4242) is None


def test_for_owner_matches_key_and_pid():
    r = CallRegistry(Settings(max_live_calls=2))
    mine = r.create("a", owner_pid=42, key_name="laptop", **KW)
    local = r.create("b", owner_pid=42, key_name="local", **KW)
    assert r.for_owner("local", 42) is local and r.for_owner("laptop", 42) is mine
    assert r.for_owner("other", 42) is None


def test_get_and_for_session_are_scoped_to_the_key_when_one_is_given():
    r = CallRegistry(Settings(max_live_calls=2))
    a = r.create("a", key_name="laptop", **KW)
    a.bind("s1")
    assert r.get("a") is a and r.get("a", "laptop") is a and r.get("a", "local") is None
    assert r.for_session("s1", "laptop") is a and r.for_session("s1", "local") is None


def test_create_passes_the_speakable_languages_and_voices_through():
    r = CallRegistry(Settings())
    call = r.create("a", **KW, speakable=("it", "en"), voices={"en": "af_heart", "it": "if_sara"})
    assert (call.speakable, call.voices, call.reply_language) == (("it", "en"), {"en": "af_heart", "it": "if_sara"}, "it")
