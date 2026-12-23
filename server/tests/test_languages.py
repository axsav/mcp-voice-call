from mvc_server.languages import (
    ESCAPE_CUE,
    PREVIEW_TEXT,
    QUIET_FAREWELL,
    next_reply_language,
    normalise,
    speakable,
    voice_language,
    word_count,
)


def test_voice_language():
    assert voice_language("bf_emma") == "en" and voice_language("pm_alex") == "pt"
    assert voice_language("xx") is None


def test_normalise():
    assert [normalise(c) for c in ("IT", "it-IT", "pt_BR", "en")] == ["it", "it", "pt", "en"]


def test_speakable_keeps_listening_order_and_falls_back_to_english():
    assert speakable(("sr", "it", "en"), frozenset({"en", "it"})) == ("it", "en")
    assert speakable(("sr",), frozenset({"en", "it"})) == ("en",)


def test_reply_language_rules():
    sp = ("en", "it")
    assert next_reply_language("en", "come stai oggi amico", "it", sp) == "it"
    assert next_reply_language("it", "OK", "en", sp) == "it"                    # fewer than 3 words
    assert next_reply_language("it", "kako si danas prijatelju", "sr", sp) == "en"  # 3+ words, not speakable → first


def test_word_count_counts_hindi_words():
    assert word_count("मैं ठीक हूँ") == 3


def test_every_language_has_its_texts():
    for table in (PREVIEW_TEXT, ESCAPE_CUE, QUIET_FAREWELL):
        assert set(table) == {"en", "es", "fr", "hi", "it", "pt"}
    assert ESCAPE_CUE["en"] == "Stopped. What should I do instead?"
