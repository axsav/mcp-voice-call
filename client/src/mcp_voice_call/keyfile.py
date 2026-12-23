"""Reads the API key from the file named by --key-file.

Errors name the path and the problem, never the file's content.
"""

import os
import re

_GIT_BASH_DRIVE = re.compile(r"^/([A-Za-z])(/.*)?$")
_KEY = re.compile(r"mvc_[A-Za-z0-9_-]+")


class KeyFileError(Exception):
    """The key file cannot be used. The message holds the path and the problem, nothing from inside the file."""


def windows_path(path: str) -> str:
    """A Git Bash style path (/f/repo/key) as a Windows drive path (F:/repo/key); anything else unchanged."""
    m = _GIT_BASH_DRIVE.match(path)
    if m is None:
        return path
    return f"{m.group(1).upper()}:{m.group(2) or '/'}"


def read_key(path: str) -> str:
    # Claude Code on Windows may run the client from Git Bash, which hands over /f/... for F:\...
    if os.name == "nt" and not os.path.exists(path):
        path = windows_path(path)
    try:
        with open(path, "rb") as f:
            raw = f.read(4096)
    except FileNotFoundError:
        raise KeyFileError(f"key file missing: {path}") from None
    except OSError:
        raise KeyFileError(f"key file unreadable: {path}") from None
    try:
        key = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise KeyFileError(f"not a key: {path} is not an mvc_ key file") from None
    if not key:
        raise KeyFileError(f"key file empty: {path}")
    if not _KEY.fullmatch(key):
        raise KeyFileError(f"not a key: {path} does not hold an mvc_ key")
    return key
