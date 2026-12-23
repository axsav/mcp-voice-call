import io
import json
import logging
import sys

import pytest
from app import logs

AT = 1764072000.25  # 2025-11-25T12:00:00.250Z


def record(msg="transcribed %d bytes", args=(12,), level=logging.INFO, exc_info=None, **extra):
    r = logging.LogRecord("app.server", level, __file__, 1, msg, args, exc_info)
    r.created = AT
    r.__dict__.update(extra)
    return r


def formatted(r, service="stt"):
    out = logs.JsonFormatter(service).format(r)
    assert "\n" not in out  # one object per line
    return out


def test_a_plain_record_is_one_json_object():
    line = json.loads(formatted(record()))
    assert line == {"ts": "2025-11-25T12:00:00.250Z", "level": "info", "service": "stt", "msg": "transcribed 12 bytes"}


def test_the_call_id_from_extra_is_included():
    line = json.loads(formatted(record(call_id="c1")))
    assert line["call_id"] == "c1"


def test_an_exception_gives_its_type_but_never_its_message_or_traceback():
    try:
        raise RuntimeError("spoken words")
    except RuntimeError:
        r = record("stt failed", (), logging.ERROR, sys.exc_info())
    out = formatted(r)
    line = json.loads(out)
    assert (line["level"], line["exception_type"]) == ("error", "RuntimeError")
    assert "spoken" not in out and "Traceback" not in out


@pytest.mark.parametrize("level, name", [(logging.DEBUG, "debug"), (logging.INFO, "info"),
                                         (logging.WARNING, "warning"), (logging.ERROR, "error"),
                                         (logging.CRITICAL, "critical")])
def test_level_names(level, name):
    assert json.loads(formatted(record(level=level)))["level"] == name


@pytest.fixture
def restored_logging():
    loggers = [logging.getLogger(name) for name in ("", "uvicorn", "uvicorn.error", "httpx")]
    saved = [(lg, lg.handlers[:], lg.level, [(h, h.formatter) for h in lg.handlers]) for lg in loggers]
    yield
    for lg, handlers, level, formatters in saved:
        lg.handlers[:] = handlers
        lg.setLevel(level)
        for h, f in formatters:
            h.setFormatter(f)


def test_install_writes_the_services_and_uvicorns_lines_as_json(restored_logging):
    uvicorn_out = io.StringIO()
    logging.getLogger("uvicorn").addHandler(logging.StreamHandler(uvicorn_out))
    logs.install("stt")
    root = logging.getLogger()
    assert root.level == logging.INFO and any(isinstance(h.formatter, logs.JsonFormatter) for h in root.handlers)
    logging.getLogger("uvicorn.error").info("Application startup complete.")
    assert json.loads(uvicorn_out.getvalue())["service"] == "stt"
    assert logging.getLogger("httpx").getEffectiveLevel() == logging.WARNING
    assert logging.getLogger("httpx2").getEffectiveLevel() == logging.WARNING
