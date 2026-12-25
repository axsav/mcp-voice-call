"""Log lines as JSON, one object per line: ts, level, service, msg, call_id.

call_id is the call's id, passed as extra={"call_id": ...} and omitted when absent. exception_type is added when
the record carries an exception: its type name only, because its message and traceback can carry spoken text.
Callers never put text said or heard, the caller, the reason or any key or secret in a message.
"""
import json
import logging
from datetime import datetime, timezone


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str):
        super().__init__()
        self._service = service

    def format(self, record: logging.LogRecord) -> str:
        at = datetime.fromtimestamp(record.created, timezone.utc)
        line = {"ts": at.strftime("%Y-%m-%dT%H:%M:%S.") + f"{at.microsecond // 1000:03d}Z",
                "level": record.levelname.lower(), "service": self._service, "msg": record.getMessage()}
        call_id = getattr(record, "call_id", None)
        if call_id is not None:
            line["call_id"] = str(call_id)
        if isinstance(record.exc_info, tuple) and record.exc_info[0] is not None:
            line["exception_type"] = record.exc_info[0].__name__
        return json.dumps(line, ensure_ascii=False, separators=(",", ":"))


class _NoSocketPaths(logging.Filter):
    """Drops uvicorn's line for each WebSocket it accepts or refuses. That line carries the path and query the client
    chose, so anyone who can connect could write text of their own into the log, and as much of it as they like.
    The server's own lines say what happened to a call's socket."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not (isinstance(record.msg, str) and '"WebSocket %s"' in record.msg)


def install(service: str) -> None:
    """Make every log line of this process one JSON object on stderr, from INFO up.

    The root logger gets a JSON handler; uvicorn's own handlers (on "uvicorn" and "uvicorn.error", which uvicorn's
    config keeps off the root logger) get the same formatter. httpx logs every request's URL at INFO, query string
    included, and the listening service's prompt travels there: httpx is held at WARNING. uvicorn's line for each
    WebSocket, which no setting of uvicorn switches off, is dropped.
    """
    formatter = JsonFormatter(service)
    root = logging.getLogger()
    if not any(isinstance(h.formatter, JsonFormatter) for h in root.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(formatter)
        root.addHandler(handler)
    root.setLevel(logging.INFO)
    for name in ("uvicorn", "uvicorn.error"):
        for handler in logging.getLogger(name).handlers:
            handler.setFormatter(formatter)
    sockets = logging.getLogger("uvicorn.error")  # the logger uvicorn's WebSocket code writes to
    if not any(isinstance(f, _NoSocketPaths) for f in sockets.filters):
        sockets.addFilter(_NoSocketPaths())
    logging.getLogger("httpx").setLevel(logging.WARNING)
