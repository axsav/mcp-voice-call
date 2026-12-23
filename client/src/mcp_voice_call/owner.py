"""Finds the Claude Code process that owns this process: the stable identity of one Claude Code window.

Session ids change on /resume and /clear; the process does not. Standard library only. Any failure answers None.
"""

import os
import subprocess
import sys

MAX_HOPS = 20
_CLAUDE = ("claude", "claude.exe")
_NODE = ("node", "node.exe")


def claude_pid(*, start_pid=None, parent_of=None, name_of=None, cmdline_of=None):
    """The pid of the nearest ancestor (or this process) that is Claude Code, or None. The lookups are injectable:
    parent_of(pid) -> pid or None, name_of(pid) -> str or None, cmdline_of(pid) -> str or None."""
    try:
        if parent_of is None and name_of is None and cmdline_of is None:
            parent_of, name_of, cmdline_of = _platform_lookups()
        pid = os.getpid() if start_pid is None else start_pid
        seen = set()
        for _ in range(MAX_HOPS):
            if not isinstance(pid, int) or pid <= 1 or pid in seen:
                return None
            seen.add(pid)
            name = os.path.basename(str(name_of(pid) or "").replace("\\", "/")).lower()
            if name in _CLAUDE:
                return pid
            if name in _NODE and _claude_argv(str(cmdline_of(pid) or "")):
                return pid
            pid = parent_of(pid)
        return None
    except Exception:  # noqa: BLE001 - no owner is a normal answer; nothing here may stop the caller
        return None


def _claude_argv(cmdline):
    """True when some argv token is the claude program, or a path inside the Claude Code package."""
    for token in cmdline.replace("\\", "/").lower().split():
        if os.path.splitext(os.path.basename(token))[0] == "claude" or "claude-code" in token or "@anthropic-ai" in token:
            return True
    return False


def platform_lookups():
    return _platform_lookups()


def _platform_lookups():
    if sys.platform == "win32":
        return _windows_lookups()
    if sys.platform.startswith("linux"):
        return _linux_lookups()
    return _ps_lookups()


def _windows_lookups():
    import ctypes
    from ctypes import wintypes

    class ENTRY(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ENTRY)]
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ENTRY)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if snapshot in (None, wintypes.HANDLE(-1).value):
        raise OSError("no process snapshot")
    table = {}
    try:
        entry = ENTRY()
        entry.dwSize = ctypes.sizeof(ENTRY)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            table[entry.th32ProcessID] = (entry.th32ParentProcessID, entry.szExeFile)
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return (lambda pid: table[pid][0], lambda pid: table[pid][1], lambda pid: "")


def _linux_lookups():
    def read(pid, leaf):
        with open(f"/proc/{pid}/{leaf}", "rb") as f:
            return f.read().decode("utf-8", "replace")

    def parent_of(pid):
        stat = read(pid, "stat")
        return int(stat[stat.rindex(")") + 1:].split()[1])  # fields after "(comm)": state, ppid, ...

    return (parent_of, lambda pid: read(pid, "comm").strip(),
            lambda pid: read(pid, "cmdline").replace("\0", " "))


def _ps_lookups():
    def ps(pid, fmt):
        out = subprocess.run(["ps", "-o", fmt, "-p", str(pid)], capture_output=True, text=True, timeout=2, check=True)
        return out.stdout.strip()

    def parent_of(pid):
        return int(ps(pid, "ppid=,comm=").split(None, 1)[0])

    def name_of(pid):
        return ps(pid, "ppid=,comm=").split(None, 1)[1]

    return parent_of, name_of, lambda pid: ps(pid, "args=")
