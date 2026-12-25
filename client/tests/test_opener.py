import subprocess
from typing import ClassVar

import pytest
from mcp_voice_call import opener

from tests.conftest import leads_to


class Browser:
    def __init__(self, result=True, error=None):
        self.result, self.error, self.seen = result, error, []

    def open(self, url, new=0):
        self.seen.append((url, new))
        if self.error:
            raise self.error
        return self.result


@pytest.fixture(autouse=True)
def _no_app_window(monkeypatch):
    """No test launches a real browser: the app-window path answers False unless a test says otherwise."""
    monkeypatch.setattr(opener, "open_app_window", lambda url: False)


def _desktop(monkeypatch, browser):
    monkeypatch.setattr(opener, "_in_wsl", lambda: False)
    monkeypatch.setattr(opener, "open_app_window", lambda url: False)
    monkeypatch.setattr(opener.sys, "platform", "win32")
    monkeypatch.setattr(opener.webbrowser, "get", lambda *a: browser)


def test_outside_wsl_uses_the_default_browser(monkeypatch):
    browser = Browser()
    _desktop(monkeypatch, browser)
    assert opener.open_page("http://127.0.0.1:8765/call/#x") is True
    assert browser.seen == [("http://127.0.0.1:8765/call/#x", 1)]


def test_a_browser_that_refuses_is_false(monkeypatch):
    _desktop(monkeypatch, Browser(result=False))
    assert opener.open_page("http://x") is False


def test_a_browser_that_raises_is_false(monkeypatch):
    _desktop(monkeypatch, Browser(error=RuntimeError("no display")))
    assert opener.open_page("http://x") is False


def test_linux_without_a_display_never_touches_a_browser(monkeypatch):
    monkeypatch.setattr(opener, "_in_wsl", lambda: False)
    monkeypatch.setattr(opener.sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)

    def boom(*a):
        raise AssertionError("webbrowser.get must not be reached")

    monkeypatch.setattr(opener.webbrowser, "get", boom)
    assert opener.open_page("http://x") is False


def test_a_console_browser_that_inherits_stdio_is_refused(monkeypatch):
    class Console(opener.webbrowser.GenericBrowser):
        opened: ClassVar[list] = []

        def open(self, url, new=0, autoraise=True):
            self.opened.append(url)
            return True

    monkeypatch.setattr(opener, "_in_wsl", lambda: False)
    monkeypatch.setattr(opener.sys, "platform", "linux")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(opener.webbrowser, "get", lambda *a: Console("lynx"))
    assert opener.open_page("http://x") is False
    assert Console.opened == []


def test_a_background_browser_with_a_display_is_used(monkeypatch):
    class Background(opener.webbrowser.BackgroundBrowser):
        opened: ClassVar[list] = []

        def open(self, url, new=0, autoraise=True):
            self.opened.append((url, new))
            return True

    monkeypatch.setattr(opener, "_in_wsl", lambda: False)
    monkeypatch.setattr(opener.sys, "platform", "linux")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setattr(opener.webbrowser, "get", lambda *a: Background("firefox"))
    assert opener.open_page("http://x") is True
    (link, new), = Background.opened  # not the link itself: other users could read it on the command line
    assert leads_to(link) == "http://x" and new == 1


def test_app_window_first_then_nothing_else(monkeypatch):
    browser, opened = Browser(), []
    _desktop(monkeypatch, browser)
    monkeypatch.setattr(opener, "open_app_window", lambda url: opened.append(url) or True)
    assert opener.open_page("http://h/call/#x") is True
    assert opened == ["http://h/call/#x"]
    assert browser.seen == []


def test_app_window_failure_falls_back_to_the_plain_link(monkeypatch):
    browser = Browser()
    _desktop(monkeypatch, browser)
    monkeypatch.setattr(opener, "open_app_window", lambda url: False)
    assert opener.open_page("http://h/call/#x") is True
    assert browser.seen == [("http://h/call/#x", 1)]


def test_app_window_raising_falls_back(monkeypatch):
    browser = Browser()
    _desktop(monkeypatch, browser)

    def boom(url):
        raise RuntimeError("bad")

    monkeypatch.setattr(opener, "open_app_window", boom)
    assert opener.open_page("http://h/call/#x") is True
    assert browser.seen == [("http://h/call/#x", 1)]


def test_wsl_never_tries_an_app_window(monkeypatch):
    def boom(url):
        raise AssertionError("app window must not be tried in WSL")

    monkeypatch.setattr(opener, "open_app_window", boom)
    monkeypatch.setattr(opener, "_in_wsl", lambda: True)
    monkeypatch.setattr(opener.subprocess, "run", lambda c, **k: subprocess.CompletedProcess(c, 0))
    assert opener.open_page("http://x") is True


def test_wsl_tries_wslview_then_explorer(monkeypatch):
    ran = []

    def run(command, **kwargs):
        ran.append(command)
        if command[0] == "wslview":
            raise FileNotFoundError()
        return subprocess.CompletedProcess(command, 1)  # explorer.exe exits 1 even when it opened the page

    monkeypatch.setattr(opener, "_in_wsl", lambda: True)
    monkeypatch.setattr(opener.subprocess, "run", run)
    assert opener.open_page("http://x") is True
    assert ran == [["wslview", "http://x"], ["explorer.exe", "http://x"]]


def test_wsl_with_neither_program_is_false(monkeypatch):
    def run(command, **kwargs):
        raise FileNotFoundError()

    monkeypatch.setattr(opener, "_in_wsl", lambda: True)
    monkeypatch.setattr(opener.subprocess, "run", run)
    assert opener.open_page("http://x") is False


def test_wsl_detection_reads_proc_version(monkeypatch, tmp_path):
    version = tmp_path / "version"
    version.write_text("Linux version 5.15.0-microsoft-standard-WSL2", encoding="utf-8")
    real_open = open
    monkeypatch.setattr("builtins.open", lambda p, *a, **k: real_open(version if p == "/proc/version" else p, *a, **k))
    assert opener._in_wsl() is True
    version.write_text("Linux version 6.1 generic", encoding="utf-8")
    assert opener._in_wsl() is False


def test_macos_open_failure_falls_back_to_the_plain_link(monkeypatch):
    from mcp_voice_call import appwindow

    browser = Browser()
    _desktop(monkeypatch, browser)
    monkeypatch.setattr(opener, "open_app_window", appwindow.open_app_window)
    monkeypatch.setattr(appwindow.sys, "platform", "darwin")
    monkeypatch.setattr(appwindow, "app_command", lambda: ["open", "-n", "-b", "x", "--args"])
    monkeypatch.setattr(appwindow.subprocess, "run", lambda c, **k: subprocess.CompletedProcess(c, 1))
    assert opener.open_page("http://h/call/#x") is True
    (link, new), = browser.seen  # not the link itself: other users could read it on the command line
    assert leads_to(link) == "http://h/call/#x" and new == 1


def _linux(monkeypatch, browser):
    _desktop(monkeypatch, browser)
    monkeypatch.setattr(opener.sys, "platform", "linux")
    monkeypatch.setenv("DISPLAY", ":0")


def test_linux_html_files_that_open_elsewhere_keep_the_page_closed(monkeypatch):
    browser = Browser()
    _linux(monkeypatch, browser)
    answers = {"xdg-settings": "firefox.desktop", "xdg-mime": "org.gnome.gedit.desktop"}
    monkeypatch.setattr(opener, "_ask", lambda *command: answers[command[0]])
    assert opener.open_page("http://h/call/#x") is False  # the agent shows the link instead
    assert browser.seen == []


def test_linux_html_files_that_open_in_the_browser_get_the_page_file(monkeypatch):
    browser = Browser()
    _linux(monkeypatch, browser)
    monkeypatch.setattr(opener, "_ask", lambda *command: "firefox.desktop")
    assert opener.open_page("http://h/call/#x") is True
    assert leads_to(browser.seen[0][0]) == "http://h/call/#x"


def test_a_page_file_that_cannot_be_written_never_puts_the_link_on_a_command_line(monkeypatch):
    browser = Browser()
    _linux(monkeypatch, browser)

    def refuse(url):
        raise OSError("read-only")

    monkeypatch.setattr(opener.pagefile, "write", refuse)
    assert opener.open_page("http://h/call/#x") is False
    assert browser.seen == []
