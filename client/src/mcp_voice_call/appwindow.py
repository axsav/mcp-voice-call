"""Opens the call page as a Chromium app window when the user's default browser is Chromium-based.

Only the default browser is ever started, never one the user did not choose. Every failure answers None or False
so the caller falls back to the ordinary opener. This module must not import opener (opener imports it)."""

import ntpath
import os
import plistlib
import posixpath
import shutil
import subprocess
import sys

from mcp_voice_call import pagefile

CHROMIUM_EXE = frozenset({"msedge", "chrome", "brave", "vivaldi", "chromium"})
CHROMIUM_BUNDLES = frozenset({"com.microsoft.edgemac", "com.google.chrome", "com.brave.browser",
                              "com.vivaldi.vivaldi", "org.chromium.chromium"})
CHROMIUM_LINUX = frozenset({"microsoft-edge", "microsoft-edge-stable", "google-chrome", "google-chrome-stable",
                            "chromium", "chromium-browser", "brave-browser", "brave-browser-stable", "brave", "vivaldi", "vivaldi-stable"})

_DETACHED_PROCESS = 0x00000008
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_ASSOCIATION = r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\http" + "\\"


def has_display() -> bool:
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def popup_url(url: str) -> str:
    """The link with a `popup` marker in its query, ahead of the fragment, so the page knows it is its own window."""
    base, hash_, fragment = url.partition("#")
    base += "&popup" if "?" in base else "?popup"
    return base + hash_ + fragment


def _first_token(command: str) -> str:
    command = command.strip()
    if command.startswith('"'):
        return command[1:].split('"', 1)[0]
    return command.split(None, 1)[0] if command else ""


def _windows_read(hive: str, path: str, value: str) -> str:
    import winreg

    with winreg.OpenKey(getattr(winreg, hive), path) as key:
        return winreg.QueryValueEx(key, value)[0]


def _windows_open_command() -> str:
    # The current choice is the ProgId subkey of UserChoiceLatest; the legacy UserChoice can be stale after a change.
    try:
        prog_id = _windows_read("HKEY_CURRENT_USER", _ASSOCIATION + r"UserChoiceLatest\ProgId", "ProgId")
    except OSError:
        prog_id = _windows_read("HKEY_CURRENT_USER", _ASSOCIATION + "UserChoice", "ProgId")
    return _windows_read("HKEY_CLASSES_ROOT", prog_id + r"\shell\open\command", "")


def _windows_command() -> list[str] | None:
    # A REG_EXPAND_SZ command such as %LOCALAPPDATA%\...\vivaldi.exe names its program with environment variables.
    exe = ntpath.expandvars(_first_token(_windows_open_command()))
    stem = ntpath.splitext(ntpath.basename(exe))[0].lower()
    return [exe] if exe and stem in CHROMIUM_EXE else None


def _macos_handlers() -> list:
    path = os.path.expanduser("~/Library/Preferences/com.apple.LaunchServices/com.apple.launchservices.secure.plist")
    with open(path, "rb") as f:
        return plistlib.load(f).get("LSHandlers", [])


def _macos_command() -> list[str] | None:
    for handler in _macos_handlers():
        if handler.get("LSHandlerURLScheme") == "http":
            bundle = handler.get("LSHandlerRoleAll") or ""
            if bundle.lower() in CHROMIUM_BUNDLES:
                return ["open", "-n", "-b", bundle, "--args"]
            return None
    return None


def _desktop_exec(name: str) -> str | None:
    data_home = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    data_dirs = (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
    for base in [data_home, *[d for d in data_dirs if d]]:
        try:
            with open(os.path.join(base, "applications", name), encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        in_entry = False
        for line in lines:
            line = line.strip()
            if line.startswith("["):
                in_entry = line == "[Desktop Entry]"
            elif in_entry:
                key, eq, value = line.partition("=")
                if eq and key.rstrip() == "Exec":
                    return value.lstrip()
    return None


def _exec_program(command: str) -> str:
    """The program of an Exec line, past a leading `env` and its NAME=value words (snap desktop files start so)."""
    words = command.split()
    if words and posixpath.basename(words[0]) == "env":
        words = words[1:]
        while words and "=" in words[0] and not words[0].startswith(("/", '"')):
            words = words[1:]
        return words[0].strip('"') if words else ""
    return _first_token(command)


def _linux_command() -> list[str] | None:
    if not has_display():
        return None
    done = subprocess.run(["xdg-settings", "get", "default-web-browser"], check=False, timeout=5, text=True,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    name = done.stdout.strip()
    command = _desktop_exec(name) if name else None
    program = _exec_program(command) if command else ""
    if posixpath.basename(program) not in CHROMIUM_LINUX:
        return None
    path = shutil.which(program)
    return [path] if path else None


def app_command() -> list[str] | None:
    """The command prefix that opens a URL as an app window in the default browser, or None. Never raises."""
    try:
        if sys.platform == "win32":
            return _windows_command()
        if sys.platform == "darwin":
            return _macos_command()
        return _linux_command()
    except Exception:  # noqa: BLE001 - detection must never break a call
        return None


def _home_or_program_folder(command: list[str]) -> str | None:
    """Where the browser starts: not the user's project folder, which a long-lived browser would keep in use."""
    if sys.platform == "win32":
        return ntpath.dirname(command[0]) or None
    home = os.path.expanduser("~")
    return home if os.path.isdir(home) else None


def open_app_window(url: str) -> bool:
    """Starts the default Chromium browser detached, with no standard streams, so it never touches the MCP stream."""
    try:
        command = app_command()
        if not command:
            return False
        target = popup_url(url)
        if pagefile.needed():  # the link carries a ticket: other users could read it on the command line
            target = pagefile.write(target)
        full = [*command, f"--app={target}"]
        streams = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        cwd = _home_or_program_folder(command)
        if sys.platform == "darwin":
            # `open` returns once LaunchServices has handed off; a stale handler makes it exit non-zero with no window.
            return subprocess.run(full, timeout=10, check=False, cwd=cwd, **streams).returncode == 0
        if sys.platform == "win32":
            streams["creationflags"] = _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP
        else:
            streams["start_new_session"] = True
        subprocess.Popen(full, cwd=cwd, **streams)
        return True
    except Exception:  # noqa: BLE001
        return False
