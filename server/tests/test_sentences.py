from mvc_server.sentences import split_sentences


def test_splits_after_sentence_ends_but_not_inside_numbers():
    assert split_sentences("Okay. I'll check 3.5 GB first! Call you back?") == ["Okay.", "I'll check 3.5 GB first!", "Call you back?"]

def test_blank_text_has_no_sentences():
    assert split_sentences("  \n ") == []

def test_long_unpunctuated_text_is_split_at_spaces():
    text = ("word " * 199).strip()                     # 994 chars, no full stop
    parts = split_sentences(text)
    assert all(len(p) <= 200 for p in parts) and " ".join(parts) == text and len(parts) >= 5

def test_a_piece_with_no_letter_or_digit_is_left_out():
    assert split_sentences("Okay. ... Next. -") == ["Okay.", "Next."]
    assert split_sentences("Šta? ?! Đak. 42.") == ["Šta?", "Đak.", "42."]       # Serbian letters and digits count


def test_the_hindi_danda_ends_a_sentence_with_or_without_a_space():
    assert split_sentences("पहला वाक्य। दूसरा वाक्य।") == ["पहला वाक्य।", "दूसरा वाक्य।"]
    assert split_sentences("पहला वाक्य।दूसरा वाक्य।") == ["पहला वाक्य।", "दूसरा वाक्य।"]
