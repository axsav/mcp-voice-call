"""A private file that sends the browser to the call page.

The page's link carries a one-time ticket. On Linux and macOS every user of the computer can read the command line
of every process, so the link is never given to a browser there: the browser is given this file, which only the
user can read, and the file takes it to the link. Windows keeps command lines private to their user and needs none.
"""

import atexit
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time

PREFIX = "mcp-voice-call-open-"
REMOVE_AFTER_S = 60.0  # the ticket in the link lives this long at most
STALE_AFTER_S = 600.0  # a folder this old was left by a client that was killed

_PAGE = ('<!doctype html><meta charset="utf-8"><meta name="referrer" content="no-referrer">'
         "<title>Opening the call</title><script>location.replace({link})</script>")


def needed() -> bool:
    return sys.platform != "win32"


def _parent() -> str:
    """Where the folder goes. On Linux the home folder itself: browsers packaged as snaps can read neither /tmp nor
    hidden folders. Elsewhere the user's temporary folder."""
    if sys.platform.startswith("linux"):
        home = os.path.expanduser("~")
        if os.path.isdir(home) and os.access(home, os.W_OK):
            return home
    return tempfile.gettempdir()


def _remove(folder: str) -> None:
    shutil.rmtree(folder, ignore_errors=True)


def _sweep(parent: str, now: float) -> None:
    try:
        names = [n for n in os.listdir(parent) if n.startswith(PREFIX)]
    except OSError:
        return
    for name in names:
        folder = os.path.join(parent, name)
        try:
            if now - os.stat(folder).st_mtime > STALE_AFTER_S:
                _remove(folder)
        except OSError:
            continue


def write(url: str) -> str:
    """The file:// link of a new file that takes the browser to url. The file is in a folder of its own that only
    this user can enter, and is removed after REMOVE_AFTER_S or when the client exits. Raises OSError."""
    parent = _parent()
    _sweep(parent, time.time())
    folder = tempfile.mkdtemp(prefix=PREFIX, dir=parent)  # mode 0700
    try:
        path = os.path.join(folder, "call.html")
        # "<" never appears as itself, so no link can close the script element
        link = json.dumps(url).replace("<", "\\u003c")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(_PAGE.format(link=link))
    except BaseException:
        _remove(folder)
        raise
    timer = threading.Timer(REMOVE_AFTER_S, _remove, [folder])
    timer.daemon = True
    timer.start()
    atexit.register(_remove, folder)
    return pathlib.Path(path).as_uri()
