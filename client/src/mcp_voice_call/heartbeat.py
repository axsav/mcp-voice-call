"""Tells the server a call's client is still alive, so a killed client does not leave a call open.

A daemon thread: it never keeps the process alive. It stops on stop(), and when the server no longer knows the call.
"""

import contextlib
import threading

from mcp_voice_call.api import ServerError


class Heartbeat:
    def __init__(self, client, interval_s: float = 5.0):
        self._client = client
        self._interval_s = interval_s
        self._lock = threading.Lock()
        self._stop = None  # the Event of the running thread

    def start(self, call_id: str) -> None:
        stop = threading.Event()
        with self._lock:
            if self._stop is not None:
                self._stop.set()
            self._stop = stop
        threading.Thread(target=self._run, args=(call_id, stop), name="mcp-voice-call-heartbeat", daemon=True).start()

    def stop(self) -> None:
        with self._lock:
            stop, self._stop = self._stop, None
        if stop is not None:
            stop.set()

    def _run(self, call_id, stop):
        while not stop.wait(self._interval_s):
            if not self._beat(call_id):
                return

    def _beat(self, call_id) -> bool:
        """Sends one beat; False when the server no longer knows the call. Other errors are ignored: the next beat retries."""
        with contextlib.suppress(Exception):
            try:
                self._client.heartbeat(call_id)
            except ServerError as e:
                return e.status != 404
        return True
