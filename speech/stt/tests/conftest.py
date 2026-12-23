import os

import pytest

os.environ["MVC_SKIP_LOAD"] = "1"

# a fixed, small stand-in for faster_whisper.tokenizer._LANGUAGE_CODES: the dev environment has no faster-whisper
FAKE_CODES = ("en", "de", "sr", "hr", "bs", "ru", "fr")


@pytest.fixture(autouse=True)
def whisper_codes(monkeypatch):
    from app import server

    monkeypatch.setattr(server, "whisper_languages", lambda: frozenset(FAKE_CODES))
