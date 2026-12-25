import json
import re
import socket
import ssl
import urllib.parse
import urllib.request
from pathlib import Path

import pytest
import trustme
from mcp_voice_call.api import ServerClient
from mcp_voice_call.calls import CallDesk

from tests.fakes import FakeClock, FakeHttp, ScriptedServer

KEY = "mvc_" + "k" * 43
ID = "A" * 22
JOIN_SECRET = "J" * 43
TICKET = "T" * 43
JOIN_URL = f"http://127.0.0.1:8765/call/#{ID}.{JOIN_SECRET}"
OPEN_URL = f"http://127.0.0.1:8765/call/#open.{ID}.{TICKET}"


class Opened:
    """An opener that records the URLs and says whether the page opened."""

    def __init__(self, result=True):
        self.result = result
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        return self.result


class Beats:
    """A heartbeat that records starts and stops."""

    def __init__(self):
        self.events = []

    def start(self, call_id):
        self.events.append(("start", call_id))

    def stop(self):
        self.events.append(("stop",))


def page_urls(base):
    """The join and open links a server at base answers with."""
    return f"{base}/call/#{ID}.{JOIN_SECRET}", f"{base}/call/#open.{ID}.{TICKET}"


def leads_to(file_link):
    """The link the page file behind file_link sends the browser to."""
    assert file_link.startswith("file:///")
    path = urllib.request.url2pathname(urllib.parse.urlsplit(file_link).path)
    page = Path(path).read_text(encoding="utf-8")
    return json.loads(re.search(r"location\.replace\((.*)\)</script>", page).group(1))


@pytest.fixture(autouse=True)
def _page_files_in_tmp(monkeypatch, tmp_path):
    """No test writes a page file into the real home or temporary folder, or asks the desktop about its browser."""
    from mcp_voice_call import opener, pagefile

    monkeypatch.setattr(pagefile, "_parent", lambda: str(tmp_path))
    monkeypatch.setattr(opener, "_ask", lambda *command: "")


@pytest.fixture
def http():
    server = FakeHttp()
    yield server
    server.stop()


@pytest.fixture
def tls_http(tmp_path):
    """An HTTPS server whose certificate a throwaway local root signed; .ca_file is that root as a file."""
    ca = trustme.CA()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("127.0.0.1").configure_cert(context)
    root = tmp_path / "root.crt"
    root.write_bytes(ca.cert_pem.bytes())
    server = FakeHttp(tls=context)
    server.ca_file = str(root)
    yield server
    server.stop()


@pytest.fixture
def other():
    server = FakeHttp()
    yield server
    server.stop()


@pytest.fixture
def client(http):
    return ServerClient(http.url, KEY)


@pytest.fixture
def closed_port():
    """A base URL on 127.0.0.1 where nothing listens."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return f"http://127.0.0.1:{port}"


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def gw(clock):
    return ScriptedServer(clock, call_id=ID, join_url=JOIN_URL, open_url=OPEN_URL)


@pytest.fixture
def log():
    """The events the desk logged, as dicts."""
    return []


@pytest.fixture
def opened():
    return Opened()


@pytest.fixture
def beats():
    return Beats()


@pytest.fixture
def desk(gw, clock, log, opened, beats):
    return CallDesk(gw, opener=opened, heartbeat=beats, clock=clock, log=log.append, pause=clock.advance)


@pytest.fixture
def desk_active(desk, gw):
    """A desk whose call was answered and whose opening was already spoken."""
    desk.call_user("cp", "Hello.")
    gw.answer_after(0)
    assert desk.listen(0)["call"] == "active"
    assert gw.said == ["Hello."]
    return desk


@pytest.fixture
def key_file(tmp_path):
    path = tmp_path / "client.key"
    path.write_text(KEY + "\n", encoding="utf-8")
    return str(path)
