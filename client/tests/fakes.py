"""Test fakes: FakeHttp, a scripted local HTTP server; FakeClock and ScriptedServer, for the call desk."""

import json
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from mcp_voice_call.api import ServerError


@dataclass
class Seen:
    method: str
    path: str  # request target as sent, query included
    headers: object  # case-insensitive mapping
    body: bytes


class _Server(ThreadingHTTPServer):
    daemon_threads = False  # server_close() joins the handler threads, so none outlives a test


class FakeHttp:
    def __init__(self, tls=None):
        """tls, when given, is an ssl.SSLContext for a server side: the server then speaks HTTPS."""
        self.requests: list[Seen] = []
        self._replies: dict[tuple[str, str], list[tuple]] = {}
        self._used: dict[tuple[str, str], int] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                fake.requests.append(Seen(self.command, self.path, self.headers, body))
                status, payload, delay_s, headers = fake._pick(self.command, self.path.split("?", 1)[0])
                if delay_s and fake._stop.wait(delay_s):
                    return
                if isinstance(payload, bytes):
                    data, ctype = payload, "application/octet-stream"
                elif isinstance(payload, str):
                    data, ctype = payload.encode("utf-8"), "text/html"
                elif payload is None:
                    data, ctype = b"", "application/json"
                else:
                    data, ctype = json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json"
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Connection", "close")
                    for k, v in (headers or {}).items():
                        self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass  # the client gave up (timeout) before the reply

            do_GET = do_POST = do_DELETE = do_PUT = _handle

        self._server = _Server(("127.0.0.1", 0), Handler)
        if tls is not None:
            self._server.socket = tls.wrap_socket(self._server.socket, server_side=True)
        self.url = f"{'https' if tls is not None else 'http'}://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    def reply(self, method, path_prefix, status, body=None, *, delay_s=0, headers=None):
        """Registers a reply. The longest matching prefix wins; replies on one prefix are used in order, the last repeats."""
        with self._lock:
            self._replies.setdefault((method, path_prefix), []).append((status, body, delay_s, headers))

    def _pick(self, method, path):
        with self._lock:
            keys = [k for k in self._replies if k[0] == method and path.startswith(k[1])]
            if not keys:
                return 404, {"error": {"type": "fake_no_reply", "message": f"no reply for {method} {path}"}}, 0, None
            key = max(keys, key=lambda k: len(k[1]))
            queue = self._replies[key]
            n = self._used.get(key, 0)
            self._used[key] = n + 1
            return queue[min(n, len(queue) - 1)]

    def stop(self):
        self._stop.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(5)


class FakeClock:
    """A monotonic clock that moves only when told to. Callable, like time.monotonic."""

    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class ScriptedServer:
    """Has the methods of ServerClient and answers from a script. Waiting advances the FakeClock instead of sleeping:
    a long poll moves the clock to the next scripted change inside its wait, or by the whole wait when there is none.

    Server facts it encodes (keep them true to the real thing):
    - listen returns pending utterances before "ended": the server keeps an ended call, and what was heard, for a while;
    - say answers 409 call_not_active when the call is not active;
    - a status long poll is held only while the call rings; otherwise it answers at once;
    - one live call per server: a second create answers 409 call_in_progress.
    """

    def __init__(self, clock, call_id="A" * 22, join_url="http://127.0.0.1:8765/call/#join", open_url=None):
        self._clock = clock
        self.call_id = call_id
        self.join_url = join_url
        self.open_url = "http://127.0.0.1:8765/call/#open" if open_url is None else open_url
        self.reset()

    def reset(self):
        """Forgets the call, the script and the records: a fresh server."""
        self._state = None  # None (no call), ringing, active or ended
        self._reason = None
        self._answer_at = self._end_at = self._ring_timeout_at = None
        self._end_reason = None
        self._heard = []
        self._fail = None
        self.next_dropped = 0  # reported once, by the next listen that delivers items
        self.say_status = "spoken"
        self.say_takes = 0  # seconds one say keeps the caller waiting
        self.on_wait = None  # called with no arguments when a long poll with wait > 0 starts
        self.created = None
        self.create_count = 0
        self.said = []  # texts whose say was confirmed
        self.said_languages = []  # the language given with each of them, or None
        self.refused_languages = set()  # a say in one of these is refused as the server refuses an unspeakable language
        self.reply_language = None  # reported by say and listen when set
        self.say_timeouts = []  # the timeout_s of every say request
        self.ended = []
        self.end_timeouts = []  # the timeout_s of every end request
        self.end_reasons = []  # the reason of every end request (None: the default, a hang-up)
        self.heartbeats = []
        self.paused_calls = []  # call ids of every paused notice
        self.paused_seen = threading.Event()  # set by every paused notice
        self.paused_error = None  # raised by the paused notice, or None
        self.paused_gate = None  # an Event the paused notice waits for (a slow server), or None
        self.status_calls = 0
        self.listen_calls = []  # (after, wait_s) per listen request
        self.listen_backgrounds = []  # the background flag of every listen request
        self.listen_fresh = []  # the first-poll mark of every listen request
        self._scheduled = []  # (at, utterance): heard once the call is active and the clock reaches at
        self.binds = []  # (call_id, session_id) per bind
        self.wakes = []  # (session_id, wait_s) per wake request
        self.wake_reply = {"status": "none"}  # what a wake answers
        self.escapes = []  # session ids of every escape notice
        self.typeds = []  # session ids of every typed notice
        self.adopts = []  # (session_id, owner_pid) per adopt
        self.acks = []  # (call_id, through) per ack
        self.ack_seen = threading.Event()  # set by every ack (the desk may send one from a thread of its own)
        self.ack_error = None  # raised by an ack, or None
        self.speeches = []  # (call_id, setting, value) per speech change
        self.speech_now = {"speed": "normal", "pace": "normal", "listening": "accurate"}

    # --- the script ---------------------------------------------------------------------------------------------

    def answer_after(self, seconds):
        self._answer_at = self._clock.now + seconds

    def end_after(self, seconds, reason):
        self._end_at, self._end_reason = self._clock.now + seconds, reason

    def hear(self, seq, text, language, over_speech=False):
        self._heard.append(self._utterance(seq, text, language, over_speech))

    def hear_after(self, seconds, seq, text, language):
        """The user says this `seconds` from now (counted while the call is active)."""
        self._scheduled.append((self._clock.now + seconds, self._utterance(seq, text, language, False)))

    @staticmethod
    def _utterance(seq, text, language, over_speech):
        return {"seq": seq, "text": text, "language": language, "duration_ms": 900, "stt_ms": 200,
                "endpoint_ms": 500, "over_speech": over_speech}

    def forget_call(self):
        """The server has dropped the call: every request about it answers 404 call_not_found."""
        self._state = None

    def fail_next(self, kind, status=None, message=""):
        """The next request of any kind raises this ServerError instead of being served."""
        self._fail = ServerError(status, kind, message)

    # --- the ServerClient methods ------------------------------------------------------------------------------

    def create(self, caller, reason, ring_timeout_s, owner_pid=None):
        self.create_count += 1
        self._raise_scripted_failure()
        if self._state in ("ringing", "active"):
            self._error(409, "call_in_progress", "another call is in progress")
        self.created = {"caller": caller, "reason": reason, "ring_timeout_s": ring_timeout_s,
                        "owner_pid": owner_pid}
        self._state, self._reason, self._heard = "ringing", None, []
        self._ring_timeout_at = self._clock.now + ring_timeout_s
        return {"id": self.call_id, "status": "ringing", "join_url": self.join_url, "open_url": self.open_url,
                "join_expires_at": "2026-11-27T10:00:00Z"}

    def status(self, call_id, wait_s=0):
        self.status_calls += 1
        self._serve(call_id)
        before = self._state
        self._wait(wait_s, lambda: self._state != before)
        return {"id": call_id, "status": self._state, "ended_reason": self._reason}

    def say(self, call_id, text, timeout_s=None, language=None):
        self.say_timeouts.append(timeout_s)
        self._serve(call_id)
        if self._state != "active":
            self._error(409, "call_not_active", "The call is not active.")
        if language in self.refused_languages:
            self._error(400, "invalid_request_error", "language: one of it, en")
        if timeout_s is not None and self.say_takes > timeout_s:  # the client gives up first; nothing confirmed
            self._clock.now += timeout_s
            raise ServerError(None, "timeout", "the server did not answer in time")
        self.said.append(text)
        self.said_languages.append(language)
        self._clock.now += self.say_takes
        out = {"status": self.say_status, "spoken_text": text, "first_audio_ms": 120}
        if self.reply_language is not None:
            out["reply_language"] = self.reply_language
        return out

    def listen(self, call_id, after, wait_s, background=False, fresh=False):
        self.listen_calls.append((after, wait_s))
        self.listen_backgrounds.append(background)
        self.listen_fresh.append(fresh)
        self._serve(call_id)
        if self._state == "ringing":
            self._error(409, "call_not_active", "The call is not active.")

        def pending():
            return [u for u in self._heard if u["seq"] > after]

        self._wait(wait_s, lambda: self._state != "active" or bool(pending()))
        items = pending()
        if items:  # pending items come before "ended", as the server does
            dropped, self.next_dropped = self.next_dropped, 0
            return self._with_reply({"status": "utterance", "items": items, "dropped": dropped})
        if self._state == "ended":
            return self._with_reply({"status": "ended", "reason": self._reason})
        return self._with_reply({"status": "silence"})

    def _with_reply(self, body):
        if self.reply_language is not None:
            body["reply_language"] = self.reply_language
        return body

    def end(self, call_id, timeout_s=None, reason=None):
        self._raise_scripted_failure()
        self.end_timeouts.append(timeout_s)
        self.end_reasons.append(reason)
        self.ended.append(call_id)
        self._apply()
        if call_id == self.call_id and self._state in ("ringing", "active"):
            self._state, self._reason = "ended", "hangup"

    def heartbeat(self, call_id):
        self._raise_scripted_failure()
        self.heartbeats.append(call_id)

    def paused(self, call_id):
        self.paused_calls.append(call_id)
        self.paused_seen.set()
        if self.paused_gate is not None:
            self.paused_gate.wait(10)
        if self.paused_error is not None:
            raise self.paused_error
        if self._state == "ringing" and call_id == self.call_id:  # the server withdraws a ringing call
            self._state, self._reason = "ended", "agent_stopped"

    def bind(self, call_id, session_id, timeout_s=3.0):
        self._serve(call_id)
        self.binds.append((call_id, session_id))

    def wake(self, session_id, wait_s):
        self.wakes.append((session_id, wait_s))
        return self.wake_reply

    def escape(self, session_id, timeout_s=3.0):
        self.escapes.append(session_id)

    def typed(self, session_id, timeout_s=3.0):
        self.typeds.append(session_id)

    def adopt(self, session_id, owner_pid, timeout_s=3.0):
        self.adopts.append((session_id, owner_pid))

    def ack(self, call_id, through, timeout_s=2.0):
        self.acks.append((call_id, through))
        self.ack_seen.set()
        if self.ack_error is not None:
            raise self.ack_error

    def speech(self, call_id, setting, value, timeout_s=None):
        self._serve(call_id)
        if self._state != "active":
            self._error(409, "call_not_active", "The call is not active.")
        self.speeches.append((call_id, setting, value))
        self.speech_now[setting] = value
        return {"speech": dict(self.speech_now)}

    # --- internals ----------------------------------------------------------------------------------------------

    def _error(self, status, kind, message):
        raise ServerError(status, kind, message)

    def _raise_scripted_failure(self):
        if self._fail is not None:
            e, self._fail = self._fail, None
            raise e

    def _serve(self, call_id):
        self._raise_scripted_failure()
        if self._state is None or call_id != self.call_id:
            self._error(404, "call_not_found", "No such call.")
        self._apply()

    def _events(self):
        if self._state == "ringing":
            yield from ((t, k) for t, k in ((self._answer_at, "answer"), (self._ring_timeout_at, "ring_timeout")) if t is not None)
        if self._state in ("ringing", "active") and self._end_at is not None:
            yield self._end_at, "end"
        if self._state == "active":
            yield from ((t, "hear") for t, _ in self._scheduled)

    def _apply(self):
        """Applies every scripted change that is due by now, earliest first."""
        while True:
            due = sorted(e for e in self._events() if e[0] <= self._clock.now)
            if not due:
                return
            kind = due[0][1]
            if kind == "answer":
                self._state, self._answer_at = "active", None
            elif kind == "ring_timeout":
                self._state, self._reason = "ended", "ring_timeout"
            elif kind == "hear":
                self._heard += [u for t, u in self._scheduled if t <= self._clock.now]
                self._scheduled = [(t, u) for t, u in self._scheduled if t > self._clock.now]
            else:
                self._state, self._reason, self._end_at = "ended", self._end_reason, None

    def _wait(self, seconds, changed):
        if seconds > 0 and self.on_wait is not None:
            self.on_wait()
        until = self._clock.now + seconds
        while True:
            self._apply()
            if changed():
                return
            upcoming = [t for t, _ in self._events() if t <= until]
            if not upcoming:
                self._clock.now = max(self._clock.now, until)
                return
            self._clock.now = max(self._clock.now, min(upcoming))
