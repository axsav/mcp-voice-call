import pytest
from app import fetch_models


def test_fetch_downloads_when_absent(tmp_path):
    calls = []

    def downloader(repo, local_dir):
        calls.append(repo)
        (local_dir / "model.bin").write_bytes(b"x")

    fetch_models.ensure_model("large-v3", tmp_path, downloader)
    assert calls == ["Systran/faster-whisper-large-v3"]
    assert (tmp_path / "large-v3" / "model.bin").exists()
    assert (tmp_path / "large-v3" / ".complete").exists()


def test_fetch_uses_the_turbo_repo(tmp_path):
    calls = []
    fetch_models.ensure_model("large-v3-turbo", tmp_path, lambda repo, local_dir: calls.append(repo))
    assert calls == ["dropbox-dash/faster-whisper-large-v3-turbo"]


def test_fetch_skips_when_present(tmp_path):
    (tmp_path / "large-v3").mkdir()
    (tmp_path / "large-v3" / ".complete").write_bytes(b"")

    def downloader(repo, local_dir):
        raise AssertionError("must not download")

    fetch_models.ensure_model("large-v3", tmp_path, downloader)


def test_weights_without_the_marker_are_not_taken_for_a_complete_download(tmp_path):
    (tmp_path / "large-v3").mkdir()
    (tmp_path / "large-v3" / "model.bin").write_bytes(b"half")  # the config and tokenizer files may be missing
    calls = []
    fetch_models.ensure_model("large-v3", tmp_path, lambda repo, local_dir: calls.append(repo))
    assert calls == ["Systran/faster-whisper-large-v3"]
    assert (tmp_path / "large-v3" / ".complete").exists()


def test_a_failed_download_leaves_no_marker(tmp_path):
    def downloader(repo, local_dir):
        (local_dir / "model.bin").write_bytes(b"half")
        raise OSError("network down")

    with pytest.raises(OSError):
        fetch_models.ensure_model("large-v3", tmp_path, downloader)
    assert not (tmp_path / "large-v3" / ".complete").exists()


def test_every_accepted_model_can_be_downloaded():
    from app.fetch_models import REPOS
    from app.server import MODELS
    assert set(REPOS) == set(MODELS)
    assert REPOS["small"] == "Systran/faster-whisper-small"


def test_openvino_downloads_the_int8_conversion_beside_the_others(tmp_path):
    calls = []
    fetch_models.ensure_model("small", tmp_path, lambda repo, local_dir: calls.append((repo, local_dir)), openvino=True)
    assert calls == [("OpenVINO/whisper-small-int8-ov", tmp_path / "small-ov")]
    assert (tmp_path / "small-ov" / ".complete").exists() and not (tmp_path / "small").exists()

    def downloader(repo, local_dir):
        raise AssertionError("must not download")

    fetch_models.ensure_model("small", tmp_path, downloader, openvino=True)


def test_openvino_false_is_the_faster_whisper_model(tmp_path):
    calls = []
    fetch_models.ensure_model("small", tmp_path, lambda repo, local_dir: calls.append((repo, local_dir)),
                              openvino=False)
    assert calls == [("Systran/faster-whisper-small", tmp_path / "small")]


def test_every_model_has_an_openvino_conversion():
    assert set(fetch_models.OV_REPOS) == set(fetch_models.REPOS)
    assert fetch_models.OV_REPOS["large-v3-turbo"] == "OpenVINO/whisper-large-v3-turbo-int8-ov"


@pytest.mark.parametrize("env, openvino", [({}, False), ({"MVC_STT_ENGINE": "openvino"}, True)])
def test_main_fetches_for_the_image_engine(monkeypatch, env, openvino):
    seen = []
    for name in ("MVC_STT_ENGINE", "MVC_STT_MODEL", "MVC_STT_COMPUTE", "MVC_DEVICE", "MVC_STT_DEVICE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(fetch_models.logs, "install", lambda service: None)
    monkeypatch.setattr(fetch_models.os, "umask", lambda mask: 0)
    monkeypatch.setattr(fetch_models, "ensure_model", lambda model, **kw: seen.append((model, kw)))
    assert fetch_models.main() == 0
    assert seen == [("large-v3-turbo" if openvino else "large-v3", {"openvino": openvino})]


def test_every_repository_is_downloaded_at_a_fixed_commit(monkeypatch):
    import sys
    import types

    assert set(fetch_models.REVISIONS) == set(fetch_models.REPOS.values()) | set(fetch_models.OV_REPOS.values())
    assert all(len(sha) == 40 and set(sha) <= set("0123456789abcdef") for sha in fetch_models.REVISIONS.values())
    calls = []
    hub = types.ModuleType("huggingface_hub")
    hub.snapshot_download = lambda repo, **kw: calls.append((repo, kw))
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    fetch_models._download("Systran/faster-whisper-small", "x")
    assert calls == [("Systran/faster-whisper-small",
                      {"revision": "536b0662742c02347bc0e980a01041f333bce120", "local_dir": "x"})]
