import pytest

pytestmark = pytest.mark.models

def test_silence_is_not_speech_and_the_state_survives_frames():
    from mvc_server.vad import SileroVad
    v = SileroVad()
    probs = [v.prob(b"\x00" * 640) for _ in range(50)]
    assert all(0.0 <= p <= 1.0 for p in probs) and max(probs[5:]) < 0.2
