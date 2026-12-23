"""The MCP server: JSON-RPC 2.0 over stdio, one JSON object per line in UTF-8, exposing the call desk as five tools and one prompt.

Only the part of MCP this server needs is implemented: the requests initialize, ping, tools/list, tools/call, prompts/list and prompts/get, and
the notifications initialized and cancelled. Tool calls run one at a time on a worker thread, in arrival order, so the
reader stays free to answer a ping or pass a cancel to the desk while a call waits.

Two eras are served side by side, chosen per message. A client that opens with initialize gets the old behaviour,
unchanged. A request that carries the protocol version in params._meta gets MCP 2026-07-28: stateless, with
server/discover, a resultType on every result, and, when the client offers the tasks extension, listen as a background
task answered at once and polled with tasks/get. Those requests, and discover, are answered on the reader thread; the
task itself runs on the task store's own thread, so it never occupies the worker.

stdout carries protocol messages and nothing else. The log gets tool names, durations and outcomes only: arguments
and results hold the spoken text and the join link, so they are never logged, and neither is malformed input.
"""

import collections
import contextlib
import json
import os
import threading
import time
import traceback

from mcp_voice_call.calls import ToolInputError
from mcp_voice_call.tasks import TaskStore
from mcp_voice_call.texts import (
    ALREADY_LISTENING,
    INSTRUCTIONS,
    INSTRUCTIONS_BACKGROUND,
    PROMPTS,
    TOOLS,
    TOOLS_BACKGROUND,
    call_me_text,
)

SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")  # newest first; any other version gets the first
MAX_LINE_BYTES = 1_048_576  # one message, newline excluded; a longer line is refused and skipped
MAX_QUEUED_CALLS = 8  # tool calls waiting behind the running one; one more is refused as busy
SERVER_NAME = "mcp-voice-call"
MODERN = "2026-07-28"  # the new revision; the only one served statelessly
TASKS_EXT = "io.modelcontextprotocol/tasks"
POLL_INTERVAL_MS = 1000  # how often a host is asked to poll a task
UNPOLLED_S = 5  # a listen task not polled for longer was left behind by its host: a new listen replaces it
CLOSE_WAIT_S = 3.0  # at exit, how long a reply or log line still being written may hold up the exit

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
UNSUPPORTED_VERSION = -32022

_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}
_SCHEMAS_BACKGROUND = {tool["name"]: tool["inputSchema"] for tool in TOOLS_BACKGROUND}
_VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
_CAPS_KEY = "io.modelcontextprotocol/clientCapabilities"
_SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo"
_MODERN_ONLY = ("server/discover", "tasks/get", "tasks/cancel", "tasks/update")  # no meaning in the old era
_CACHE = {"ttlMs": 60_000, "cacheScope": "public"}  # the lists and the discover result do not vary per client
_DRAIN_BYTES = 65_536  # read size while skipping the rest of a line over the cap
_UNKNOWN_NAMES_MAX, _NAME_MAX = 5, 40  # an unknown-argument error names at most five, each cut to 40 characters
_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))


def serve(stdin, stdout, desk, *, version: str, log=None, tasks: TaskStore | None = None) -> int:
    """Serves until EOF on stdin (binary streams). On EOF the desk is closed and 0 returned at once, without waiting
    for a tool call in flight. A read error returns 1. Background tasks live in `tasks`, a fresh store by default."""
    return _Server(stdout, desk, version, log, tasks if tasks is not None else TaskStore()).run(stdin)


def _valid_id(value):
    return isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool))


def _read_lines(stdin):
    """Yields each line as bytes, or None for a line over MAX_LINE_BYTES (whose rest is skipped)."""
    while True:
        line = stdin.readline(MAX_LINE_BYTES + 1)
        if not line:
            return
        if len(line) > MAX_LINE_BYTES and not line.endswith(b"\n"):
            while line and not line.endswith(b"\n"):
                line = stdin.readline(_DRAIN_BYTES)
            yield None
            continue
        yield line


def _arguments(name, arguments, schemas=_SCHEMAS):
    """The desk's keyword arguments: no unknown name, every required one present, missing ones from the defaults.
    An optional argument given as null counts as not given. Types and ranges are the desk's to check."""
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise ToolInputError("arguments must be an object")
    schema = schemas[name]
    properties = schema["properties"]
    required = schema.get("required", ())
    unknown = [key for key in arguments if key not in properties]
    if unknown:
        named = ", ".join(key[:_NAME_MAX] for key in unknown[:_UNKNOWN_NAMES_MAX])
        more = len(unknown) - _UNKNOWN_NAMES_MAX
        raise ToolInputError(f"unknown argument: {named}" + (f" and {more} more" if more > 0 else ""))
    arguments = {key: value for key, value in arguments.items() if value is not None or key in required}
    missing = [key for key in required if key not in arguments]
    if missing:
        raise ToolInputError(f"missing argument: {', '.join(missing)}")
    defaults = {key: p["default"] for key, p in properties.items() if "default" in p and key not in arguments}
    return {**arguments, **defaults}


def _where(e):
    """The innermost frame of the traceback inside this package, as "file.py:line". Never the text or any argument."""
    where = None
    for frame, lineno in traceback.walk_tb(e.__traceback__):
        filename = os.path.abspath(frame.f_code.co_filename)
        if os.path.dirname(filename) == _PACKAGE_DIR:
            where = f"{os.path.basename(filename)}:{lineno}"
    return where


class _Server:
    def __init__(self, stdout, desk, version, log, tasks):
        self._out = stdout
        self._desk = desk
        self._tasks = tasks
        self._version = version
        self._log = log
        self._write_lock = threading.Lock()
        self._jobs = threading.Condition()  # guards the queue, the running call and the stop flag
        self._queue = collections.deque()  # (request id, tool name, arguments, new revision), in arrival order
        self._running = None  # the request id of the tool call in progress
        self._running_cancelled = False
        self._stopped = False
        self._out_closed = False  # set on the way out: later replies are dropped
        self._worker = threading.Thread(target=self._work, name="mcp-voice-call-tools", daemon=True)

    def run(self, stdin):
        self._worker.start()
        code = 0
        try:
            for line in _read_lines(stdin):
                self._handle(line)
        except (OSError, ValueError):  # the input broke or was closed under us
            self._emit("rpc.read_failed", level="error")
            code = 1
        finally:
            with self._jobs:
                self._stopped = True
                self._queue.clear()
                self._jobs.notify_all()
            self._desk.close()
            self._close_output()
        return code

    def _close_output(self):
        """Waits (CLOSE_WAIT_S at most) for a reply being written, then drops later replies. A daemon thread still
        inside a write when the interpreter shuts down keeps the stream's lock, and Python then aborts the process."""
        held = self._write_lock.acquire(timeout=CLOSE_WAIT_S)
        self._out_closed = True
        if held:
            self._write_lock.release()

    # --- the reader -----------------------------------------------------------------------------------------------

    def _handle(self, line):
        if line is None:
            self._refuse(None, INVALID_REQUEST, "message too long", "too_long")
            return
        text = line.strip()
        if not text:
            return
        try:
            message = json.loads(text.decode("utf-8"))
        except (ValueError, RecursionError):  # bad UTF-8, bad JSON, or nested too deep to parse
            self._refuse(None, PARSE_ERROR, "parse error", "parse")
            return
        if isinstance(message, list):
            self._refuse(None, INVALID_REQUEST, "batches are not supported", "batch")
            return
        if not isinstance(message, dict):
            self._refuse(None, INVALID_REQUEST, "invalid request", "not_an_object")
            return
        has_id = "id" in message
        msg_id = message.get("id")
        if has_id and not _valid_id(msg_id):
            self._refuse(None, INVALID_REQUEST, "invalid request id", "bad_id")
            return
        if "method" not in message and has_id and ("result" in message or "error" in message):
            return  # a response; this server sends no requests
        method = message.get("method")
        if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
            self._refuse(msg_id, INVALID_REQUEST, "invalid request", "not_json_rpc")
            return
        params = message.get("params")
        if not has_id:
            self._notification(method, params)
            return
        if params is not None and not isinstance(params, dict):
            self._error(msg_id, INVALID_PARAMS, "params must be an object")
            return
        params = params or {}
        meta = params.get("_meta")
        modern = method != "initialize" and (method in _MODERN_ONLY or (isinstance(meta, dict) and _VERSION_KEY in meta))
        if method == "initialize":
            self._result(msg_id, self._initialize(params))
        elif modern:
            self._handle_modern(msg_id, method, params, meta if isinstance(meta, dict) else {})
        elif method == "ping":
            self._result(msg_id, {})
        elif method == "tools/list":
            self._result(msg_id, {"tools": TOOLS})
        elif method == "prompts/list":
            self._result(msg_id, {"prompts": PROMPTS})
        elif method == "prompts/get":
            self._prompt(msg_id, params)
        elif method == "tools/call":
            self._enqueue(msg_id, params)
        else:
            self._error(msg_id, METHOD_NOT_FOUND, "method not found")

    # --- the new revision -----------------------------------------------------------------------------------------

    def _handle_modern(self, msg_id, method, params, meta):
        version, caps = meta.get(_VERSION_KEY), meta.get(_CAPS_KEY)
        if not isinstance(version, str) or not isinstance(caps, dict):
            self._error(msg_id, INVALID_PARAMS, "_meta needs the protocol version and the client capabilities")
            return
        if version != MODERN:
            self._error(msg_id, UNSUPPORTED_VERSION, "unsupported protocol version",
                        {"supported": [MODERN], "requested": version})
            return
        extensions = caps.get("extensions")
        tasks_offered = isinstance(extensions, dict) and TASKS_EXT in extensions  # the value is {}: test the key
        if tasks_offered and (method == "tools/call" or method.startswith("tasks/")):
            # A host that runs tasks gets its replies through a background listen, so from its first request on a say
            # returns once spoken, even before the first listen starts.
            self._desk.background_mode = True
        if method == "server/discover":
            self._complete(msg_id, {
                "supportedVersions": [MODERN],
                "capabilities": {"tools": {}, "prompts": {}, "extensions": {TASKS_EXT: {}}},
                "_meta": {_SERVER_INFO_KEY: {"name": SERVER_NAME, "version": self._version}},
                "instructions": INSTRUCTIONS_BACKGROUND, **_CACHE})
            self._emit("rpc.discover")
        elif method == "tools/list":
            self._complete(msg_id, {"tools": TOOLS_BACKGROUND, **_CACHE})
        elif method == "prompts/list":
            self._complete(msg_id, {"prompts": PROMPTS, **_CACHE})
        elif method == "prompts/get":
            self._prompt(msg_id, params, modern=True)
        elif method == "tools/call":
            self._enqueue(msg_id, params, modern=True, tasks_offered=tasks_offered)
        elif method in ("tasks/get", "tasks/cancel", "tasks/update"):
            self._task_request(msg_id, method, params)
        else:  # ping included: it no longer exists
            self._error(msg_id, METHOD_NOT_FOUND, "method not found")

    def _task_request(self, msg_id, method, params):
        task_id = params.get("taskId")
        task_id = task_id if isinstance(task_id, str) else None
        if method == "tasks/get":
            body = self._tasks.fetch(task_id)
            if body is not None and body["status"] == "working":
                body["pollIntervalMs"] = POLL_INTERVAL_MS
        elif method == "tasks/cancel":
            body = {} if self._tasks.cancel(task_id) else None
        else:  # tasks/update: a listen task never asks for input, so there is nothing to answer; the ack is all
            body = {} if self._tasks.get(task_id) is not None else None
        if body is None:
            self._error(msg_id, INVALID_PARAMS, "unknown task")
        else:
            self._complete(msg_id, body)

    def _listen_task(self, msg_id, arguments):
        """Starts listen as a background task and answers with the task at once."""
        try:
            _arguments("listen", arguments, _SCHEMAS_BACKGROUND)
        except ToolInputError as e:
            self._complete(msg_id, {"content": [{"type": "text", "text": str(e)}], "isError": True})
            return

        def body(cancel):
            start = time.monotonic()
            try:
                result, commit = self._desk.listen_background(cancel)
                outcome = "cancelled" if cancel.is_set() else "ok"
            except Exception as e:
                self._emit("tool.call", level="error", tool="listen", background=True, outcome="error",
                           duration_ms=int((time.monotonic() - start) * 1000), error=type(e).__name__)
                raise
            self._emit("tool.call", tool="listen", background=True, outcome=outcome,
                       duration_ms=int((time.monotonic() - start) * 1000))
            reply = {"resultType": "complete", "isError": False,
                     "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}

            def safe_commit():
                try:
                    commit()
                except Exception as e:  # noqa: BLE001 - never the message; the host still gets the result
                    self._emit("task.commit_failed", level="error", error=type(e).__name__)

            return reply, (safe_commit if commit is not None else None)

        task = self._tasks.start(body)
        self._emit("task.start", tool="listen")
        self._send({"jsonrpc": "2.0", "id": msg_id, "result": {
            "resultType": "task", **task.view(), "pollIntervalMs": POLL_INTERVAL_MS}})

    def _initialize(self, params):
        asked = params.get("protocolVersion")
        answered = asked if isinstance(asked, str) and asked in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
        self._emit("rpc.initialize", protocol=answered)
        return {"protocolVersion": answered, "capabilities": {"tools": {}, "prompts": {}},
                "serverInfo": {"name": SERVER_NAME, "version": self._version}, "instructions": INSTRUCTIONS}

    def _prompt(self, msg_id, params, modern=False):
        if params.get("name") != "call-me":
            self._error(msg_id, INVALID_PARAMS, "unknown prompt")
            return
        arguments = params.get("arguments")
        topic = arguments.get("topic") if isinstance(arguments, dict) else None
        if topic is not None and not isinstance(topic, str):
            self._error(msg_id, INVALID_PARAMS, "topic must be text")
            return
        result = {"description": PROMPTS[0]["description"], "messages": [
            {"role": "user", "content": {"type": "text", "text": call_me_text(topic)}}]}
        self._reply(msg_id, result, modern)

    def _enqueue(self, msg_id, params, modern=False, tasks_offered=False):
        name = params.get("name")
        if not isinstance(name, str) or name not in (_SCHEMAS_BACKGROUND if modern else _SCHEMAS):
            self._error(msg_id, INVALID_PARAMS, "unknown tool")
            return
        if modern and name == "listen":
            # One listener at a time. A task the host cancelled or stopped polling gives way: its body is told to stop
            # and its words stay uncommitted, for the new listen to deliver.
            if not self._tasks.make_way(UNPOLLED_S):
                self._complete(msg_id, {"content": [{"type": "text", "text": ALREADY_LISTENING}], "isError": False})
                return
            if tasks_offered:
                self._listen_task(msg_id, params.get("arguments"))
                return
        with self._jobs:
            busy = len(self._queue) >= MAX_QUEUED_CALLS
            if not busy:
                self._queue.append((msg_id, name, params.get("arguments"), modern))
                self._jobs.notify_all()
        if busy:
            self._emit("tool.busy", level="warning", tool=name)
            result = {"content": [{"type": "text", "text": "busy: too many calls are waiting"}], "isError": True}
            self._reply(msg_id, result, modern)

    def _notification(self, method, params):
        if method != "notifications/cancelled" or not isinstance(params, dict):
            return  # notifications/initialized, and any this server does not know
        request_id = params.get("requestId")
        if not _valid_id(request_id):
            return
        with self._jobs:
            if self._running == request_id and not self._running_cancelled:
                # Under the lock, so the cancel cannot land on the next call.
                self._running_cancelled = True
                self._desk.cancel()
                return
            dropped = [job for job in self._queue if job[0] == request_id]
            if dropped:
                self._queue = collections.deque(job for job in self._queue if job[0] != request_id)
        for _, name, _, _ in dropped:
            self._emit("tool.dropped", tool=name)  # cancelled before it started: no response is sent

    # --- the worker -----------------------------------------------------------------------------------------------

    def _work(self):
        while True:
            with self._jobs:
                while not self._queue and not self._stopped:
                    self._jobs.wait()
                if self._stopped:
                    return
                msg_id, name, arguments, modern = self._queue.popleft()
                self._running, self._running_cancelled = msg_id, False
            try:
                result = self._call(name, arguments, modern)
            finally:
                with self._jobs:
                    self._running = None
                    cancelled = self._running_cancelled
            if not cancelled:  # a cancelled request gets no response: the host has dropped it
                self._reply(msg_id, result, modern)

    def _call(self, name, arguments, modern=False):
        start = time.monotonic()
        fields = {}
        try:
            result = getattr(self._desk, name)(**_arguments(name, arguments, _SCHEMAS_BACKGROUND if modern else _SCHEMAS))
            text, is_error = json.dumps(result, ensure_ascii=False), False
            outcome = "cancelled" if isinstance(result, dict) and result.get("cancelled") else "ok"
        except ToolInputError as e:
            text, is_error, outcome = str(e), True, "input_error"
        except Exception as e:  # noqa: BLE001 - the message may hold call content: the model and the log get none
            text, is_error, outcome = "internal error", True, "error"
            fields["error"] = type(e).__name__
            where = _where(e)
            if where is not None:
                fields["where"] = where
        self._emit("tool.call", level="error" if outcome == "error" else "info", tool=name,
                   duration_ms=int((time.monotonic() - start) * 1000), outcome=outcome, **fields)
        return {"content": [{"type": "text", "text": text}], "isError": is_error}

    # --- writing --------------------------------------------------------------------------------------------------

    def _result(self, msg_id, result):
        self._send({"jsonrpc": "2.0", "id": msg_id, "result": result})

    def _reply(self, msg_id, result, modern):
        self._complete(msg_id, result) if modern else self._result(msg_id, result)

    def _complete(self, msg_id, result):
        """A result of the new revision: it says what kind of result it is."""
        self._result(msg_id, {"resultType": "complete", **result})

    def _error(self, msg_id, code, message, data=None):
        error = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        self._send({"jsonrpc": "2.0", "id": msg_id, "error": error})

    def _refuse(self, msg_id, code, message, why):
        self._emit("rpc.invalid", level="warning", code=code, why=why)
        self._error(msg_id, code, message)

    def _send(self, message):
        try:
            data = json.dumps(message, ensure_ascii=False).encode("utf-8")
        except UnicodeEncodeError:  # a lone surrogate from the client's JSON: escape everything instead
            data = json.dumps(message).encode("ascii")
        with self._write_lock:
            if self._out_closed:
                return
            try:
                self._out.write(data + b"\n")
                self._out.flush()
            except (OSError, ValueError):  # the client is gone; EOF on the input ends the server
                self._emit("rpc.write_failed", level="warning")

    def _emit(self, event, *, level="info", **fields):
        if self._log is None:
            return
        with contextlib.suppress(Exception):  # a broken log must not stop the server
            self._log({"level": level, "event": event, **fields})
