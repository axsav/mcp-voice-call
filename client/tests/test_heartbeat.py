import threading
import time

from mcp_voice_call.api import ServerError
from mcp_voice_call.heartbeat import Heartbeat


class Recorder:
    def __init__(self, fail=None):
        self.ids = []
        self.fail = fail
        self.seen = threading.Event()

    def heartbeat(self, call_id):
        self.ids.append(call_id)
        self.seen.set()
        if self.fail is not None:
            raise self.fail


def _wait(condition, timeout_s=3):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline and not condition():
        time.sleep(0.01)
    return condition()


def test_beats_repeatedly_until_stopped():
    rec = Recorder()
    beat = Heartbeat(rec, interval_s=0.02)
    beat.start("c1")
    assert _wait(lambda: len(rec.ids) >= 3)
    beat.stop()
    time.sleep(0.1)
    n = len(rec.ids)
    time.sleep(0.1)
    assert len(rec.ids) == n and set(rec.ids) == {"c1"}


def test_the_thread_is_a_daemon():
    beat = Heartbeat(Recorder(), interval_s=0.02)
    beat.start("c1")
    thread = next(t for t in threading.enumerate() if t.name == "mcp-voice-call-heartbeat")
    assert thread.daemon
    beat.stop()


def test_stops_when_the_server_answers_404():
    rec = Recorder(fail=ServerError(404, "call_not_found", "no such call"))
    Heartbeat(rec, interval_s=0.02).start("c1")
    assert _wait(lambda: len(rec.ids) >= 1)
    time.sleep(0.15)
    assert len(rec.ids) == 1


def test_other_errors_are_ignored_and_the_beat_goes_on():
    rec = Recorder(fail=ServerError(0, "unreachable", "down"))
    beat = Heartbeat(rec, interval_s=0.02)
    beat.start("c1")
    assert _wait(lambda: len(rec.ids) >= 3)
    beat.stop()


def test_a_new_start_replaces_the_old_beat():
    rec = Recorder()
    beat = Heartbeat(rec, interval_s=0.02)
    beat.start("old")
    assert _wait(lambda: "old" in rec.ids)
    beat.start("new")
    assert _wait(lambda: "new" in rec.ids)
    time.sleep(0.1)
    n_old = rec.ids.count("old")
    time.sleep(0.1)
    assert rec.ids.count("old") == n_old
    beat.stop()
