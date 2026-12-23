import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import smoke


def test_whole_sentence_scores_nine():
    assert smoke.matched("The quick brown fox jumps over the lazy dog.") == 9


def test_fox_and_dog_missing_still_passes():
    assert smoke.matched("the quick brown jumps over the lazy") == 7 >= smoke.NEEDED


def test_six_of_nine_fails():
    assert smoke.matched("the quick brown jumps over") == 5
    assert smoke.matched("quick brown jumps over the lazy") == 6 < smoke.NEEDED


def test_a_repeated_word_counts_once_per_occurrence_heard():
    assert smoke.matched("the the the") == 2
