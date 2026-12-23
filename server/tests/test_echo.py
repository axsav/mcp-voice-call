from mvc_server.echo import SpokenLog, is_echo, words


def test_words_lowercases_and_strips_punctuation():
    assert words("Okay, I'll stop. Now!") == ["okay", "ill", "stop", "now"]


def test_a_curly_apostrophe_is_dropped_like_a_straight_one():
    assert words("I\u2019ll stop") == ["ill", "stop"]


def test_a_long_transcript_of_the_playing_sentence_is_echo():
    assert is_echo("found three files in the folder", "I found three files in the folder.", "I found three files in the folder.")


def test_a_number_written_differently_is_still_echo():
    assert is_echo("I found three files", "I found 3 files.", "I found 3 files.")


def test_the_users_own_sentence_over_speech_is_not_echo():
    assert not is_echo("wait not that file please", "I found three files in the folder.", "I found three files in the folder.")


def test_a_short_reply_is_kept_unless_the_playing_sentence_has_it():
    assert not is_echo("stop", "Then it will run.", "We stop the server. Then it will run.")
    assert is_echo("run", "Then it will run.", "Then it will run.")


def test_an_empty_transcript_is_never_echo():
    assert not is_echo("  ...  ", "One.", "One.")


def test_spoken_log_matches_overlapping_sentences_and_the_one_before():
    log = SpokenLog(horizon_s=65)
    log.add(0.0, 1.0, "One.", 0.0); log.add(1.0, 2.0, "Two.", 1.0); log.add(2.0, 3.0, "Three.", 2.0)
    assert log.match(2.1, 2.5, 0.3) == ("Three.", "Two. Three.")
    assert log.match(3.2, 3.6, 0.3) == ("Three.", "Two. Three.")   # inside the guard after the end
    assert log.match(3.4, 3.6, 0.3) == ("", "")


def test_cut_drops_what_never_played():
    log = SpokenLog(horizon_s=65)
    log.add(0.0, 1.0, "One.", 0.0); log.add(1.0, 2.0, "Two.", 1.0)
    log.cut(0.5)
    assert log.match(1.2, 1.5, 0.3) == ("", "")
    assert log.match(0.6, 0.7, 0.3) == ("One.", "One.")


def test_old_sentences_fall_out_after_the_horizon():
    log = SpokenLog(horizon_s=10)
    log.add(0.0, 1.0, "Old.", 0.0); log.add(20.0, 21.0, "New.", 20.0)
    assert log.match(0.0, 1.0, 0.3) == ("", "")


def test_the_tail_of_an_earlier_say_survives_a_later_say():
    log = SpokenLog(horizon_s=65)
    log.add(0.0, 1.0, "A.", 0.0); log.add(5.0, 6.0, "B.", 5.0)
    assert log.match(1.1, 1.2, 0.3) == ("A.", "A.")


def test_a_gap_smaller_than_the_guard_ends_the_tail_at_the_next_sentence():
    log = SpokenLog(horizon_s=65)
    log.add(0.0, 1.0, "A.", 0.0); log.add(1.1, 2.0, "B.", 1.1)
    assert log.match(1.05, 1.08, 0.3) == ("A.", "A.")
    assert log.match(1.12, 1.15, 0.3) == ("B.", "A. B.")   # "A." is only the sentence before, in `around`


def test_a_long_say_logged_at_once_keeps_its_early_sentences():
    log = SpokenLog(horizon_s=10)
    for i in range(40):                                  # synthesis runs ahead of playback: all logged at time 0
        log.add(2.0 * i, 2.0 * i + 2, f"Sentence {i}.", 0.0)
    assert log.match(4.5, 5.0, 0.3)[0] == "Sentence 2."


ECHO = "I found three files in the folder."


def test_an_echo_with_the_users_words_after_it_is_not_echo():
    assert not is_echo(ECHO + " wait stop", ECHO, ECHO)


def test_an_echo_with_one_garbled_word_is_still_echo():
    assert is_echo("I found tree files in the folder.", ECHO, ECHO)


def test_one_extra_word_over_an_echo_is_a_known_limit():
    cue = "Stopped. What should I do instead?"
    assert is_echo("should I do instead no", cue, cue)


def test_hindi_heard_back_is_echo_and_a_different_hindi_sentence_is_not():
    playing = "मैं तीन फाइलें मिलीं हैं यहाँ।"
    assert is_echo("मैं तीन फाइलें मिलीं हैं यहाँ", playing, playing)
    assert not is_echo("कृपया दूसरा काम शुरू कीजिए अभी", playing, playing)
