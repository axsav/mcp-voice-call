import os

import pytest
from mcp_voice_call import keyfile
from mcp_voice_call.api import FileKeyClient
from mcp_voice_call.calls import CallDesk
from mcp_voice_call.keyfile import KeyFileError, read_key

from tests.conftest import KEY


def test_reads_and_strips_the_key(key_file):
    assert read_key(key_file) == KEY


def test_key_file_errors_without_content(tmp_path):
    secret = "mvc_SECRETCONTENT-should-never-show"
    cases = {
        "missing": tmp_path / "nope.key",
        "empty": tmp_path / "empty.key",
        "not a key": tmp_path / "other.key",
        "unreadable": tmp_path,  # a folder cannot be read as a file
    }
    cases["empty"].write_text(" \n", encoding="utf-8")
    cases["not a key"].write_text(secret + " trailing words\n", encoding="utf-8")
    for word, path in cases.items():
        with pytest.raises(KeyFileError) as e:
            read_key(str(path))
        assert word in str(e.value) and str(path) in str(e.value)
        assert "SECRETCONTENT" not in str(e.value)


def test_binary_file_is_not_a_key(tmp_path):
    path = tmp_path / "bin.key"
    path.write_bytes(b"\xff\xfe\x00mvc_")
    with pytest.raises(KeyFileError, match="not a key"):
        read_key(str(path))


@pytest.mark.parametrize("path,expected", [
    ("/f/repo/data/client.key", "F:/repo/data/client.key"),
    ("/c/Users/x/k", "C:/Users/x/k"),
    ("/c", "C:/"),
    ("/tmp/x", "/tmp/x"),  # more than one letter: not a drive
    ("C:/already", "C:/already"),
    ("relative/path", "relative/path"),
])
def test_git_bash_path_conversion(path, expected):
    assert keyfile.windows_path(path) == expected


def test_a_git_bash_path_is_converted_only_on_windows_and_only_when_missing(monkeypatch):
    seen = []
    monkeypatch.setattr(keyfile.os, "name", "nt")
    monkeypatch.setattr(keyfile.os.path, "exists", lambda p: False)
    monkeypatch.setattr("builtins.open", lambda p, mode="r", **kw: seen.append(p) or (_ for _ in ()).throw(
        FileNotFoundError()))
    with pytest.raises(KeyFileError, match=r"missing: F:/x/client.key"):
        read_key("/f/x/client.key")
    assert seen == ["F:/x/client.key"]


def test_a_path_that_exists_as_given_is_not_converted(monkeypatch, key_file):
    monkeypatch.setattr(keyfile.os, "name", "nt")
    assert read_key(key_file) == KEY  # exists as given, even on a drive-less test path


@pytest.mark.skipif(os.name != "nt", reason="Git Bash paths exist only on Windows")
def test_git_bash_path_reads_the_real_file(key_file):
    drive, rest = os.path.splitdrive(os.path.abspath(key_file))
    bash = "/" + drive[0].lower() + rest.replace("\\", "/")
    assert read_key(bash) == KEY


@pytest.mark.parametrize("make", ["missing", "empty", "not a key"])
def test_the_client_starts_and_the_first_tool_names_the_file_problem(tmp_path, make):
    path = tmp_path / "client.key"
    if make == "empty":
        path.write_text("", encoding="utf-8")
    if make == "not a key":
        path.write_text("hunter2-private-content", encoding="utf-8")
    desk = CallDesk(FileKeyClient("http://127.0.0.1:9", str(path)))
    result = desk.call_user("cp", "Hello.")
    assert result["call"] == "failed"
    assert make in result["detail"] and str(path) in result["detail"]
    assert "hunter2" not in result["detail"]
