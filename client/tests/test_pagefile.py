import os
import stat
import sys
import time

import pytest
from mcp_voice_call import pagefile

from tests.conftest import leads_to

LINK = "http://127.0.0.1:8765/call/?popup#open.abc.def"


def _folder(tmp_path):
    (folder,) = [p for p in tmp_path.iterdir() if p.name.startswith(pagefile.PREFIX)]
    return folder


def test_the_file_takes_the_browser_to_the_link(tmp_path):
    link = pagefile.write(LINK)
    assert leads_to(link) == LINK
    assert _folder(tmp_path).joinpath("call.html").as_uri() == link


def test_the_link_cannot_close_the_script(tmp_path):
    hostile = 'http://h/call/#</script><script>alert(1)</script>"'
    link = pagefile.write(hostile)
    page = _folder(tmp_path).joinpath("call.html").read_text(encoding="utf-8")
    assert page.count("<script>") == 1 and page.count("</script>") == 1
    assert leads_to(link) == hostile


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_only_the_user_can_reach_the_file(tmp_path):
    pagefile.write(LINK)
    folder = _folder(tmp_path)
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert stat.S_IMODE(folder.joinpath("call.html").stat().st_mode) == 0o600


def test_the_folder_is_removed_after_the_ticket_has_run_out(tmp_path, monkeypatch):
    timers = []

    class Timer:
        def __init__(self, after, call, args):
            self.after, self.call, self.args, self.daemon = after, call, args, False
            timers.append(self)

        def start(self):
            self.started = True

    monkeypatch.setattr(pagefile.threading, "Timer", Timer)
    pagefile.write(LINK)
    (timer,) = timers
    assert timer.after == 60.0 and timer.daemon and timer.started
    timer.call(*timer.args)
    assert list(tmp_path.iterdir()) == []


def test_folders_left_by_a_killed_client_are_swept(tmp_path):
    old, fresh, other = (tmp_path / (pagefile.PREFIX + "old"), tmp_path / (pagefile.PREFIX + "fresh"),
                         tmp_path / "something-else")
    for folder in (old, fresh, other):
        folder.mkdir()
    long_ago = time.time() - 3600
    os.utime(old, (long_ago, long_ago))
    os.utime(other, (long_ago, long_ago))
    pagefile.write(LINK)
    assert not old.exists() and fresh.exists() and other.exists()


def test_windows_needs_no_file_and_the_rest_do(monkeypatch):
    for platform, needed in (("win32", False), ("linux", True), ("darwin", True)):
        monkeypatch.setattr(pagefile.sys, "platform", platform)
        assert pagefile.needed() is needed


def test_linux_writes_into_the_home_folder_and_macos_into_the_temporary_one(monkeypatch, tmp_path):
    monkeypatch.undo()  # the real _parent
    home, temp = tmp_path / "home", tmp_path / "temp"
    home.mkdir()
    monkeypatch.setattr(pagefile.os.path, "expanduser", lambda p: str(home))
    monkeypatch.setattr(pagefile.tempfile, "gettempdir", lambda: str(temp))
    monkeypatch.setattr(pagefile.sys, "platform", "linux")
    assert pagefile._parent() == str(home)  # a snap browser reads neither /tmp nor a hidden folder
    monkeypatch.setattr(pagefile.sys, "platform", "darwin")
    assert pagefile._parent() == str(temp)
    monkeypatch.setattr(pagefile.sys, "platform", "linux")
    monkeypatch.setattr(pagefile.os.path, "expanduser", lambda p: str(tmp_path / "missing"))
    assert pagefile._parent() == str(temp)
