"""Log lines as JSON, one object per line.

Fields: ts (UTC, milliseconds), level (lower case), service, msg, call_id (passed as extra={"call_id": ...};
omitted when absent) and exception_type when the record carries an exception. An exception gives its type name
only: its message and traceback can carry spoken text.
"""
import json
import logging
from datetime import datetime, timezone

_LEVELS = ((logging.CRITICAL, "critical"), (logging.ERROR, "error"), (logging.WARNING, "warning"),
           (logging.INFO, "info"), (logging.DEBUG, "debug"))


def _level(levelno: int) -> str:
    return next((name for floor, name in _LEVELS if levelno >= floor), "debug")


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str):
        super().__init__()
        self._service = service

    def format(self, record: logging.LogRecord) -> str:
        at = datetime.fromtimestamp(record.created, timezone.utc)
        line = {"ts": at.strftime("%Y-%m-%dT%H:%M:%S.") + f"{at.microsecond // 1000:03d}Z",
                "level": _level(record.levelno), "service": self._service, "msg": record.getMessage()}
        call_id = getattr(record, "call_id", None)
        if call_id is not None:
            line["call_id"] = str(call_id)
        if isinstance(record.exc_info, tuple) and record.exc_info[0] is not None:
            line["exception_type"] = record.exc_info[0].__name__
        return json.dumps(line, ensure_ascii=False, separators=(",", ":"))


def install(service: str) -> None:
    """Make every log line of this process one JSON object on stderr, from INFO up.

    The root logger gets a JSON handler; uvicorn's own handlers (on "uvicorn" and "uvicorn.error", which uvicorn's
    config keeps off the root logger) get the same formatter. httpx logs every request's URL at INFO, query string
    included, and the prompt can travel there: httpx is held at WARNING, and so is httpx2, the name the model
    download's client logs under.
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
    for name in ("httpx", "httpx2"):
        logging.getLogger(name).setLevel(logging.WARNING)
