import json

import numpy as np
import pytest
from app.engine_ov import COMMA_CUT, MAX_PHONEMES, MAX_PIECE, OpenVinoSynth, phoneme_parts, pieces


def _words(n: int, word: str = "word") -> str:
    """A run of words, exactly n characters long, with no comma or semicolon."""
    return (f"{word} " * n)[:n].rstrip().ljust(n, "x")


# --- cutting -----------------------------------------------------------------

def test_the_limits():
    assert (MAX_PIECE, COMMA_CUT, MAX_PHONEMES) == (200, 100, 510)


def test_sentences_are_split_at_their_ends():
    assert list(pieces("One. Two! Three?")) == ["One.", "Two!", "Three?"]


def test_a_decimal_point_ends_no_sentence():
    assert list(pieces("3.5 is fine.")) == ["3.5 is fine."]


@pytest.mark.parametrize("text", ["...", " - ", "", "?! ..."])
def test_text_with_nothing_to_speak_yields_nothing(text):
    assert list(pieces(text)) == []


def test_the_hindi_danda_ends_a_sentence_without_a_space():
    assert list(pieces("Ek\u0964Do\u0964 Teen")) == ["Ek\u0964", "Do\u0964", "Teen"]


def test_newlines_inside_a_sentence_do_not_split_it():
    # the call server splits the same way, so the two never disagree on where a sentence ends
    assert list(pieces("One\ntwo. Three")) == ["One\ntwo.", "Three"]


def test_a_long_sentence_is_cut_after_its_comma():
    head = _words(59) + ","
    sentence = head + " " + _words(150 - len(head) - 1)
    assert len(sentence) == 150 and sentence[59] == ","
    out = list(pieces(sentence))
    assert out == [head, sentence[61:]]
    assert all(len(p) <= COMMA_CUT for p in out)


def test_a_semicolon_cuts_too():
    head = _words(79) + ";"
    sentence = head + " " + _words(120 - len(head) - 1)
    assert list(pieces(sentence)) == [head, sentence[81:]]


def test_a_comma_inside_a_number_is_no_cut():
    sentence = "It costs 1,000,000 " + _words(130)
    assert list(pieces(sentence)) == [sentence]


def test_a_sentence_up_to_200_without_comma_stays_whole():
    for n in (150, 200):
        sentence = _words(n)
        assert list(pieces(sentence)) == [sentence]


def test_a_sentence_whose_only_comma_is_past_100_is_cut_there():
    head = _words(119) + ","
    sentence = head + " " + _words(150 - len(head) - 1)
    assert len(sentence) == 150 and sentence[119] == ","
    assert list(pieces(sentence)) == [head, sentence[121:]]


def test_past_100_the_first_comma_is_the_cut():
    sentence = _words(119) + ", " + _words(58) + ", " + _words(69)
    assert len(sentence) == 250
    assert list(pieces(sentence)) == [sentence[:120], sentence[121:180], sentence[181:]]


def test_a_comma_within_100_wins_over_one_past_it():
    sentence = _words(79) + ", " + _words(58) + ", " + _words(30)
    out = list(pieces(sentence))
    assert out[0] == sentence[:80] and " ".join(out) == sentence


def test_a_sentence_of_100_is_never_cut():
    sentence = _words(49) + ", " + _words(49)
    assert len(sentence) == 100 and list(pieces(sentence)) == [sentence]


def test_a_comma_past_200_does_not_count_for_the_first_cut():
    sentence = _words(210) + ", " + _words(30)
    out = list(pieces(sentence))
    assert len(out[0]) <= MAX_PIECE and not out[0].endswith(",") and " ".join(out) == sentence


def test_a_long_sentence_without_comma_is_cut_at_spaces_and_loses_nothing():
    sentence = _words(450)
    out = list(pieces(sentence))
    assert len(out) > 2 and all(len(p) <= MAX_PIECE for p in out)
    assert " ".join(out) == sentence


def test_a_word_longer_than_200_is_cut_hard():
    out = list(pieces("x" * 450))
    assert out == ["x" * 200, "x" * 200, "x" * 50]


def test_commas_every_30_characters_keep_every_piece_within_100():
    sentence = " ".join(_words(28) + "," for _ in range(10))
    assert len(sentence) == 299
    out = list(pieces(sentence))
    assert all(len(p) <= COMMA_CUT for p in out) and all(p.endswith(",") for p in out)
    assert " ".join(out) == sentence


def test_over_200_with_a_comma_past_100_cuts_at_that_comma():
    sentence = _words(149) + ", " + _words(99)
    assert len(sentence) == 250
    out = list(pieces(sentence))
    assert out == [sentence[:150], sentence[151:]]


def test_misaki_is_kept_from_logging_text(monkeypatch):
    import sys
    import types

    from app import engine_ov

    disabled = []
    loguru = types.ModuleType("loguru")
    loguru.logger = types.SimpleNamespace(disable=disabled.append)
    espeak = types.ModuleType("misaki.espeak")
    espeak.EspeakG2P = lambda language: (lambda text: (f"{language}:{text}", None))
    misaki = types.ModuleType("misaki")
    misaki.espeak = espeak
    monkeypatch.setitem(sys.modules, "loguru", loguru)
    monkeypatch.setitem(sys.modules, "misaki", misaki)
    monkeypatch.setitem(sys.modules, "misaki.espeak", espeak)
    assert engine_ov._phonemiser("es")("Hola.") == "es:Hola."
    assert disabled == ["misaki"]
    monkeypatch.setitem(sys.modules, "loguru", None)  # an image without loguru: nothing to quiet, no failure
    assert engine_ov._phonemiser("it")("Ciao.") == "it:Ciao."


def test_cutting_keeps_every_character_of_a_mixed_sentence():
    sentence = _words(130) + ", " + _words(40) + "; " + _words(250) + ", " + _words(20)
    out = list(pieces(sentence))
    assert all(len(p) <= MAX_PIECE for p in out) and " ".join(out) == sentence


def test_short_phonemes_are_one_part():
    assert list(phoneme_parts("a" * 400)) == ["a" * 400]


def test_long_phonemes_are_cut_at_spaces():
    phonemes = " ".join(["abcdefghi"] * 120)
    assert len(phonemes) == 1199
    out = list(phoneme_parts(phonemes))
    assert len(out) == 3 and all(len(p) <= MAX_PHONEMES for p in out)
    assert " ".join(out) == phonemes


def test_long_phonemes_without_spaces_are_cut_at_510():
    assert list(phoneme_parts("a" * 1200)) == ["a" * 510, "a" * 510, "a" * 180]


def test_no_phonemes_are_no_part():
    assert list(phoneme_parts("")) == []


# --- the synthesiser, with the model and the phonemisers replaced -------------

VOCAB = {" ": 16, ".": 4, "a": 43, "b": 44, "w": 65, "n": 56, "ʌ": 138}


class FakeModel:
    """Records the token ids, the style row (each row of the test packs holds its own index) and the speed."""

    def __init__(self, synth_lock=None):
        self.calls, self.lock = [], synth_lock

    def __call__(self, ids, style, speed):
        assert style.shape == (1, 256)
        self.calls.append((list(ids), int(style[0, 0]), speed, self.lock is not None and self.lock.locked()))
        return np.zeros(240, np.float32)


class FakePhonemisers:
    """One phonemiser per language, each recording what it is given; the phonemes are `said` or "wʌn"."""

    def __init__(self, said=None):
        self.made, self.heard, self.said, self.lock = [], [], said, None

    def __call__(self, language):
        self.made.append(language)

        def phonemise(text):
            self.heard.append((language, text, self.lock is not None and self.lock.locked()))
            return self.said if self.said is not None else "wʌn"
        return phonemise


def _model_dir(tmp_path, voices=("af_heart", "ef_dora"), rows=510):
    (tmp_path / "voices").mkdir()
    (tmp_path / "config.json").write_text(json.dumps({"vocab": VOCAB}), encoding="utf-8")
    for voice in voices:
        np.repeat(np.arange(rows, dtype=np.float32), 256).tofile(tmp_path / "voices" / f"{voice}.bin")
    return tmp_path


def _synth(tmp_path, said=None, rows=510):
    phonemisers, model = FakePhonemisers(said), FakeModel()
    synth = OpenVinoSynth(_model_dir(tmp_path, rows=rows), ("af_heart", "ef_dora"), 4, "",
                          phonemiser=phonemisers, model=model)
    return synth, phonemisers, model


def test_the_synth_runs_on_the_cpu():
    assert OpenVinoSynth.device == "cpu"


def test_each_sentence_is_one_model_call_in_order(tmp_path):
    synth, phonemisers, model = _synth(tmp_path)
    out = list(synth.stream("One. Two.", "af_heart"))
    assert len(out) == 2 and all(a.dtype == np.float32 and a.shape == (240,) for a in out)
    assert [t for _, t, _ in phonemisers.heard] == ["One.", "Two."]
    assert len(model.calls) == 2


def test_the_speed_reaches_the_model(tmp_path):
    synth, _, model = _synth(tmp_path)
    list(synth.stream("One.", "af_heart", 0.85))
    assert [speed for _, _, speed, _ in model.calls] == [0.85]


def test_the_ids_start_and_end_with_0(tmp_path):
    synth, _, model = _synth(tmp_path, said="wʌn")
    list(synth.stream("One.", "af_heart"))
    assert model.calls[0][0] == [0, 65, 138, 56, 0]


def test_a_phoneme_outside_the_vocabulary_is_dropped_and_the_style_counts_the_kept_ones(tmp_path):
    synth, _, model = _synth(tmp_path, said="aXbZZ")
    list(synth.stream("Odd.", "af_heart"))
    ids, row, _, _ = model.calls[0]
    assert ids == [0, 43, 44, 0] and row == 1  # two kept phonemes: row 2 - 1


def test_a_piece_with_only_unknown_phonemes_is_skipped(tmp_path):
    synth, _, model = _synth(tmp_path, said="XYZ")
    assert list(synth.stream("Odd.", "af_heart")) == [] and model.calls == []


@pytest.mark.parametrize("said", [" ", "   ", " X ", " " * 600])
def test_a_phoneme_part_of_only_spaces_is_skipped(tmp_path, said):
    synth, _, model = _synth(tmp_path, said=said)
    assert list(synth.stream("Odd.", "af_heart")) == [] and model.calls == []


def test_the_style_row_never_runs_past_the_voice_pack(tmp_path):
    synth, _, model = _synth(tmp_path, said="a" * 300, rows=100)
    list(synth.stream("Long.", "af_heart"))
    assert model.calls[0][1] == 99


def test_phonemes_beyond_the_context_are_spoken_in_parts(tmp_path):
    synth, _, model = _synth(tmp_path, said=" ".join(["abab"] * 250))  # 1249 phonemes, as a long number gives
    out = list(synth.stream("Twelve.", "af_heart"))
    assert len(out) == 3 == len(model.calls)
    assert all(len(ids) <= MAX_PHONEMES + 2 and row == len(ids) - 3 for ids, row, _, _ in model.calls)


def test_the_voice_letter_picks_the_phonemiser(tmp_path):
    synth, phonemisers, _ = _synth(tmp_path)
    assert sorted(phonemisers.made) == ["en-us", "es"]
    list(synth.stream("Hola.", "ef_dora"))
    list(synth.stream("Hi.", "af_heart"))
    assert [(language, text) for language, text, _ in phonemisers.heard] == [("es", "Hola."), ("en-us", "Hi.")]


def test_the_style_comes_from_the_voice_asked_for(tmp_path):
    model_dir = _model_dir(tmp_path)
    np.full(510 * 256, 7, np.float32).tofile(model_dir / "voices" / "ef_dora.bin")
    model = FakeModel()
    synth = OpenVinoSynth(model_dir, ("af_heart", "ef_dora"), 4, "", phonemiser=FakePhonemisers(), model=model)
    list(synth.stream("Hola.", "ef_dora"))
    list(synth.stream("Hi.", "af_heart"))
    assert [row for _, row, _, _ in model.calls] == [7, 2]


def test_the_lock_is_held_for_phonemes_and_model_and_free_between_pieces(tmp_path):
    synth, phonemisers, model = _synth(tmp_path)
    phonemisers.lock = model.lock = synth._lock
    chunks = synth.stream("One. Two.", "af_heart")
    next(chunks)
    assert not synth._lock.locked()  # another request may take its turn here
    list(chunks)
    assert all(held for _, _, held in phonemisers.heard) and all(held for *_, held in model.calls)


def test_a_word_the_phonemiser_prints_stays_out_of_the_output(tmp_path, capsys):
    def noisy(letter):
        def phonemise(text):
            print("TODO:NUM", text)  # misaki does this for a number it cannot read
            return "ab"
        return phonemise

    synth = OpenVinoSynth(_model_dir(tmp_path), ("af_heart",), 4, "", phonemiser=noisy, model=FakeModel())
    assert len(list(synth.stream("A private sentence.", "af_heart"))) == 1
    captured = capsys.readouterr()
    assert "private" not in captured.out and "private" not in captured.err
