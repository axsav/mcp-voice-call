import pytest
from mvc_server.config import Settings
from mvc_server.turns import FRAME_BYTES, TurnDetector

SPEECH, SILENCE = 0.9, 0.0
FRAME = b"\x00" * FRAME_BYTES

def run(d, prob, ms):
    return [t for t in (d.feed(FRAME, prob) for _ in range(ms // 20)) if t]

def test_a_turn_ends_after_900_ms_of_silence():
    d = TurnDetector(Settings())
    assert run(d, SPEECH, 1000) == [] and run(d, SILENCE, 880) == []
    (turn,) = run(d, SILENCE, 20)
    assert 1000 <= turn.duration_ms <= 1400 and turn.endpoint_ms == 900
    assert len(turn.audio) == turn.duration_ms // 20 * FRAME_BYTES

def test_speech_shorter_than_250_ms_is_ignored():
    d = TurnDetector(Settings())
    run(d, SPEECH, 200)
    assert run(d, SILENCE, 2000) == [] and d.speaking_ms == 0

def test_speaking_ms_counts_confirmed_speech_only():
    d = TurnDetector(Settings())
    run(d, SPEECH, 240); assert d.speaking_ms == 0
    run(d, SPEECH, 60);  assert d.speaking_ms >= 300

def test_a_pause_shorter_than_the_window_does_not_end_the_turn():
    d = TurnDetector(Settings())
    run(d, SPEECH, 600)
    assert run(d, SILENCE, 800) == []
    run(d, SPEECH, 400)
    (turn,) = run(d, SILENCE, 900)
    assert turn.duration_ms >= 1800

def test_an_utterance_is_cut_at_60_s_and_continues():
    d = TurnDetector(Settings())
    (cut,) = run(d, SPEECH, 60_200)
    assert (cut.duration_ms, cut.endpoint_ms) == (60_000, 0)
    (rest,) = run(d, SILENCE, 900)
    assert rest.duration_ms >= 200

def test_tap_to_talk_defines_the_turn_exactly():
    d = TurnDetector(Settings())
    assert d.talk(True) is None
    assert run(d, SILENCE, 3000) == []
    turn = d.talk(False)
    assert (turn.duration_ms, turn.endpoint_ms) == (3000, 0)

def test_releasing_without_audio_gives_no_turn():
    d = TurnDetector(Settings())
    d.talk(True)
    assert d.talk(False) is None

def test_a_wrong_size_frame_is_rejected():
    with pytest.raises(ValueError):
        TurnDetector(Settings()).feed(b"\x00" * 100, SPEECH)

def test_a_shorter_end_silence_ends_an_open_turn_on_the_next_frame():
    d = TurnDetector(Settings())
    assert run(d, SPEECH, 1000) == [] and run(d, SILENCE, 700) == []
    d.set_end_silence(600)
    (turn,) = run(d, SILENCE, 20)
    assert turn.endpoint_ms == 720 and turn.duration_ms >= 1000 + 200       # the speech and the tail are kept
    assert d.feed(FRAME, SILENCE) is None

def test_a_longer_end_silence_keeps_the_turn_open():
    d = TurnDetector(Settings())
    assert run(d, SPEECH, 1000) == [] and run(d, SILENCE, 800) == []
    d.set_end_silence(1500)
    assert run(d, SILENCE, 680) == []                                       # 1480 ms of silence so far
    (turn,) = run(d, SILENCE, 20)
    assert turn.endpoint_ms == 1500

def test_end_silence_is_ignored_while_talk_is_held():
    d = TurnDetector(Settings())
    d.talk(True)
    d.set_end_silence(600)
    assert run(d, SILENCE, 2000) == []
    assert d.talk(False).duration_ms == 2000

def test_a_zero_end_silence_still_needs_one_silent_frame():
    d = TurnDetector(Settings())
    assert run(d, SPEECH, 1000) == []
    d.set_end_silence(0)
    (turn,) = run(d, SILENCE, 20)
    assert turn.duration_ms >= 1000


def test_speech_runs_too_short_for_a_turn_are_counted():
    d = TurnDetector(Settings())
    run(d, SPEECH, 200); run(d, SILENCE, 200)
    run(d, SPEECH, 100); run(d, SILENCE, 200)
    assert (d.short_runs, d.longest_short_ms) == (2, 200)
    run(d, SPEECH, 400); run(d, SILENCE, 1000)  # a real turn is not a short run
    assert (d.short_runs, d.longest_short_ms) == (2, 200)
    d.reset()
    assert d.short_runs == 2  # the count is for the whole call


def test_passed_over_runs_are_handed_out_once_with_their_length_and_a_trace():
    d = TurnDetector(Settings())
    run(d, SILENCE, 600)
    run(d, SPEECH, 200); run(d, SILENCE, 280)
    assert d.take_passed_over() == []          # the frames after the run have not all come yet
    run(d, SILENCE, 120)
    ((ms, loud, trace),) = d.take_passed_over()
    assert (ms, loud) == (200, 0.0) and d.take_passed_over() == []
    # the speech probability of each frame: 500 ms up to the run's end, 300 ms after it
    assert trace == (0.0,) * 14 + (0.9,) * 10 + (0.0,) * 16


def test_two_runs_close_together_each_get_their_trace():
    d = TurnDetector(Settings())
    run(d, SILENCE, 600)
    run(d, SPEECH, 140); run(d, SILENCE, 200); run(d, SPEECH, 220); run(d, SILENCE, 500)
    assert [(ms, len(trace)) for ms, _loud, trace in d.take_passed_over()] == [(140, 40), (220, 40)]


def test_level_is_the_root_mean_square_in_percent():
    from mvc_server.turns import level
    assert level(b"") == 0.0 and level(b"\x00\x00" * 100) == 0.0
    assert level((16384).to_bytes(2, "little", signed=True) * 100) == pytest.approx(50.0)


def feed(d, probs):
    return [t for t in (d.feed(FRAME, float(p)) for p in probs.split()) if t]

# Speech probabilities, a 20 ms frame each, recorded on real calls: short words that went unheard while speech had
# to be unbroken for 250 ms, and noises that must still open no turn.
CATS = ("0.02 0.62 0.62 1.00 1.00 1.00 1.00 1.00 1.00 1.00 1.00 0.78 0.42 0.42 0.07 0.07 0.01 0.01 0.01 0.44 0.89 "
        "0.89 0.91 0.91 0.96 0.95 0.95 0.92 0.84 0.84 0.69 0.69 0.44 0.20 0.20 0.13 0.09 0.09 0.03 0.03 0.01")
IT = ("0.24 0.96 0.96 1.00 1.00 1.00 0.99 0.99 0.95 0.59 0.59 0.12 0.03 0.03 0.52 0.52 0.72 0.83 0.83 0.72 0.68 "
      "0.68 0.42 0.42 0.29 0.24 0.24 0.11 0.03 0.03 0.01")
UP = ("0.10 0.88 0.88 0.97 0.99 0.99 1.00 1.00 1.00 0.99 0.99 0.87 0.39 0.39 0.07 0.44 0.44 0.60 0.60 0.54 0.40 "
      "0.40 0.24 0.09 0.09 0.05 0.05 0.03")
STOP = ("0.35 0.35 1.00 1.00 1.00 1.00 1.00 1.00 0.99 0.99 0.88 0.88 0.32 0.84 0.84 0.87 0.71 0.71 0.34 0.34 0.28 "
        "0.17 0.17 0.10 0.03 0.03 0.01")
YEP = "0.07 0.97 0.97 0.99 1.00 1.00 0.99 0.99 0.98 0.95 0.95 0.72 0.19 0.19 0.02 0.02 0.01 0.00"
PAPER = "0.12 0.56 0.98 0.98 0.99 1.00 1.00 0.99 0.99 0.96 0.95 0.95 0.88 0.44 0.44 0.20 0.20 0.17 0.19 0.19 0.11"
THROAT = "0.06 0.32 0.32 0.46 0.46 0.48 0.77 0.77 0.63 0.57 0.57 0.27 0.27 0.65 0.50 0.50 0.30 0.25 0.25 0.16"

@pytest.mark.parametrize("word", [CATS, IT, UP, STOP])
def test_a_short_word_whose_sound_dips_in_the_middle_opens_a_turn(word):
    d = TurnDetector(Settings())
    run(d, SILENCE, 400)
    assert feed(d, word) == []
    (turn,) = run(d, SILENCE, 900)
    assert turn.duration_ms >= 400 and d.short_runs == 0

@pytest.mark.parametrize("sound", [YEP, PAPER, THROAT])
def test_one_short_burst_opens_no_turn(sound):
    d = TurnDetector(Settings())
    run(d, SILENCE, 400)
    assert feed(d, sound) == [] and run(d, SILENCE, 2000) == []
    assert d.short_runs == 1 and d.speaking_ms == 0

def test_the_dip_may_last_160_ms_and_no_longer():
    d = TurnDetector(Settings())
    run(d, SPEECH, 140); run(d, SILENCE, 160); run(d, SPEECH, 100)
    assert d.speaking_ms == 0                  # 240 ms of speech so far
    run(d, SPEECH, 20)
    assert d.speaking_ms == 260 and d.short_runs == 0
    d = TurnDetector(Settings())
    run(d, SPEECH, 140); run(d, SILENCE, 180); run(d, SPEECH, 240)
    assert d.speaking_ms == 0 and d.short_runs == 1   # the count started again after the longer pause

def test_the_turn_keeps_the_audio_from_before_the_dip():
    d = TurnDetector(Settings())
    run(d, SILENCE, 400)
    run(d, SPEECH, 140); run(d, SILENCE, 100); run(d, SPEECH, 200)
    (turn,) = run(d, SILENCE, 900)
    assert turn.duration_ms == 200 + 140 + 100 + 200 + 200   # pre-roll, both pieces with the dip, tail

def test_a_gap_of_zero_asks_for_unbroken_speech():
    d = TurnDetector(Settings(speech_gap_ms=0))
    run(d, SPEECH, 200); run(d, SILENCE, 20); run(d, SPEECH, 200); run(d, SILENCE, 20)
    assert d.speaking_ms == 0 and d.short_runs == 2
