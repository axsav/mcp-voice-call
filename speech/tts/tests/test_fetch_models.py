import pytest
from app import fetch_models


def test_fetch_downloads_the_model_and_every_voice_when_absent(tmp_path):
    calls = []

    def downloader(repo, local_dir, patterns):
        calls.append((repo, tuple(patterns)))
        (local_dir / "config.json").write_bytes(b"{}")

    target = fetch_models.ensure_model(tmp_path, downloader)
    assert target == tmp_path / "kokoro"
    assert calls == [("hexgrad/Kokoro-82M", ("config.json", "kokoro-v1_0.pth", "voices/*"))]
    assert (target / ".complete-v2").exists()


def test_fetch_skips_when_the_marker_exists(tmp_path):
    (tmp_path / "kokoro").mkdir()
    (tmp_path / "kokoro" / ".complete-v2").write_bytes(b"")

    def downloader(repo, local_dir, patterns):
        raise AssertionError("must not download")

    fetch_models.ensure_model(tmp_path, downloader)


def test_a_partial_download_is_not_taken_for_a_complete_one(tmp_path):
    (tmp_path / "kokoro").mkdir()
    (tmp_path / "kokoro" / "kokoro-v1_0.pth").write_bytes(b"half")
    calls = []
    fetch_models.ensure_model(tmp_path, lambda repo, local_dir, patterns: calls.append(repo))
    assert calls == ["hexgrad/Kokoro-82M"]


def test_a_failed_download_leaves_no_marker(tmp_path):
    def downloader(repo, local_dir, patterns):
        raise OSError("network down")

    try:
        fetch_models.ensure_model(tmp_path, downloader)
    except OSError:
        pass
    assert not (tmp_path / "kokoro" / ".complete-v2").exists()


def test_old_marker_alone_triggers_download(tmp_path):
    (tmp_path / "kokoro").mkdir()
    (tmp_path / "kokoro" / ".complete").write_bytes(b"")
    calls = []
    fetch_models.ensure_model(tmp_path, lambda repo, local_dir, patterns: calls.append(patterns))
    assert calls == [("config.json", "kokoro-v1_0.pth", "voices/*")]


def test_the_openvino_model_goes_into_its_own_folder(tmp_path):
    calls = []

    def downloader(repo, local_dir, patterns):
        calls.append((repo, local_dir, tuple(patterns)))

    target = fetch_models.ensure_model(tmp_path, downloader, openvino=True)
    assert target == tmp_path / "kokoro-ov"
    assert calls == [("OpenVINO/Kokoro-82M-fp16-ov", tmp_path / "kokoro-ov",
                      ("config.json", "openvino_model.*", "voices/*"))]
    assert (target / ".complete-v2").exists() and not (tmp_path / "kokoro").exists()


def test_the_openvino_model_is_not_fetched_twice(tmp_path):
    (tmp_path / "kokoro-ov").mkdir()
    (tmp_path / "kokoro-ov" / ".complete-v2").write_bytes(b"")

    def downloader(repo, local_dir, patterns):
        raise AssertionError("must not download")

    assert fetch_models.ensure_model(tmp_path, downloader, openvino=True) == tmp_path / "kokoro-ov"


def test_the_kokoro_marker_does_not_stand_for_the_openvino_model(tmp_path):
    (tmp_path / "kokoro").mkdir()
    (tmp_path / "kokoro" / ".complete-v2").write_bytes(b"")
    calls = []
    fetch_models.ensure_model(tmp_path, lambda repo, local_dir, patterns: calls.append(repo), openvino=True)
    assert calls == ["OpenVINO/Kokoro-82M-fp16-ov"]


@pytest.mark.parametrize("engine, openvino", [(None, False), ("kokoro", False), ("openvino", True)])
def test_main_fetches_the_model_of_the_engine(monkeypatch, engine, openvino):
    asked = []
    monkeypatch.setattr(fetch_models.logs, "install", lambda service: None)
    monkeypatch.setattr(fetch_models.os, "umask", lambda mask: 0)
    monkeypatch.setattr(fetch_models, "ensure_model", lambda **kwargs: asked.append(kwargs))
    if engine is None:
        monkeypatch.delenv("MVC_TTS_ENGINE", raising=False)
    else:
        monkeypatch.setenv("MVC_TTS_ENGINE", engine)
    assert fetch_models.main() == 0
    assert asked == [{"openvino": openvino}]


def test_both_repositories_are_downloaded_at_a_fixed_commit(monkeypatch):
    import sys
    import types

    assert set(fetch_models.REVISIONS) == {fetch_models.REPO, fetch_models.OV_REPO}
    calls = []
    hub = types.ModuleType("huggingface_hub")
    hub.snapshot_download = lambda repo, **kw: calls.append((repo, kw))
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    fetch_models._download(fetch_models.REPO, "x", ("config.json",))
    assert calls == [(fetch_models.REPO, {"revision": fetch_models.REVISIONS[fetch_models.REPO], "local_dir": "x",
                                          "allow_patterns": ["config.json"]})]
