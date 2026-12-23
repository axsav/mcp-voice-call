import pytest
from mvc_server.choices import BEAMS, LONG_PACE_MS, PACES, SHORT_PACE_MS, SPEEDS, SpeechChoices


def test_defaults():
    c = SpeechChoices()
    assert c.as_dict() == {"speed": "normal", "pace": "normal", "listening": "accurate"}
    assert (c.speed_factor(), c.end_silence_ms(900), c.beam()) == (1.0, 900, 5)

@pytest.mark.parametrize("name, factor", [("slow", 0.85), ("normal", 1.0), ("fast", 1.2)])
def test_every_speed_sets_and_maps(name, factor):
    c = SpeechChoices()
    assert c.set("speed", name) is True and c.speed == name and c.speed_factor() == factor
    assert SPEEDS[name] == factor

@pytest.mark.parametrize("name, ms", [("short", 600), ("normal", 900), ("long", 1500)])
def test_every_pace_sets_and_maps(name, ms):
    c = SpeechChoices()
    assert c.set("pace", name) is True and c.pace == name and c.end_silence_ms(900) == ms
    assert (SHORT_PACE_MS, LONG_PACE_MS, PACES) == (600, 1500, ("short", "normal", "long"))

@pytest.mark.parametrize("name, beam", [("fast", 1), ("accurate", 5)])
def test_every_listening_choice_sets_and_maps(name, beam):
    c = SpeechChoices()
    assert c.set("listening", name) is True and c.listening == name and c.beam() == beam
    assert BEAMS[name] == beam

def test_the_normal_pace_follows_the_given_end_silence():
    assert SpeechChoices().end_silence_ms(1200) == 1200

@pytest.mark.parametrize("setting, value", [
    ("volume", "slow"), ("speed", "turbo"), ("speed", "long"), ("pace", "fast"), ("listening", "slow"),
    (None, "slow"), ("speed", None), ("speed", 5), ("speed", ["slow"]), (["speed"], "slow"), ({}, {}),
    ("speed", "x" * 10_000), ("x" * 10_000, "slow"), ("speed", "SLOW"),
])
def test_anything_else_is_refused_and_changes_nothing(setting, value):
    c = SpeechChoices()
    assert c.set(setting, value) is False
    assert c == SpeechChoices()
