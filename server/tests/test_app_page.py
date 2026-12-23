import base64
import hashlib
import re

import httpx
import pytest
from conftest import build
from mvc_server.config import Settings

HEADERS = {
    "content-security-policy": "default-src 'self'; frame-ancestors 'none'",
    "permissions-policy": "microphone=(self)",
    "referrer-policy": "no-referrer",
    "x-content-type-options": "nosniff",
    "cache-control": "no-store",
}


@pytest.fixture
def page(tmp_path):
    """The app serving a page folder of the test's own: index.html and its assets."""
    folder = tmp_path / "page"
    folder.mkdir()
    (folder / "index.html").write_text('<!doctype html><title>Call</title><script type="module" src="call.js"></script>')
    (folder / "call.js").write_text("export {};")
    (folder / "call.css").write_text("body{}")
    (folder / "voices.js").write_text("export {};")
    (folder / "speech-settings.js").write_text("export {};")
    (folder / "notes.txt").write_text("not an asset type")
    rig = build(tmp_path, page_dir=folder)
    with rig.c:
        yield rig


def test_page_headers(api):
    r = api.c.get("/call/", headers={"Authorization": ""})
    assert r.status_code == 200 and r.headers["content-type"] == "text/html; charset=utf-8"
    assert {k: r.headers.get(k) for k in HEADERS} == HEADERS


def test_the_placeholder_page_has_no_inline_script_or_style_and_no_foreign_origin(api):
    html = api.c.get("/call/").text
    assert not re.search(r"<script(?![^>]*\bsrc=)", html) and "style=" not in html and "<style" not in html
    assert not re.search(r'(src|href)="(https?:)?//', html)


@pytest.mark.parametrize("file, kind", [("call.js", "text/javascript"), ("call.css", "text/css"),
                                       ("voices.js", "text/javascript"), ("speech-settings.js", "text/javascript")])
def test_assets_are_served(page, file, kind):
    r = page.c.get("/call/" + file)
    assert r.status_code == 200 and r.headers["content-type"].split(";")[0] == kind and r.content


@pytest.mark.parametrize("path", ["/call/unknown.js", "/call/..%2Fkeys.json", "/call/index.html", "/call/CALL.JS",
                                  "/call/notes.txt", "/call/sub/call.js", "/call/call.js/"])
def test_anything_else_is_404(page, path):
    assert page.c.get(path).status_code == 404


def test_call_without_the_slash_redirects(page):
    r = page.c.get("/call", follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (308, "/call/")


@pytest.mark.parametrize("path", ["/call", "/call/", "/call/call.js", "/call/unknown.js", "/health", "/nowhere"])
def test_every_response_carries_the_page_headers(page, path):
    r = page.c.get(path, follow_redirects=False)
    assert {k: r.headers.get(k) for k in HEADERS} == HEADERS


# --- the setup page ----------------------------------------------------------------------------------------------

ROOT_DER = b"a test root certificate"
ROOT_PEM = ("-----BEGIN CERTIFICATE-----\n" + base64.b64encode(ROOT_DER).decode() + "\n-----END CERTIFICATE-----\n")
FINGERPRINT = ":".join(f"{b:02X}" for b in hashlib.sha256(ROOT_DER).digest())
NETWORK = Settings(public_url="https://192.168.1.50:8443")


def fake_caddy(fail=False):
    def handle(request: httpx.Request) -> httpx.Response:
        if fail:
            raise httpx.ConnectError("no proxy here")
        assert (request.url.host, request.url.path) == ("caddy", "/root.crt")
        return httpx.Response(200, text=ROOT_PEM)
    return httpx.MockTransport(handle)


def setup_rig(tmp_path, settings=NETWORK, **kw):
    return build(tmp_path, settings, caddy_transport=fake_caddy(**kw))


def test_setup_on_loopback_shows_qr_and_fingerprint(tmp_path):
    with setup_rig(tmp_path).c as c:
        r = c.get("/setup")
    assert r.status_code == 200 and r.headers["content-type"] == "text/html; charset=utf-8"
    assert {k: r.headers.get(k) for k in HEADERS} == HEADERS
    assert "<svg" in r.text and FINGERPRINT in r.text
    assert "http://192.168.1.50:8080/root.crt" in r.text
    assert re.search(r"<strong>[^<]*Certificate Trust Settings[^<]*</strong>", r.text)
    assert "Android" in r.text and "ca_file" in r.text
    assert not re.search(r"<script|style=|<style", r.text)


def test_setup_names_the_cert_port_in_use(tmp_path):
    with setup_rig(tmp_path, Settings(public_url="https://192.168.1.50:8443", cert_port=9090)).c as c:
        assert "http://192.168.1.50:9090/root.crt" in c.get("/setup").text


def test_setup_through_network_is_404(tmp_path):
    with setup_rig(tmp_path).c as c:
        r = c.get("/setup", headers={"Host": "192.168.1.50:8443"})
    assert r.status_code == 404 and FINGERPRINT not in r.text


def test_setup_without_caddy_says_so(tmp_path):
    with setup_rig(tmp_path, fail=True).c as c:
        r = c.get("/setup")
    assert r.status_code == 200 and "could not be read" in r.text
    assert not re.search(r"(?:[0-9A-F]{2}:){31}[0-9A-F]{2}", r.text)


def test_setup_without_public_url_is_404(tmp_path):
    with setup_rig(tmp_path, Settings()).c as c:
        assert c.get("/setup").status_code == 404


def test_setup_stays_404_for_the_bare_host_of_port_443(tmp_path):
    with setup_rig(tmp_path, Settings(public_url="https://192.168.1.50:443", network_port=443)).c as c:
        r = c.get("/setup", headers={"Host": "192.168.1.50"})
    assert r.status_code == 404 and FINGERPRINT not in r.text
