import logging

from mvc_server import __main__ as entry
from mvc_server.config import Settings


def test_unwritable_data_folder_exits_2_with_the_fix(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("MVC_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(entry.os, "access", lambda *a, **k: False)  # the same whoever runs the test, root included
    with caplog.at_level(logging.ERROR):
        assert entry.main([]) == 2
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 1
    assert "not writable by uid" in messages[0] and "MVC_UID/MVC_GID" in messages[0]
    assert not list(tmp_path.iterdir())  # nothing was written, no key created


def test_writable_data_folder_passes(tmp_path):
    entry.check_data_dir(tmp_path / "new")  # created on the way
    assert (tmp_path / "new").is_dir()


def test_start_refused_on_bad_public_url(monkeypatch, caplog):
    monkeypatch.setenv("MVC_PUBLIC_URL", "http://x:1")
    with caplog.at_level(logging.ERROR):
        assert entry.main([]) == 2
    assert "MVC_PUBLIC_URL" in caplog.records[-1].getMessage()


def test_warns_when_bind_is_open_without_a_public_url(caplog):
    with caplog.at_level(logging.WARNING):
        entry.warn_if_open(Settings(bind="0.0.0.0:8765"))
        entry.warn_if_open(Settings(bind="127.0.0.1:8765"))
        entry.warn_if_open(Settings(bind="[::1]:8765"))
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 1 and messages[0].startswith("MVC_BIND listens beyond this computer without MVC_PUBLIC_URL")
