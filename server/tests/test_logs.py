import io
import json
import logging
import sys

import pytest
from mvc_server import logs

AT = 1764072000.25  # 2025-11-25T12:00:00.250Z


def record(msg="call: say accepted", args=(), level=logging.INFO, exc_info=None, **extra):
    r = logging.LogRecord("mvc_server.call", level, __file__, 1, msg, args, exc_info)
    r.created = AT
    r.__dict__.update(extra)
    return r


def formatted(r, service="mvc-server"):
    out = logs.JsonFormatter(service).format(r)
    assert "\n" not in out  # one object per line
    return out


def test_a_plain_record_is_one_json_object():
    line = json.loads(formatted(record("say of %d chars", (12,))))
    assert line == {"ts": "2025-11-25T12:00:00.250Z", "level": "info", "service": "mvc-server", "msg": "say of 12 chars"}
    assert list(line) == ["ts", "level", "service", "msg"]


def test_the_call_id_comes_from_extra():
    line = json.loads(formatted(record(call_id="c1")))
    assert line["call_id"] == "c1"
    assert list(line) == ["ts", "level", "service", "msg", "call_id"]


def test_an_exception_gives_its_type_but_never_its_message_or_traceback():
    try:
        raise RuntimeError("what the user said")
    except RuntimeError:
        r = record("stt failed", (), logging.ERROR, sys.exc_info(), call_id="c1")
    out = formatted(r, "mvc-stt")
    line = json.loads(out)
    assert (line["level"], line["exception_type"], line["service"]) == ("error", "RuntimeError", "mvc-stt")
    assert "what the user" not in out and "Traceback" not in out


@pytest.mark.parametrize("level, name", [(logging.DEBUG, "debug"), (logging.INFO, "info"),
                                         (logging.WARNING, "warning"), (logging.ERROR, "error"),
                                         (logging.CRITICAL, "critical")])
def test_level_names(level, name):
    assert json.loads(formatted(record(level=level)))["level"] == name


@pytest.fixture
def restored_logging():
    loggers = [logging.getLogger(name) for name in ("", "uvicorn", "uvicorn.error", "httpx")]
    saved = [(lg, lg.handlers[:], lg.level, [(h, h.formatter) for h in lg.handlers], lg.filters[:]) for lg in loggers]
    yield
    for lg, handlers, level, formatters, filters in saved:
        lg.handlers[:] = handlers
        lg.filters[:] = filters
        lg.setLevel(level)
        for h, f in formatters:
            h.setFormatter(f)


def test_install_writes_the_services_and_uvicorns_lines_as_json(restored_logging):
    uvicorn_out = io.StringIO()
    logging.getLogger("uvicorn").addHandler(logging.StreamHandler(uvicorn_out))  # what uvicorn's own config sets up
    logs.install("mvc-server")
    root = logging.getLogger()
    assert root.level == logging.INFO and any(isinstance(h.formatter, logs.JsonFormatter) for h in root.handlers)
    logging.getLogger("uvicorn.error").info("Application startup complete.")
    assert json.loads(uvicorn_out.getvalue())["service"] == "mvc-server"
    assert logging.getLogger("httpx").getEffectiveLevel() == logging.WARNING  # its INFO lines carry URLs and the prompt


def test_install_drops_uvicorns_line_for_each_websocket(restored_logging):
    out = io.StringIO()
    logging.getLogger("uvicorn").addHandler(logging.StreamHandler(out))
    logs.install("mvc-server")
    logs.install("mvc-server")  # a second install adds no second filter
    uvicorn = logging.getLogger("uvicorn.error")
    assert len(uvicorn.filters) == 1
    # the three lines of uvicorn's WebSocket code: the path and query are the client's own text
    uvicorn.info('%s - "WebSocket %s" [accepted]', "203.0.113.9:4711", "/v1/calls/x/ws?text-of-the-clients-choosing")
    uvicorn.info('%s - "WebSocket %s" 403', "203.0.113.9:4711", "/anything")
    uvicorn.info('%s - "WebSocket %s" %d', "203.0.113.9:4711", "/anything", 404)
    assert out.getvalue() == ""
    uvicorn.info("connection open")
    uvicorn.error("ASGI callable returned without sending handshake.")
    assert [json.loads(line)["msg"] for line in out.getvalue().splitlines()] == [
        "connection open", "ASGI callable returned without sending handshake."]
