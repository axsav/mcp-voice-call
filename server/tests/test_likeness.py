import numpy as np
import pytest
from mvc_server.likeness import LAG_S, LEAD_S, MIC_RATE, PLAYED_RATE, PlayedAudio, agent_in, bands, likeness


def voice(seconds: float, rate: int, seed: int) -> np.ndarray:
    """Speech-like sound: a new pair of pitches and a new loudness every 50-110 ms, with a pause now and then;
    different for each seed."""
    r = np.random.default_rng(seed)
    out, phase = [], 0.0
    while sum(len(x) for x in out) < seconds * rate:
        n = int(r.uniform(0.05, 0.11) * rate)
        t = np.arange(n) / rate
        if r.random() < 0.15:
            out.append(np.zeros(n, np.float32))
            continue
        low, high, loud = r.uniform(250, 900), r.uniform(1000, 3300), r.uniform(0.1, 0.5)
        sound = np.sin(2 * np.pi * low * t + phase) + r.uniform(0.3, 1.0) * np.sin(2 * np.pi * high * t)
        out.append((loud * np.hanning(n) * sound).astype(np.float32))
        phase += 1.0
    return np.concatenate(out)[:int(seconds * rate)]


def resample(x: np.ndarray, src: int, dst: int) -> np.ndarray:
    n = int(len(x) * dst / src)
    return np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x).astype(np.float32)


def played_around(agent: np.ndarray, start: float, end: float, agent_start: float = 0.0) -> np.ndarray:
    log = PlayedAudio(horizon_s=60)
    log.add(agent_start, (agent * 32767).astype("<i2").tobytes(), now=agent_start)
    return log.around(start, end)


def test_bands_has_a_row_every_10_ms_and_16_bands():
    assert bands(np.zeros(MIC_RATE, np.float32), MIC_RATE).shape == (99, 16)
    assert bands(np.zeros(100, np.float32), MIC_RATE).shape == (0, 16)


@pytest.mark.parametrize("delay_ms", [0, 120, 400, 1200])
def test_an_echo_is_found_at_its_delay_and_counts_as_the_agents_voice(delay_ms):
    agent = voice(6.0, PLAYED_RATE, seed=1)
    start, end = 2.0 + delay_ms / 1000, 3.0 + delay_ms / 1000  # the microphone hears second 2..3 of it, later
    mic = resample(agent[2 * PLAYED_RATE:3 * PLAYED_RATE], PLAYED_RATE, MIC_RATE) * 0.2  # quieter, as from a speaker
    score, peak, delay = likeness(mic, played_around(agent, start, end))
    assert score > 0.9 and abs(delay - delay_ms) <= 20
    assert agent_in(score, peak)


def test_an_echo_under_room_noise_still_counts_by_its_sharp_peak():
    agent = voice(8.0, PLAYED_RATE, seed=1)
    noise = np.random.default_rng(5).standard_normal(3 * MIC_RATE).astype(np.float32) * 0.01
    mic = resample(agent[2 * PLAYED_RATE:5 * PLAYED_RATE], PLAYED_RATE, MIC_RATE) * 0.03 + noise
    score, peak, delay = likeness(mic, played_around(agent, 2.2, 5.2))
    assert abs(delay - 200) <= 20 and agent_in(score, peak)


def test_another_voice_over_the_agent_is_not_the_agents_voice():
    agent = voice(8.0, PLAYED_RATE, seed=1)
    for seed in range(2, 12):
        user = voice(0.9, MIC_RATE, seed=seed)
        score, peak, delay = likeness(user, played_around(agent, 3.0, 3.9))
        assert not agent_in(score, peak), (seed, score, peak, delay)


def test_another_sound_over_the_agent_scores_lower_than_its_echo():
    agent, user = voice(4.0, PLAYED_RATE, seed=1), voice(1.0, MIC_RATE, seed=2)
    echo = resample(agent[PLAYED_RATE:2 * PLAYED_RATE], PLAYED_RATE, MIC_RATE) * 0.2
    other, _peak, _delay = likeness(user, played_around(agent, 1.0, 2.0))
    own, _peak, _delay = likeness(echo, played_around(agent, 1.0, 2.0))
    assert other < own - 0.2


def test_nothing_playing_or_a_turn_too_short_scores_zero():
    user = voice(1.0, MIC_RATE, seed=2)
    assert likeness(user, PlayedAudio(60).around(1.0, 2.0)) == (0.0, 0.0, 0)
    assert likeness(user[:800], played_around(voice(4.0, PLAYED_RATE, seed=1), 1.0, 1.05)) == (0.0, 0.0, 0)
    assert likeness(np.zeros(MIC_RATE, np.float32), played_around(voice(4.0, PLAYED_RATE, seed=1), 1.0, 2.0)) == (0.0, 0.0, 0)


def test_around_spans_the_search_and_places_pieces_by_their_time():
    log = PlayedAudio(horizon_s=60)
    log.add(10.0, (np.ones(PLAYED_RATE, np.float32) * 0.5 * 32767).astype("<i2").tobytes(), now=10.0)
    out = log.around(10.5, 11.5)
    assert abs(len(out) - (1.0 + LAG_S + LEAD_S) * PLAYED_RATE) <= 1
    at = round((10.0 - (10.5 - LAG_S)) * PLAYED_RATE)  # where second 10.0 falls in the window
    assert out[:at].max() == 0 and out[at + 10] == pytest.approx(0.5, abs=1e-3)
    assert out[at + PLAYED_RATE + 10:].max() == 0


def test_cut_ends_what_was_playing_and_drops_what_had_not_started():
    log = PlayedAudio(horizon_s=60)
    one = (np.ones(PLAYED_RATE, np.float32) * 0.5 * 32767).astype("<i2").tobytes()
    log.add(10.0, one, now=10.0)
    log.add(11.0, one, now=10.0)
    log.cut(10.5)
    out = log.around(10.0, 12.0)
    start = int(LAG_S * PLAYED_RATE)
    assert out[start + 10] > 0 and out[start + int(0.6 * PLAYED_RATE):].max() == 0


def test_old_audio_falls_out_after_the_horizon():
    log = PlayedAudio(horizon_s=5)
    one = (np.ones(PLAYED_RATE, np.float32) * 0.5 * 32767).astype("<i2").tobytes()
    log.add(0.0, one, now=0.0)
    log.add(20.0, one, now=20.0)
    assert log.around(0.0, 1.0).max() == 0


@pytest.mark.parametrize(("score", "peak", "expected"), [
    (0.57, 9.9, True), (0.45, 8.9, True), (0.50, 7.5, True), (0.38, 6.0, True),  # echo, as measured without cancellation
    (0.24, 7.0, True), (0.40, 11.7, True), (0.20, 7.0, True),                    # a quiet echo: a sharp peak needs less
    (0.08, 10.4, False), (0.19, 12.0, False),                                    # the user's voice peaking by chance
    (0.31, 5.3, False), (0.41, 2.7, False), (0.40, 3.4, False), (0.14, 4.0, False),  # the user's voice
    (0.37, 6.9, False), (0.60, 5.9, False), (0.0, 0.0, False),
])
def test_the_agents_voice_is_in_a_turn_by_likeness_and_peak(score, peak, expected):
    assert agent_in(score, peak) is expected
