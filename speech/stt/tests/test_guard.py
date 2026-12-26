
import pytest
from app import server as stt_server
from app.guard import POST_TYPE, is_local
from fastapi.testclient import TestClient


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("MVC_SKIP_LOAD", "1")
    return TestClient(stt_server._module_app())


def _post(client, **headers):
    return client.post("/transcribe", params={"languages": "en"}, content=b"\x00\x00" * 1600, headers=headers)


@pytest.mark.parametrize("host", ["stt:9200", "stt", "127.0.0.1:9200", "localhost", "172.18.0.3:9300", "[::1]:9200", "[fd00::2]",
                                  "my_service-2:80", "LOCALHOST:1", "host.docker.internal:9200",
                                  "speech-box.local", "gpu.home.arpa:9200", "nas.lan"])
def test_an_address_or_a_name_without_a_dot_is_local(host):
    assert is_local(host) is True


@pytest.mark.parametrize("host", ["rebind.example:9200", "rebind.example", "localhost.example", "example.", "a b", "",
                                  "127.0.0.1.example:9200", "internal.example", "x.internal.example:1", "a b.local", "x/y"])
def test_a_name_a_site_could_have_is_not_local(host):
    assert is_local(host) is False


def test_a_request_under_a_sites_name_is_refused(client):
    r = client.get("/health", headers={"Host": "rebind.example:9200"})
    assert r.status_code == 421 and r.json()["error"]["type"] == "misdirected_request"
    r = _post(client, **{"Host": "rebind.example", "Content-Type": POST_TYPE})
    assert r.status_code == 421


def test_the_server_and_the_health_check_are_answered(client):
    assert client.get("/health", headers={"Host": "127.0.0.1:9200"}).status_code == 200
    assert client.get("/health", headers={"Host": "stt:9200"}).status_code == 200


@pytest.mark.parametrize("sent", ["text/plain", "application/x-www-form-urlencoded", "multipart/form-data; boundary=x", None])
def test_a_body_a_page_of_another_site_could_send_is_refused(client, sent):
    headers = {"Content-Type": sent} if sent else {}
    r = _post(client, **headers)
    assert r.status_code == 415 and r.json() == {"error": {"type": "unsupported_media_type",
                                                          "message": f"the body must be {POST_TYPE}"}}


def test_the_content_type_the_server_sends_is_accepted(client):
    assert POST_TYPE == "application/octet-stream"
    assert _post(client, **{"Content-Type": POST_TYPE}).status_code != 415
    assert _post(client, **{"Content-Type": POST_TYPE.upper() + "; charset=utf-8"}).status_code != 415
