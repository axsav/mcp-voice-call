import json
import os
import re
import subprocess
import sys

import pytest
from mvc_server import hardening
from mvc_server.keys import KeyStore


def test_first_key_written_once(tmp_path):
    store, key_file = tmp_path / "keys.json", tmp_path / "data" / "client.key"
    assert KeyStore(store).ensure_first_key(key_file) is True
    key = key_file.read_text()
    assert re.fullmatch(r"mvc_[A-Za-z0-9_-]{43}\n", key)
    stored = json.loads(store.read_text())
    assert isinstance(stored, list) and len(stored) == 1 and key.strip() not in store.read_text()
    if os.name == "posix":
        assert key_file.stat().st_mode & 0o777 == 0o600
    again = KeyStore(store)                                  # the next start
    assert again.ensure_first_key(key_file) is False
    assert key_file.read_text() == key and json.loads(store.read_text()) == stored
    assert again.check(key.strip())


def test_check(tmp_path):
    store = KeyStore(tmp_path / "keys.json")
    assert not store.check("mvc_anything")                   # no key stored: nothing passes
    store.ensure_first_key(tmp_path / "client.key")
    key = (tmp_path / "client.key").read_text().strip()
    assert store.check(key)
    for wrong in (key + "x", key[:-1], "", key.upper(), None, b"bytes", "\udcff"):
        assert not store.check(wrong)


def test_a_damaged_store_is_refused_without_its_content(tmp_path):
    path = tmp_path / "keys.json"
    for content in ("not json", '{"a": 1}', '[{"sha256": 5}]', '["x"]'):
        path.write_text(content)
        with pytest.raises(ValueError) as e:
            KeyStore(path)
        assert str(path) in str(e.value) and content not in str(e.value)


def test_a_store_written_with_a_key_file_missing_keeps_the_store(tmp_path):
    store = tmp_path / "keys.json"
    KeyStore(store).ensure_first_key(tmp_path / "client.key")
    (tmp_path / "client.key").unlink()
    assert KeyStore(store).ensure_first_key(tmp_path / "client.key") is False   # a lost key is not replaced silently
    assert not (tmp_path / "client.key").exists()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="prctl is Linux only")
def test_no_dump_makes_the_process_not_dumpable():
    code = ("import ctypes; from mvc_server import hardening; assert hardening.no_dump(); "
            "print(ctypes.CDLL(None).prctl(3, 0, 0, 0, 0))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "0"


@pytest.mark.skipif(sys.platform.startswith("linux"), reason="the no-op is for other systems")
def test_no_dump_is_a_no_op_elsewhere():
    assert hardening.no_dump() is True


# --- start-up -------------------------------------------------------------------------

def test_start_up_writes_the_key_and_logs_only_its_place(tmp_path, caplog):
    from mvc_server.__main__ import prepare_keys
    caplog.set_level("INFO")
    store = prepare_keys(tmp_path)
    key = (tmp_path / "client.key").read_text().strip()
    assert store.check(key) and key not in caplog.text
    assert [r.getMessage() for r in caplog.records] == [f"API key written to {tmp_path / 'client.key'}"]
    caplog.clear()
    prepare_keys(tmp_path)                                   # the second start writes nothing and says nothing
    assert caplog.records == [] and (tmp_path / "client.key").read_text().strip() == key


def test_uvicorn_runs_with_the_frame_cap_and_no_access_log():
    from mvc_server.__main__ import uvicorn_config
    config = uvicorn_config(object(), "[::1]", 8765)
    assert (config.host, config.port, config.ws_max_size, config.access_log, config.log_config) == (
        "::1", 8765, 65536, False, None)


def test_a_bad_setting_stops_the_start_with_one_line(monkeypatch, tmp_path, caplog):
    from mvc_server.__main__ import main
    monkeypatch.setenv("MVC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MVC_BIND", "nonsense")
    monkeypatch.setattr("mvc_server.logs.install", lambda service: None)
    caplog.set_level("INFO")
    assert main([]) == 2
    assert [r.getMessage() for r in caplog.records if r.levelname == "ERROR"] == [
        "cannot start: MVC_BIND must be host:port, such as 127.0.0.1:8765"]
    assert not (tmp_path / "client.key").exists()


def test_a_file_system_that_refuses_chmod_still_gets_its_key(tmp_path, monkeypatch):
    def refuse(path, mode):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(os, "chmod", refuse)
    store, key_file = tmp_path / "keys.json", tmp_path / "client.key"
    assert KeyStore(store).ensure_first_key(key_file) is True
    assert KeyStore(store).check(key_file.read_text().strip())
    assert KeyStore(store).ensure_first_key(key_file) is False   # the next start keeps the key, no restart loop


def test_a_store_that_cannot_be_written_fails_the_start_and_the_next_start_is_consistent(tmp_path, monkeypatch):
    store, key_file = tmp_path / "keys.json", tmp_path / "client.key"
    real_replace = os.replace
    def broken(src, dst):
        raise OSError("disk full")
    monkeypatch.setattr(os, "replace", broken)
    with pytest.raises(OSError):
        KeyStore(store).ensure_first_key(key_file)
    orphan = key_file.read_text().strip()
    assert not KeyStore(store).check(orphan)                      # nothing accepts the orphan key
    monkeypatch.setattr(os, "replace", real_replace)
    assert KeyStore(store).ensure_first_key(key_file) is True     # the next start makes a key and the file follows
    fresh = key_file.read_text().strip()
    assert fresh != orphan and KeyStore(store).check(fresh) and not KeyStore(store).check(orphan)


# --- named keys -----------------------------------------------------------------------

def test_unnamed_entry_loads_as_local(tmp_path):
    path = tmp_path / "keys.json"
    path.write_text(json.dumps([{"sha256": "ab" * 32, "created_at": "2026-01-01T00:00:00Z"}]))
    assert KeyStore(path).names() == [("local", "2026-01-01T00:00:00Z")]
    assert json.loads(path.read_text())[0]["name"] == "local"


def test_add_identify_revoke(tmp_path):
    store = KeyStore(tmp_path / "keys.json")
    store.ensure_first_key(tmp_path / "client.key")
    key = store.add("laptop")
    assert re.fullmatch(r"mvc_[A-Za-z0-9_-]{43}", key) and key not in (tmp_path / "keys.json").read_text()
    assert store.identify(key) == "laptop" and store.check(key)
    assert [n for n, _ in store.names()] == ["local", "laptop"]
    assert store.revoke("laptop") is True and store.identify(key) is None
    assert store.revoke("laptop") is False


@pytest.mark.parametrize("name", ["", "a" * 33, "lap top", "local", "../x", None])
def test_add_refuses_bad_or_taken_names(tmp_path, name):
    store = KeyStore(tmp_path / "keys.json")
    store.ensure_first_key(tmp_path / "client.key")
    with pytest.raises(ValueError, match="name"):
        store.add(name)
    assert len(store.names()) == 1


def test_reload_reports_removed_names(tmp_path):
    first = KeyStore(tmp_path / "keys.json")
    first.ensure_first_key(tmp_path / "client.key")
    key = first.add("laptop")
    assert first.reload_if_changed() == set()                # its own write is not a change
    second = KeyStore(tmp_path / "keys.json")
    assert second.revoke("laptop")
    assert first.reload_if_changed() == {"laptop"} and first.identify(key) is None
    assert first.reload_if_changed() == set()


def test_reload_keeps_keys_on_broken_file(tmp_path, caplog):
    store = KeyStore(tmp_path / "keys.json")
    store.ensure_first_key(tmp_path / "client.key")
    key = (tmp_path / "client.key").read_text().strip()
    (tmp_path / "keys.json").write_text("{")
    assert store.reload_if_changed() == set()
    assert store.identify(key) == "local" and "could not be read" in caplog.text
    (tmp_path / "keys.json").unlink()
    assert store.reload_if_changed() == set() and store.identify(key) == "local"


def test_writes_are_atomic(tmp_path, monkeypatch):
    store = KeyStore(tmp_path / "keys.json")
    store.ensure_first_key(tmp_path / "client.key")
    replaced = []
    real = os.replace
    monkeypatch.setattr(os, "replace", lambda a, b: (replaced.append((os.fspath(a), os.fspath(b))), real(a, b))[1])
    store.add("laptop")
    assert replaced == [(str(tmp_path / "keys.json.tmp"), str(tmp_path / "keys.json"))]
    assert not (tmp_path / "keys.json.tmp").exists()


def test_reload_reports_a_key_revoked_and_re_added_under_the_same_name(tmp_path):
    first = KeyStore(tmp_path / "keys.json")
    first.ensure_first_key(tmp_path / "client.key")
    old = first.add("laptop")
    first.reload_if_changed()
    second = KeyStore(tmp_path / "keys.json")
    assert second.revoke("laptop")
    new = second.add("laptop")
    assert first.reload_if_changed() == {"laptop"}
    assert first.identify(old) is None and first.identify(new) == "laptop"
