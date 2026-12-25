import os
import subprocess
from typing import ClassVar

import pytest
from mcp_voice_call import appwindow

from tests.conftest import leads_to

EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"


def _windows(monkeypatch, command=None, error=None):
    monkeypatch.setattr(appwindow.sys, "platform", "win32")

    def read():
        if error:
            raise error
        return command

    monkeypatch.setattr(appwindow, "_windows_open_command", read)


def test_popup_url_goes_before_the_fragment():
    assert appwindow.popup_url("http://h/call/#open.a.b") == "http://h/call/?popup#open.a.b"
    assert appwindow.popup_url("http://h/call/?x=1#f") == "http://h/call/?x=1&popup#f"
    assert appwindow.popup_url("http://h/call/") == "http://h/call/?popup"


def test_windows_edge_default_gives_its_program(monkeypatch):
    _windows(monkeypatch, f'"{EDGE}" --single-argument %1')
    assert appwindow.app_command() == [EDGE]


def test_windows_unquoted_command_takes_first_token(monkeypatch):
    _windows(monkeypatch, r"C:\chrome\chrome.exe %1")
    assert appwindow.app_command() == [r"C:\chrome\chrome.exe"]


def test_windows_firefox_default_is_none(monkeypatch):
    _windows(monkeypatch, r'"C:\Program Files\Mozilla Firefox\firefox.exe" -osint -url "%1"')
    assert appwindow.app_command() is None


def test_windows_registry_error_is_none(monkeypatch):
    _windows(monkeypatch, error=OSError("no key"))
    assert appwindow.app_command() is None


def _registry(monkeypatch, values):
    monkeypatch.setattr(appwindow.sys, "platform", "win32")

    def read(hive, path, value):
        if (hive, path, value) not in values:
            raise OSError(path)
        return values[(hive, path, value)]

    monkeypatch.setattr(appwindow, "_windows_read", read)


_HTTP = appwindow._ASSOCIATION


_LATEST = ("HKEY_CURRENT_USER", _HTTP + r"UserChoiceLatest\ProgId", "ProgId")
_LEGACY = ("HKEY_CURRENT_USER", _HTTP + "UserChoice", "ProgId")


def _command(prog_id):
    return ("HKEY_CLASSES_ROOT", prog_id + r"\shell\open\command", "")


def test_windows_prefers_user_choice_latest(monkeypatch):
    _registry(monkeypatch, {
        _LATEST: "ChromeHTML", _LEGACY: "MSEdgeHTM",
        _command("ChromeHTML"): r'"C:\c\chrome.exe" %1', _command("MSEdgeHTM"): f'"{EDGE}" %1'})
    assert appwindow.app_command() == [r"C:\c\chrome.exe"]


def test_windows_falls_back_to_user_choice(monkeypatch):
    _registry(monkeypatch, {_LEGACY: "MSEdgeHTM", _command("MSEdgeHTM"): f'"{EDGE}" %1'})
    assert appwindow.app_command() == [EDGE]


def _mac(monkeypatch, handlers):
    monkeypatch.setattr(appwindow.sys, "platform", "darwin")
    monkeypatch.setattr(appwindow, "_macos_handlers", lambda: handlers)


def test_macos_chrome_default(monkeypatch):
    _mac(monkeypatch, [{"LSHandlerURLScheme": "http", "LSHandlerRoleAll": "com.google.chrome"}])
    assert appwindow.app_command() == ["open", "-n", "-b", "com.google.chrome", "--args"]
    _mac(monkeypatch, [{"LSHandlerURLScheme": "http", "LSHandlerRoleAll": "com.Google.Chrome"}])
    assert appwindow.app_command() == ["open", "-n", "-b", "com.Google.Chrome", "--args"]


def test_macos_no_http_handler_is_none(monkeypatch):
    _mac(monkeypatch, [{"LSHandlerURLScheme": "mailto", "LSHandlerRoleAll": "com.apple.mail"}])
    assert appwindow.app_command() is None


def test_macos_safari_is_none(monkeypatch):
    _mac(monkeypatch, [{"LSHandlerURLScheme": "http", "LSHandlerRoleAll": "com.apple.safari"}])
    assert appwindow.app_command() is None


def _linux(monkeypatch, tmp_path, desktop, exec_line, which=lambda p: p):
    monkeypatch.setattr(appwindow.sys, "platform", "linux")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_DIRS", str(tmp_path / "none"))
    apps = tmp_path / "applications"
    apps.mkdir(exist_ok=True)
    (apps / desktop).write_text(f"[Desktop Entry]\nName=B\nExec={exec_line}\n", encoding="utf-8")
    ran = []

    def run(command, **kwargs):
        ran.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, stdout=desktop + "\n")

    monkeypatch.setattr(appwindow.subprocess, "run", run)
    monkeypatch.setattr(appwindow.shutil, "which", which)
    return ran


def test_linux_chromium_desktop_file(monkeypatch, tmp_path):
    ran = _linux(monkeypatch, tmp_path, "chromium.desktop", "/snap/bin/chromium %U")
    assert appwindow.app_command() == ["/snap/bin/chromium"]
    assert ran[0][0] == ["xdg-settings", "get", "default-web-browser"]
    assert ran[0][1]["stdin"] == subprocess.DEVNULL
    assert ran[0][1]["timeout"] == 5


def test_linux_firefox_and_flatpak_are_none(monkeypatch, tmp_path):
    _linux(monkeypatch, tmp_path, "firefox.desktop", "firefox %u")
    assert appwindow.app_command() is None
    _linux(monkeypatch, tmp_path, "chrome.desktop", "/usr/bin/flatpak run com.google.Chrome")
    assert appwindow.app_command() is None


def test_linux_without_display_is_none(monkeypatch, tmp_path):
    ran = _linux(monkeypatch, tmp_path, "chromium.desktop", "chromium %U")
    monkeypatch.delenv("DISPLAY")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert appwindow.app_command() is None
    assert ran == []


class FakePopen:
    calls: ClassVar[list] = []
    error = None

    def __init__(self, args, **kwargs):
        if FakePopen.error:
            raise FakePopen.error
        FakePopen.calls.append((args, kwargs))


@pytest.fixture
def popen(monkeypatch):
    FakePopen.calls, FakePopen.error = [], None
    monkeypatch.setattr(appwindow.subprocess, "Popen", FakePopen)
    return FakePopen


def test_open_app_window_starts_detached_without_stdio(monkeypatch, popen):
    monkeypatch.setattr(appwindow.sys, "platform", "win32")
    monkeypatch.setattr(appwindow, "app_command", lambda: [EDGE])
    assert appwindow.open_app_window("http://h/call/#open.a.b") is True
    args, kwargs = popen.calls[0]
    assert args == [EDGE, "--app=http://h/call/?popup#open.a.b"]
    assert kwargs["stdin"] == kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL
    assert not kwargs.get("shell")
    assert kwargs["creationflags"] & 0x8 and kwargs["creationflags"] & 0x200


def test_open_app_window_posix_detaches_with_a_new_session(monkeypatch, popen):
    monkeypatch.setattr(appwindow.sys, "platform", "linux")
    monkeypatch.setattr(appwindow, "app_command", lambda: ["/usr/bin/chromium"])
    assert appwindow.open_app_window("http://h/call/") is True
    assert popen.calls[0][1]["start_new_session"] is True
    assert "creationflags" not in popen.calls[0][1]


def test_open_app_window_popen_error_is_false(monkeypatch, popen):
    monkeypatch.setattr(appwindow, "app_command", lambda: [EDGE])
    popen.error = OSError("nope")
    assert appwindow.open_app_window("http://h/") is False


def test_open_app_window_without_app_browser_is_false(monkeypatch, popen):
    monkeypatch.setattr(appwindow, "app_command", lambda: None)
    assert appwindow.open_app_window("http://h/") is False
    assert popen.calls == []


def test_windows_upper_case_exe_name_is_matched(monkeypatch):
    path = r"C:\Program Files (x86)\Microsoft\Edge\Application\MSEDGE.EXE"
    _windows(monkeypatch, f'"{path}" %1')
    assert appwindow.app_command() == [path]


def test_windows_expands_environment_variables_in_the_command(monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\u\AppData\Local")
    _windows(monkeypatch, r"%LOCALAPPDATA%\Vivaldi\Application\vivaldi.exe --single-argument %1")
    assert appwindow.app_command() == [r"C:\Users\u\AppData\Local\Vivaldi\Application\vivaldi.exe"]


def test_linux_brave_stable_is_recognised(monkeypatch, tmp_path):
    _linux(monkeypatch, tmp_path, "brave.desktop", "/usr/bin/brave-browser-stable %U")
    assert appwindow.app_command() == ["/usr/bin/brave-browser-stable"]


def test_linux_snap_exec_skips_env_and_assignments(monkeypatch, tmp_path):
    exec_line = ("env BAMF_DESKTOP_FILE_HINT=/var/lib/snapd/desktop/applications/chromium_chromium.desktop "
                 "/snap/bin/chromium %U")
    _linux(monkeypatch, tmp_path, "chromium_chromium.desktop", exec_line)
    assert appwindow.app_command() == ["/snap/bin/chromium"]


def test_linux_exec_key_allows_spaces_around_equals_and_ignores_tryexec(monkeypatch, tmp_path):
    _linux(monkeypatch, tmp_path, "chromium.desktop", "/usr/bin/chromium %U")
    (tmp_path / "applications" / "chromium.desktop").write_text(
        "[Desktop Entry]\nTryExec=/usr/bin/firefox\nExec = /usr/bin/chromium %U\n", encoding="utf-8")
    assert appwindow.app_command() == ["/usr/bin/chromium"]


def test_linux_env_only_exec_is_none(monkeypatch, tmp_path):
    _linux(monkeypatch, tmp_path, "x.desktop", "env A=b")
    assert appwindow.app_command() is None


def test_open_app_window_starts_in_a_neutral_folder(monkeypatch, popen):
    monkeypatch.setattr(appwindow.sys, "platform", "win32")
    monkeypatch.setattr(appwindow, "app_command", lambda: [EDGE])
    assert appwindow.open_app_window("http://h/") is True
    assert popen.calls[0][1]["cwd"] == r"C:\Program Files (x86)\Microsoft\Edge\Application"
    monkeypatch.setattr(appwindow.sys, "platform", "linux")
    monkeypatch.setattr(appwindow, "app_command", lambda: ["/usr/bin/chromium"])
    assert appwindow.open_app_window("http://h/") is True
    assert popen.calls[1][1]["cwd"] == os.path.expanduser("~")


def _mac_run(monkeypatch, popen, result):
    monkeypatch.setattr(appwindow.sys, "platform", "darwin")
    monkeypatch.setattr(appwindow, "app_command", lambda: ["open", "-n", "-b", "com.google.chrome", "--args"])
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if isinstance(result, Exception):
            raise result
        return subprocess.CompletedProcess(command, result)

    monkeypatch.setattr(appwindow.subprocess, "run", run)
    return calls


def test_macos_open_exit_zero_is_success(monkeypatch, popen):
    calls = _mac_run(monkeypatch, popen, 0)
    assert appwindow.open_app_window("http://h/call/") is True
    command, kwargs = calls[0]
    assert command[-1].startswith("--app=file:///")  # not the link: other users could read it on the command line
    assert leads_to(command[-1].removeprefix("--app=")) == "http://h/call/?popup"
    assert kwargs["timeout"] == 10
    assert kwargs["stdin"] == kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL
    assert kwargs["cwd"] == os.path.expanduser("~")
    assert popen.calls == []


def test_macos_open_failure_or_timeout_is_false(monkeypatch, popen):
    _mac_run(monkeypatch, popen, 1)
    assert appwindow.open_app_window("http://h/") is False
    _mac_run(monkeypatch, popen, subprocess.TimeoutExpired("open", 10))
    assert appwindow.open_app_window("http://h/") is False
    _mac_run(monkeypatch, popen, OSError("x"))
    assert appwindow.open_app_window("http://h/") is False
