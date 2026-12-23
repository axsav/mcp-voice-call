"""Opens the call page in the user's browser. Never raises: the caller falls back to showing the link."""

import subprocess
import sys
import webbrowser

from mcp_voice_call.appwindow import has_display as _has_display
from mcp_voice_call.appwindow import open_app_window

_WSL_OPENERS = (["wslview"], ["explorer.exe"])


def _in_wsl() -> bool:
    try:
        with open("/proc/version", encoding="utf-8", errors="replace") as f:
            return "microsoft" in f.read().lower()
    except OSError:
        return False


def _run(command: list) -> bool:
    try:
        # explorer.exe exits 1 even when it opened the page, so only a missing program counts as failure there.
        done = subprocess.run(command, check=False, timeout=10, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 or command[0] == "explorer.exe"


def _safe_browser():
    """The browser controller, or None when it could use this process's stdin or stdout. Without a display the
    webbrowser module falls back to console browsers (lynx, w3m) that inherit both and would read the MCP stream."""
    if sys.platform not in ("win32", "darwin") and not _has_display():
        return None
    browser = webbrowser.get()
    if isinstance(browser, webbrowser.GenericBrowser) and not isinstance(browser, webbrowser.BackgroundBrowser):
        return None
    return browser


def open_page(url: str) -> bool:
    try:
        if _in_wsl():
            return any(_run([*command, url]) for command in _WSL_OPENERS)
        try:
            if open_app_window(url):
                return True
        except Exception:  # noqa: BLE001, S110 - the app window is a nicety; the ordinary opener still runs
            pass
        browser = _safe_browser()
        return browser is not None and bool(browser.open(url, new=1))
    except Exception:  # noqa: BLE001 - opening a page must never break a tool call
        return False
