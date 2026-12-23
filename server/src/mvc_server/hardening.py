"""Process hardening at start-up."""
import ctypes
import sys

_PR_GET_DUMPABLE, _PR_SET_DUMPABLE = 3, 4  # linux/prctl.h


def no_dump() -> bool:
    """Make the process non-dumpable before it holds any secret: no core file on a crash, no attaching a debugger, and
    no reading of its memory or environment through /proc by other processes of the same user.

    prctl(PR_SET_DUMPABLE, 0), read back with PR_GET_DUMPABLE. True when the process is not dumpable now. Linux only;
    elsewhere nothing is done and the answer is True.
    """
    if not sys.platform.startswith("linux"):
        return True
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) == 0 and libc.prctl(_PR_GET_DUMPABLE, 0, 0, 0, 0) == 0
    except (OSError, AttributeError):
        return False
