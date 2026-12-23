import re

from mvc_server.keys import KeyStore
from mvc_server.keys_cli import main


def test_cli_add_prints_key_once(tmp_path, capsys):
    assert main(["add", "laptop"], data_dir=tmp_path) == 0
    out = capsys.readouterr()
    assert re.fullmatch(r"mvc_[A-Za-z0-9_-]{43}\n", out.out) and "not shown again" in out.err
    assert out.out.strip() not in out.err
    assert main(["list"], data_dir=tmp_path) == 0
    assert capsys.readouterr().out.startswith("laptop\t")
    assert KeyStore(tmp_path / "keys.json").identify(out.out.strip()) == "laptop"


def test_cli_list_never_prints_keys(tmp_path, capsys):
    store = KeyStore(tmp_path / "keys.json")
    store.ensure_first_key(tmp_path / "client.key")
    key = store.add("laptop")
    capsys.readouterr()
    assert main(["list"], data_dir=tmp_path) == 0
    out = capsys.readouterr()
    assert key not in out.out + out.err and (tmp_path / "client.key").read_text().strip() not in out.out
    assert [line.split("\t")[0] for line in out.out.splitlines()] == ["local", "laptop"]


def test_cli_revoke(tmp_path, capsys):
    main(["add", "laptop"], data_dir=tmp_path)
    assert main(["revoke", "laptop"], data_dir=tmp_path) == 0
    assert KeyStore(tmp_path / "keys.json").names() == []


def test_cli_revoke_unknown_name_exits_1(tmp_path, capsys):
    assert main(["revoke", "nobody"], data_dir=tmp_path) == 1
    assert "nobody" in capsys.readouterr().err


def test_cli_add_taken_name_exits_1(tmp_path, capsys):
    main(["add", "laptop"], data_dir=tmp_path)
    assert main(["add", "laptop"], data_dir=tmp_path) == 1
