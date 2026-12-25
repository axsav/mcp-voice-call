import json
import time
import urllib.error
from pathlib import Path

import pytest
from mcp_voice_call.api import FileKeyClient, ServerClient, ServerError, is_call_page

from tests.conftest import ID, JOIN_SECRET, KEY, TICKET, page_urls

NOT_FOUND = {"error": {"type": "call_not_found", "message": "No such call."}}


def test_create_sends_the_key_and_the_body(http, client):
    join_url, open_url = page_urls(http.url)
    http.reply("POST", "/v1/calls", 201, {"id": ID, "status": "ringing", "join_url": join_url, "open_url": open_url})
    made = client.create("cp", "Gate is green", 120)
    r = http.requests[0]
    assert (r.method, r.path) == ("POST", "/v1/calls")
    assert r.headers["Authorization"] == "Bearer " + KEY and r.headers["User-Agent"].startswith("mcp-voice-call/")
    assert json.loads(r.body) == {"caller": "cp", "reason": "Gate is green", "ring_timeout_s": 120}
    assert (made["join_url"], made["open_url"]) == (join_url, open_url)


def test_reason_is_left_out_when_none(http, client):
    http.reply("POST", "/v1/calls", 201, {"id": ID})
    client.create("x", None, 60)
    assert json.loads(http.requests[0].body) == {"caller": "x", "ring_timeout_s": 60}


def test_create_sends_owner_pid_only_when_given(http, client):
    http.reply("POST", "/v1/calls", 201, {"id": ID})
    client.create("x", None, 60, owner_pid=4321)
    client.create("x", None, 60)
    assert json.loads(http.requests[0].body) == {"caller": "x", "ring_timeout_s": 60, "owner_pid": 4321}
    assert "owner_pid" not in json.loads(http.requests[1].body)


def test_adopt_posts_the_owner_pid(http, client):
    http.reply("POST", "/v1/sessions/s1/adopt", 204)
    assert client.adopt("s1", 4321) is None
    r = http.requests[0]
    assert (r.method, r.path) == ("POST", "/v1/sessions/s1/adopt") and json.loads(r.body) == {"owner_pid": 4321}


def test_file_key_client_passes_owner_pid_and_adopt(http, key_file):
    http.reply("POST", "/v1/calls", 201, {"id": ID})
    http.reply("POST", "/v1/sessions/s1/adopt", 204)
    c = FileKeyClient(http.url, key_file)
    c.create("x", None, 60, 77)
    c.adopt("s1", 77, 1.5)
    assert json.loads(http.requests[0].body)["owner_pid"] == 77
    assert json.loads(http.requests[1].body) == {"owner_pid": 77}


def test_status_path(http, client):
    http.reply("GET", "/v1/calls/", 200, {"id": ID, "status": "ringing"})
    assert client.status(ID, 10)["status"] == "ringing"
    assert (http.requests[0].method, http.requests[0].path) == ("GET", f"/v1/calls/{ID}?wait=10")


def test_listen_path(http, client):
    http.reply("GET", f"/v1/calls/{ID}", 200, {"id": ID, "status": "answered"})
    http.reply("GET", f"/v1/calls/{ID}/listen", 200, {"status": "silence"})
    assert client.listen(ID, 3, 10) == {"status": "silence"}
    assert http.requests[0].path == f"/v1/calls/{ID}/listen?after=3&wait=10"


def test_a_background_listen_says_so(http, client):
    http.reply("GET", f"/v1/calls/{ID}/listen", 200, {"status": "silence"})
    client.listen(ID, 3, 10, background=True)
    client.listen(ID, 3, 10, background=False)
    client.listen(ID, 3, 10, background=True, fresh=True)
    assert [r.path for r in http.requests] == [f"/v1/calls/{ID}/listen?after=3&wait=10&background=1",
                                               f"/v1/calls/{ID}/listen?after=3&wait=10",
                                               f"/v1/calls/{ID}/listen?after=3&wait=10&background=1&fresh=1"]


def test_file_key_client_passes_the_background_flag(http, key_file):
    http.reply("GET", f"/v1/calls/{ID}/listen", 200, {"status": "silence"})
    c = FileKeyClient(http.url, key_file)
    c.listen(ID, 0, 5, background=True)
    c.listen(ID, 0, 5)
    c.listen(ID, 0, 5, background=True, fresh=True)
    assert [r.path for r in http.requests] == [f"/v1/calls/{ID}/listen?after=0&wait=5&background=1",
                                               f"/v1/calls/{ID}/listen?after=0&wait=5",
                                               f"/v1/calls/{ID}/listen?after=0&wait=5&background=1&fresh=1"]


def test_say_body_is_utf8(http, client):
    http.reply("POST", f"/v1/calls/{ID}/say", 200, {"status": "spoken", "spoken_text": "Zdravo, Đorđe", "first_audio_ms": 120})
    out = client.say(ID, "Zdravo, Đorđe")
    r = http.requests[0]
    assert r.path == f"/v1/calls/{ID}/say"
    assert r.body == json.dumps({"text": "Zdravo, Đorđe", "wait": True}, ensure_ascii=False).encode("utf-8")
    assert "Đorđe".encode() in r.body
    assert out["status"] == "spoken"


def test_say_sends_language_only_when_given(http, client):
    http.reply("POST", f"/v1/calls/{ID}/say", 200, {"status": "spoken", "reply_language": "it"})
    http.reply("POST", f"/v1/calls/{ID}/say", 200, {"status": "spoken"})
    client.say(ID, "Ciao", language="it")
    client.say(ID, "Hi")
    assert json.loads(http.requests[0].body) == {"text": "Ciao", "wait": True, "language": "it"}
    assert json.loads(http.requests[1].body) == {"text": "Hi", "wait": True}


def test_end_is_quiet_on_204_and_on_404_call_not_found(http, client):
    http.reply("DELETE", f"/v1/calls/{ID}", 204)
    http.reply("DELETE", f"/v1/calls/{ID}", 404, NOT_FOUND)
    assert client.end(ID) is None
    assert client.end(ID) is None
    assert [(r.method, r.path) for r in http.requests] == [("DELETE", f"/v1/calls/{ID}")] * 2


def test_end_can_say_the_session_closed(http, client):
    http.reply("DELETE", f"/v1/calls/{ID}", 204)  # the fake matches replies on the path without its query
    assert client.end(ID, reason="agent_gone") is None
    assert [(r.method, r.path) for r in http.requests] == [("DELETE", f"/v1/calls/{ID}?reason=agent_gone")]


def test_end_raises_on_other_errors(http, client):
    http.reply("DELETE", "/v1/calls/", 401, {"error": {"type": "unauthorized", "message": "Bad key."}})
    with pytest.raises(ServerError) as e:
        client.end(ID)
    assert e.value.kind == "unauthorized"


def test_error_body_becomes_kind_and_message(http, client):
    http.reply("POST", "/v1/calls", 409, {"error": {"type": "call_in_progress", "message": "another call is in progress"}})
    with pytest.raises(ServerError) as e:
        client.create("x", None, 300)
    assert (e.value.status, e.value.kind) == (409, "call_in_progress") and "in progress" in e.value.message


def test_non_json_error_is_http_status(http, client):
    http.reply("GET", "/v1/calls/", 502, "<html>Bad Gateway</html>")
    with pytest.raises(ServerError) as e:
        client.status(ID)
    assert (e.value.status, e.value.kind) == (502, "http_502")


def test_unreachable(closed_port):
    with pytest.raises(ServerError) as e:
        ServerClient(closed_port, KEY).status(ID)
    assert (e.value.status, e.value.kind) == (0, "unreachable")
    assert e.value.message == f"the voice server is not running at {closed_port}"


def test_timeout(http):
    http.reply("GET", "/v1/calls/", 200, {"status": "ringing"}, delay_s=1.0)
    c = ServerClient(http.url, KEY, slack_s=0.2)
    t0 = time.monotonic()
    with pytest.raises(ServerError) as e:
        c.status(ID)
    assert e.value.kind == "timeout" and e.value.status is None
    assert time.monotonic() - t0 < 1.0


def test_say_uses_its_own_timeout(http):
    http.reply("POST", "/v1/calls/", 200, {"status": "spoken"}, delay_s=0.4)
    c = ServerClient(http.url, KEY, slack_s=0.1, say_timeout_s=3.0)
    assert c.say(ID, "hi")["status"] == "spoken"


def test_redirect_is_refused_and_the_key_is_not_forwarded(http, other):
    http.reply("GET", "/v1/calls/", 302, None, headers={"Location": other.url + "/steal"})
    c = ServerClient(http.url, KEY)
    with pytest.raises(ServerError) as e:
        c.status(ID)
    assert (e.value.status, e.value.kind) == (302, "http_302")
    assert other.requests == []


def test_response_over_one_mebibyte_is_refused(http, client):
    http.reply("GET", "/v1/calls/", 200, b'{"pad": "' + b"x" * (1024 * 1024) + b'"}')
    with pytest.raises(ServerError) as e:
        client.status(ID)
    assert e.value.kind == "bad_response"


def test_success_that_is_not_a_json_object_is_bad_response(http, client):
    http.reply("GET", "/v1/calls/", 200, "not json")
    with pytest.raises(ServerError) as e:
        client.status(ID)
    assert e.value.kind == "bad_response"
    http.reply("GET", "/v1/calls/", 200, [1, 2])
    with pytest.raises(ServerError) as e:
        client.status(ID)
    assert e.value.kind == "bad_response"


def test_error_text_never_contains_the_key(http, client, closed_port):
    http.reply("GET", "/v1/calls/", 401, {"error": {"type": "unauthorized", "message": f"Rejected {KEY}"}})
    with pytest.raises(ServerError) as e:
        client.status(ID)
    assert KEY not in e.value.message and KEY not in str(e.value) and KEY not in e.value.kind
    with pytest.raises(ServerError) as e2:
        ServerClient(closed_port, KEY).status(ID)
    assert KEY not in e2.value.message and KEY not in str(e2.value)


PROXY_VARS = ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY")


def test_proxy_settings_are_ignored(http, other, monkeypatch):
    for name in PROXY_VARS:
        monkeypatch.setenv(name, other.url)
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    http.reply("GET", "/v1/calls/", 200, {"id": ID, "status": "ringing"})
    c = ServerClient(http.url, KEY)
    assert c.status(ID)["status"] == "ringing"
    assert len(http.requests) == 1 and other.requests == []


class _Recorder:
    """Stands in for the client's opener: records the timeout of each request and answers a fixed body."""

    def __init__(self):
        self.timeouts = []

    def open(self, req, timeout):
        self.timeouts.append(timeout)
        import io

        class _Resp(io.BytesIO):
            pass

        return _Resp(b'{"status": "silence"}')


def test_each_request_gets_its_timeout():
    c = ServerClient("http://127.0.0.1:9", KEY, slack_s=15.0)
    c._opener = rec = _Recorder()
    c.listen(ID, 0, 10)
    c.status(ID, 7)
    c.say(ID, "hi")
    c.say(ID, "hi", timeout_s=12.5)
    c.create("x", None, 60)
    c.end(ID, timeout_s=3)
    c.heartbeat(ID)
    assert rec.timeouts == [10 + 15.0, 7 + 15.0, 100.0, 12.5, 15.0, 3, 15.0]


def test_server_error_text_is_capped(http, client):
    http.reply("GET", "/v1/calls/", 400, {"error": {"type": "t" * 500, "message": "m" * 5000}})
    with pytest.raises(ServerError) as e:
        client.status(ID)
    assert e.value.kind == "t" * 64 and e.value.message == "m" * 300


def test_the_key_is_redacted_before_the_message_is_cut(http, client):
    http.reply("GET", "/v1/calls/", 401, {"error": {"type": "unauthorized", "message": "x" * 295 + KEY}})
    with pytest.raises(ServerError) as e:
        client.status(ID)
    assert KEY[:10] not in e.value.message and len(e.value.message) == 300


@pytest.mark.parametrize("make", [
    lambda url: ServerClient(url, "k" * 20 + "\u2013").status(ID),  # a header that cannot be encoded
    lambda url: ServerClient(url, KEY).say(ID, "lone \ud800 surrogate"),  # a body that cannot be encoded
    lambda url: ServerClient("https://bad..example", KEY).status(ID),  # a host that cannot be encoded
])
def test_a_request_that_cannot_be_built_is_bad_request(http, make):
    with pytest.raises(ServerError) as e:
        make(http.url)
    assert (e.value.status, e.value.kind, e.value.message) == (None, "bad_request", "the request could not be built")
    assert http.requests == []


def test_the_error_response_is_closed(http, client, monkeypatch):
    closed = []
    original = urllib.error.HTTPError.close
    monkeypatch.setattr(urllib.error.HTTPError, "close", lambda self: (closed.append(self.code), original(self)))
    http.reply("GET", "/v1/calls/", 404, NOT_FOUND)
    with pytest.raises(ServerError):
        client.status(ID)
    assert 404 in closed


def test_paused_posts_and_404_raises(http, client):
    http.reply("POST", f"/v1/calls/{ID}/paused", 204)
    assert client.paused(ID) is None
    assert [(r.method, r.path) for r in http.requests] == [("POST", f"/v1/calls/{ID}/paused")]
    http.reply("POST", f"/v1/calls/{ID}/paused", 404, NOT_FOUND)
    with pytest.raises(ServerError):
        client.paused(ID)


def test_heartbeat_posts_and_404_raises(http, client):
    http.reply("POST", f"/v1/calls/{ID}/heartbeat", 204)
    assert client.heartbeat(ID) is None
    assert [(r.method, r.path) for r in http.requests] == [("POST", f"/v1/calls/{ID}/heartbeat")]
    http.reply("POST", f"/v1/calls/{ID}/heartbeat", 404, NOT_FOUND)
    with pytest.raises(ServerError) as e:
        client.heartbeat(ID)
    assert e.value.status == 404


def test_session_calls_hit_their_routes(http, client):
    sid = "sess-1"
    http.reply("POST", f"/v1/calls/{ID}/session", 204)
    http.reply("GET", f"/v1/sessions/{sid}/wake", 200, {"status": "wake", "items": []})
    http.reply("POST", f"/v1/sessions/{sid}/escape", 204)
    http.reply("POST", f"/v1/sessions/{sid}/typed", 204)
    http.reply("POST", f"/v1/calls/{ID}/ack", 204)
    assert client.bind(ID, sid) is None
    assert client.wake(sid, 25) == {"status": "wake", "items": []}
    assert client.escape(sid) is None and client.typed(sid) is None and client.ack(ID, 4) is None
    assert [(r.method, r.path) for r in http.requests] == [
        ("POST", f"/v1/calls/{ID}/session"), ("GET", f"/v1/sessions/{sid}/wake?wait=25"),
        ("POST", f"/v1/sessions/{sid}/escape"), ("POST", f"/v1/sessions/{sid}/typed"),
        ("POST", f"/v1/calls/{ID}/ack")]
    assert json.loads(http.requests[0].body) == {"session_id": sid}
    assert json.loads(http.requests[4].body) == {"through": 4}


def test_session_calls_raise_on_404(http, client):
    http.reply("GET", "/v1/sessions/s/wake", 404, NOT_FOUND)
    with pytest.raises(ServerError) as e:
        client.wake("s", 1)
    assert e.value.status == 404


def test_session_calls_get_their_timeouts():
    c = ServerClient("http://127.0.0.1:9", KEY, slack_s=15.0)
    c._opener = rec = _Recorder()
    c.bind(ID, "s")
    c.wake("s", 20)
    c.escape("s")
    c.typed("s")
    c.ack(ID, 1)
    c.escape("s", timeout_s=1.5)
    assert rec.timeouts == [3.0, 35.0, 3.0, 3.0, 2.0, 1.5]


def test_file_key_client_forwards_the_session_calls(http, key_file):
    http.reply("POST", f"/v1/calls/{ID}/ack", 204)
    http.reply("POST", "/v1/sessions/s/escape", 204)
    c = FileKeyClient(http.url, key_file)
    c.ack(ID, 2)
    c.escape("s")
    assert [r.path for r in http.requests] == [f"/v1/calls/{ID}/ack", "/v1/sessions/s/escape"]


def test_server_down_failed_plain_detail(closed_port, key_file):
    from mcp_voice_call.calls import CallDesk

    desk = CallDesk(FileKeyClient(closed_port, key_file))
    assert desk.call_user("cp", "Hello.") == {
        "call": "failed", "detail": f"the voice server is not running at {closed_port}"}


def test_file_key_client_sends_the_key_from_the_file(http, key_file):
    http.reply("GET", "/v1/calls/", 200, {"id": ID, "status": "ringing"})
    assert FileKeyClient(http.url, key_file).status(ID)["status"] == "ringing"
    assert http.requests[0].headers["Authorization"] == "Bearer " + KEY


def test_file_key_client_picks_up_a_fixed_file_without_a_restart(http, tmp_path):
    path = tmp_path / "client.key"
    path.write_text("", encoding="utf-8")
    c = FileKeyClient(http.url, str(path))
    with pytest.raises(ServerError) as e:
        c.status(ID)
    assert e.value.kind == "key_file" and "empty" in e.value.message and http.requests == []
    path.write_text(KEY, encoding="utf-8")
    http.reply("GET", "/v1/calls/", 200, {"id": ID, "status": "ringing"})
    assert c.status(ID)["status"] == "ringing"


def test_file_key_client_rereads_the_file_after_a_401(http, tmp_path):
    new_key = "mvc_" + "n" * 43
    path = tmp_path / "client.key"
    path.write_text(KEY, encoding="utf-8")
    c = FileKeyClient(http.url, str(path))
    http.reply("GET", "/v1/calls/", 401, {"error": {"type": "invalid_api_key", "message": "Bad key."}})
    http.reply("GET", "/v1/calls/", 200, {"id": ID, "status": "ringing"})
    with pytest.raises(ServerError) as e:
        c.status(ID)
    assert e.value.status == 401
    path.write_text(new_key, encoding="utf-8")  # the server's keys were reset and the key file rewritten
    assert c.status(ID)["status"] == "ringing"
    assert [r.headers["Authorization"] for r in http.requests] == ["Bearer " + KEY, "Bearer " + new_key]


# --- HTTPS with the server's local root ---

def _tls_get(tls_http, **options):
    tls_http.reply("GET", "/v1/calls/", 200, {"id": ID, "status": "ringing"})
    return ServerClient(tls_http.url, KEY, **options).status(ID)


def test_https_with_ca_file_trusts_that_root(tls_http):
    assert _tls_get(tls_http, ca_file=tls_http.ca_file)["status"] == "ringing"
    assert tls_http.requests[0].headers["Authorization"] == "Bearer " + KEY


def test_https_without_ca_file_names_the_setting(tls_http):
    with pytest.raises(ServerError) as e:
        _tls_get(tls_http)
    assert e.value.kind == "certificate" and "ca_file" in e.value.message and "root.crt" in e.value.message
    assert KEY not in str(e.value)
    assert tls_http.requests == []  # the key was never sent to a server that could not be verified


def test_a_ca_file_trusts_only_its_own_root(tls_http, tmp_path):
    import trustme

    other_root = tmp_path / "other.crt"
    other_root.write_bytes(trustme.CA().cert_pem.bytes())
    with pytest.raises(ServerError) as e:
        _tls_get(tls_http, ca_file=str(other_root))
    assert e.value.kind == "certificate" and tls_http.requests == []


@pytest.mark.parametrize("problem", ["missing", "not a cert"])
def test_ca_file_missing_or_not_a_cert(http, key_file, tmp_path, problem):
    path = tmp_path / "root.crt"
    if problem == "not a cert":
        path.write_text("private-words-in-the-file", encoding="utf-8")
    c = FileKeyClient(http.url, key_file, ca_file=str(path))  # starting never fails
    with pytest.raises(ServerError) as e:
        c.status(ID)
    assert e.value.kind == "ca_file" and "ca_file" in e.value.message and str(path) in e.value.message
    assert "private-words" not in str(e.value) and KEY not in str(e.value)
    assert http.requests == []


def test_a_fixed_ca_file_is_read_again(tls_http, key_file, tmp_path):
    path = tmp_path / "late.crt"
    c = FileKeyClient(tls_http.url, key_file, ca_file=str(path))
    tls_http.reply("GET", "/v1/calls/", 200, {"id": ID, "status": "ringing"})
    with pytest.raises(ServerError):
        c.status(ID)
    path.write_bytes(Path(tls_http.ca_file).read_bytes())
    assert c.status(ID)["status"] == "ringing"


def test_redirects_and_proxies_still_refused_over_https(tls_http, http, monkeypatch):
    tls_http.reply("GET", "/v1/calls/", 302, None, headers={"Location": http.url + "/v1/calls/x"})
    http.reply("GET", "/v1/calls/", 200, {"id": ID})
    with pytest.raises(ServerError) as e:
        ServerClient(tls_http.url, KEY, ca_file=tls_http.ca_file).status(ID)
    assert e.value.status == 302 and http.requests == []
    # an environment proxy that nothing listens on must not be used
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
    tls_http.reply("GET", "/v1/calls/", 200, {"id": ID, "status": "ringing"})
    assert ServerClient(tls_http.url, KEY, ca_file=tls_http.ca_file).status(ID)["status"] == "ringing"


@pytest.mark.parametrize("value", [None, "", "${user_config.ca_file}"])
def test_an_unset_or_unresolved_ca_file_means_the_system_roots(http, value):
    http.reply("GET", "/v1/calls/", 200, {"id": ID, "status": "ringing"})
    assert ServerClient(http.url, KEY, ca_file=value).status(ID)["status"] == "ringing"


def test_a_set_ca_file_that_does_not_verify_says_so_and_names_the_settings(tls_http, tmp_path):
    import trustme

    other_root = tmp_path / "other.crt"
    other_root.write_bytes(trustme.CA().cert_pem.bytes())
    with pytest.raises(ServerError) as e:
        _tls_get(tls_http, ca_file=str(other_root))
    assert e.value.kind == "certificate"
    assert "not signed by the root in ca_file" in e.value.message and "server_url" in e.value.message
    assert "set ca_file" not in e.value.message and KEY not in str(e.value)


def test_a_replaced_root_is_picked_up_without_a_restart(tls_http, key_file, tmp_path):
    import trustme

    path = tmp_path / "mine.crt"
    path.write_bytes(trustme.CA().cert_pem.bytes())  # the old root
    c = FileKeyClient(tls_http.url, key_file, ca_file=str(path))
    tls_http.reply("GET", "/v1/calls/", 200, {"id": ID, "status": "ringing"})
    with pytest.raises(ServerError) as e:
        c.status(ID)
    assert e.value.kind == "certificate"
    path.write_bytes(Path(tls_http.ca_file).read_bytes())  # the right root, same path
    assert c.status(ID)["status"] == "ringing"


def test_speech_posts_the_setting_and_the_value(http, client):
    answer = {"speech": {"speed": "fast", "pace": "normal", "listening": "accurate"}}
    http.reply("POST", f"/v1/calls/{ID}/speech", 200, answer)
    assert client.speech(ID, "speed", "fast") == answer
    r = http.requests[0]
    assert (r.method, r.path) == ("POST", f"/v1/calls/{ID}/speech")
    assert json.loads(r.body) == {"setting": "speed", "value": "fast"}


def test_an_unknown_setting_surfaces_as_a_server_error(http, client):
    http.reply("POST", f"/v1/calls/{ID}/speech", 400, {"error": {"type": "unknown_setting", "message": "No such value."}})
    with pytest.raises(ServerError) as caught:
        client.speech(ID, "speed", "long")
    assert (caught.value.status, caught.value.kind) == (400, "unknown_setting")


def test_file_key_client_passes_speech_on(http, key_file):
    http.reply("POST", f"/v1/calls/{ID}/speech", 200, {"speech": {}})
    FileKeyClient(http.url, key_file).speech(ID, "pace", "long")
    assert json.loads(http.requests[0].body) == {"setting": "pace", "value": "long"}


SERVER = "http://127.0.0.1:8765"
PAGE = f"/call/#open.{ID}.{TICKET}"


@pytest.mark.parametrize(("server", "url"), [
    (SERVER, SERVER + PAGE),
    (SERVER, f"{SERVER}/call/#{ID}.{JOIN_SECRET}"),
    ("http://localhost:8765", SERVER + PAGE),  # a server on this computer names itself by its own loopback address
    ("http://127.0.0.1:8765/", "http://[::1]:8765" + PAGE),
    ("https://voice.example", "https://voice.example:443" + PAGE),
    ("https://Voice.Example:8443", "https://voice.example:8443" + PAGE),
])
def test_the_call_page_of_the_server_is_accepted(server, url):
    assert is_call_page(server, url) is True


@pytest.mark.parametrize("url", [
    "https://elsewhere.example" + PAGE,  # another site
    "http://127.0.0.1:9000" + PAGE,  # another program on this computer
    "https://127.0.0.1:8765" + PAGE,
    "file:///C:/Windows/System32/calc.exe",
    "//share/tool.exe",
    "C:/tool.exe",
    "javascript:alert(1)",
    SERVER + "/call/?next=x#open.a.b",
    SERVER + "/other/#open.a.b",
    SERVER + "/call/#open",
    SERVER + "/call/#open.a.b.c",
    SERVER + "/call/",
    SERVER + "/call/#open.a.b c",
    f"http://127.0.0.1:8765@elsewhere.example{PAGE}",
    f"http://elsewhere.example\\@127.0.0.1:8765{PAGE}",
    f"http://127.0.0.1:8765%2f.elsewhere.example{PAGE}",
    "http://[::1" + PAGE,
    "",
    None,
    17,
])
def test_anything_else_is_not_the_call_page(url):
    assert is_call_page(SERVER, url) is False


def test_a_public_server_cannot_name_a_page_on_the_users_own_computer():
    assert is_call_page("https://voice.example", SERVER + PAGE) is False
    assert is_call_page("http://127.0.0.1:8765", "https://voice.example" + PAGE) is False


def test_create_drops_a_link_that_is_not_the_servers_call_page(http, client):
    join_url, _ = page_urls(http.url)
    http.reply("POST", "/v1/calls", 201, {"id": ID, "status": "ringing", "join_url": join_url,
                                        "open_url": "file:///C:/Windows/System32/calc.exe"})
    made = client.create("cp", None, 120)
    assert made["join_url"] == join_url and "open_url" not in made


@pytest.mark.parametrize("url", ["http://192.168.1.50:8765", "http://voice.example", "http://localhost.example:8765"])
def test_plain_http_to_another_computer_is_refused_before_the_key_is_sent(url):
    with pytest.raises(ServerError) as e:
        ServerClient(url, KEY)
    assert (e.value.status, e.value.kind) == (None, "server_url")
    assert "plain http" in e.value.message and KEY not in e.value.message


@pytest.mark.parametrize("url", ["ftp://127.0.0.1", "file:///etc/passwd", "127.0.0.1:8765", "http://user@127.0.0.1:8765", ""])
def test_an_address_that_is_not_http_or_https_is_refused(url):
    with pytest.raises(ServerError) as e:
        ServerClient(url, KEY)
    assert e.value.kind == "server_url"


@pytest.mark.parametrize("url", ["http://127.0.0.1:8765", "http://localhost:8765", "http://[::1]:8765", "http://127.0.0.2",
                                 "https://192.168.1.50:8443", "https://voice.example"])
def test_this_computer_over_http_and_any_computer_over_https_are_accepted(url):
    ServerClient(url, KEY)


def test_the_file_key_client_reports_a_refused_address_at_the_first_request(tmp_path):
    key_file = tmp_path / "key"
    key_file.write_text(KEY, encoding="utf-8")
    client = FileKeyClient("http://192.168.1.50:8765", str(key_file))
    with pytest.raises(ServerError) as e:
        client.status(ID)
    assert e.value.kind == "server_url"
