import os
import threading
from typing import ClassVar

import numpy as np
import pytest
from app.server import (
    OV_LETTERS,
    SynthesisFailed,
    available_letters,
    create_app,
    default_voice_from_env,
    describe_voices,
    device_from_env,
    engine_from_env,
    require_device,
    threads_from_env,
    voice_defaults,
    voice_files,
)
from fastapi.testclient import TestClient


class FakeSynth:
    def __init__(self):
        self.calls, self.speeds, self.gate = [], [], None

    def stream(self, text, voice, speed=1.0):
        self.calls.append((text, voice))
        self.speeds.append(speed)
        if self.gate:
            self.gate.wait(10)
        yield np.zeros(2400, dtype=np.float32)
        yield np.array([0.5, 1.5, -1.5] * 800, dtype=np.float32)


class BrokenSynth:
    def stream(self, text, voice, speed=1.0):
        yield np.zeros(10, dtype=np.float32)
        raise RuntimeError("boom " + text)


def client(s=None):
    return TestClient(create_app(s or FakeSynth()))


REQ = {"model": "kokoro", "input": "Hi.", "voice": "af_heart", "response_format": "pcm"}


def test_pcm_is_16_bit_at_24_khz_and_clipped():
    r = client().post("/v1/audio/speech", json=REQ)
    pcm = np.frombuffer(r.content, dtype="<i2")
    assert r.headers["content-type"] == "audio/pcm;rate=24000" and len(pcm) == 4800
    assert list(pcm[:2]) == [0, 0] and list(pcm[2400:2403]) == [16383, 32767, -32767]


def test_wav_is_the_default_and_has_a_header():
    s = FakeSynth()
    r = client(s).post("/v1/audio/speech", json={"model": "kokoro", "input": "Hi."})
    assert r.headers["content-type"] == "audio/wav" and r.content[:4] == b"RIFF" and r.content[8:12] == b"WAVE"
    assert len(r.content) == 44 + 9600 and s.calls == [("Hi.", "af_heart")]


def test_wav_header_declares_pcm16_mono_24k_with_unknown_length():
    r = client().post("/v1/audio/speech", json={**REQ, "response_format": "wav"})
    h = r.content[:44]
    assert h[4:8] == b"\xff\xff\xff\xff" and h[36:40] == b"data" and h[40:44] == b"\xff\xff\xff\xff"
    assert int.from_bytes(h[20:22], "little") == 1 and int.from_bytes(h[22:24], "little") == 1
    assert int.from_bytes(h[24:28], "little") == 24000 and int.from_bytes(h[34:36], "little") == 16


@pytest.mark.parametrize("patch", [{"input": "  "}, {"input": "x" * 4097}, {"voice": "nobody"}, {"response_format": "mp3"}])
def test_bad_requests_are_400(patch):
    r = client().post("/v1/audio/speech", json={**REQ, **patch})
    assert (r.status_code, r.json()["error"]["type"]) == (400, "invalid_request")


def test_speed_defaults_to_1():
    s = FakeSynth()
    client(s).post("/v1/audio/speech", json=REQ)
    assert s.speeds == [1.0]


@pytest.mark.parametrize("speed", [0.85, 1.2])
def test_speed_reaches_the_synth(speed):
    s = FakeSynth()
    assert client(s).post("/v1/audio/speech", json={**REQ, "speed": speed}).status_code == 200
    assert s.speeds == [speed]


@pytest.mark.parametrize("speed", [0.49, 2.01, "fast", True, None])
def test_a_bad_speed_is_refused(speed):
    s = FakeSynth()
    r = client(s).post("/v1/audio/speech", json={**REQ, "speed": speed})
    assert (r.status_code, r.json()["error"]) == (400, {"type": "invalid_request",
                                                        "message": "speed must be a number within 0.5..2.0"})
    assert s.calls == []


def test_a_body_that_is_not_a_json_object_is_400():
    r = client().post("/v1/audio/speech", content=b"[1]", headers={"content-type": "application/json"})
    assert (r.status_code, r.json()["error"]["type"]) == (400, "invalid_request")


def test_an_oversized_chunked_body_is_413():
    def chunks():
        for _ in range(40):
            yield b" " * 1024

    r = client().post("/v1/audio/speech", content=chunks())
    assert (r.status_code, r.json()["error"]["type"]) == (413, "request_too_large")


def test_the_third_concurrent_request_is_503():
    import time

    s = FakeSynth()
    s.gate = threading.Event()
    c = client(s)
    held = []
    threads = [threading.Thread(target=lambda: held.append(c.post("/v1/audio/speech", json=REQ))) for _ in range(2)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + 5
    while len(s.calls) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(s.calls) == 2, "the two held requests never reached the synthesiser"
    r = c.post("/v1/audio/speech", json=REQ)
    s.gate.set()
    [t.join() for t in threads]
    assert (r.status_code, r.json()["error"]["type"]) == (503, "server_busy")
    assert [h.status_code for h in held] == [200, 200]


def test_a_failure_after_the_first_chunk_breaks_the_stream_and_frees_the_slot(caplog):
    c = client(BrokenSynth())
    for _ in range(4):  # a leaked slot would make the third request a 503, not a broken stream
        with pytest.raises(SynthesisFailed) as e:
            c.post("/v1/audio/speech", json={**REQ, "input": "secret words"})
        assert str(e.value) == "speech synthesis failed after the first chunk" and e.value.__suppress_context__
    assert "secret words" not in caplog.text


def test_health():
    assert client().get("/health").json() == {"status": "healthy", "deps": {}, "version": "dev", "voices": ["af_heart"],
                                              "device": "cuda"}


def test_cuda_without_a_gpu_refuses_to_start():
    with pytest.raises(RuntimeError, match="^no CUDA device is available$"):
        require_device("cuda", lambda: False)


def test_cuda_with_a_gpu_is_accepted():
    require_device("cuda", lambda: True)


def test_device_from_env():
    assert device_from_env({}) == "cuda"
    assert device_from_env({"MVC_DEVICE": "cpu"}) == "cpu"
    with pytest.raises(ValueError, match="^MVC_DEVICE must be cuda or cpu$"):
        device_from_env({"MVC_DEVICE": "gpu"})


def test_the_cpu_needs_no_cuda_check():
    require_device("cpu", lambda: False)  # no raise


class FirstChunkBroken:
    def stream(self, text, voice, speed=1.0):
        raise RuntimeError("boom " + text)
        yield  # pragma: no cover


def _three_ok(c):
    # Two accepted would already prove a slot is free; three proves none leaked.
    return [c.post("/v1/audio/speech", json=REQ).status_code for _ in range(3)]


def test_a_failure_before_the_first_chunk_is_500_and_frees_the_slot(caplog):
    c = client(FirstChunkBroken())
    rs = [c.post("/v1/audio/speech", json={**REQ, "input": "secret words"}) for _ in range(3)]
    assert [r.status_code for r in rs] == [500, 500, 500]  # a leaked slot would make the third a 503
    assert all(r.json() == {"error": {"type": "tts_failed", "message": "speech synthesis failed"}} for r in rs)
    assert "secret words" not in caplog.text


def _raw_post(asgi_app, version, fail_send_at=None):
    """One POST driven straight through the ASGI interface, the way a real server would."""
    import asyncio
    import json

    body = json.dumps(REQ).encode()
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": version}, "method": "POST", "path": "/v1/audio/speech",
             "raw_path": b"/v1/audio/speech", "query_string": b"", "root_path": "", "scheme": "http",
             "http_version": "1.1", "headers": [(b"content-type", b"application/json")],
             "server": ("test", 80), "client": ("peer", 1)}
    sent = []

    async def receive():
        if not sent_body:
            sent_body.append(True)
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.sleep(0.05)  # the peer hangs up once the body has been read
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message["type"])
        if fail_send_at == message["type"] and (fail_send_at == "http.response.start" or sent.count(fail_send_at) == 1):
            raise OSError("peer is gone")

    sent_body = []
    try:
        asyncio.run(asgi_app(scope, receive, send))
    except Exception:  # noqa: BLE001, S110 - whatever the server stack raises, the slot must still be freed
        pass


@pytest.mark.parametrize("version, fail_send_at", [
    ("2.3", None),
    ("2.4", "http.response.start"),
    ("2.4", "http.response.body"),
])
def test_slot_is_freed_on_every_asgi_branch(version, fail_send_at):
    a = create_app(FakeSynth())
    for _ in range(4):
        _raw_post(a, version, fail_send_at)
    assert _three_ok(TestClient(a)) == [200, 200, 200]


class FailsFirst(FakeSynth):
    """Raises on its first `n` streams, before or after its first chunk; streams like FakeSynth after that."""

    def __init__(self, n, after_first_chunk):
        super().__init__()
        self.n, self.after_first_chunk = n, after_first_chunk

    def stream(self, text, voice, speed=1.0):
        if self.n == 0:
            yield from super().stream(text, voice, speed)
            return
        self.n -= 1
        if self.after_first_chunk:
            yield np.zeros(10, dtype=np.float32)
        raise RuntimeError("boom " + text)


@pytest.mark.parametrize("after_first_chunk", [False, True])
@pytest.mark.parametrize("version", ["2.3", "2.4"])
def test_slot_is_freed_when_synthesis_fails_on_either_asgi_branch(version, after_first_chunk):
    a = create_app(FailsFirst(4, after_first_chunk))
    for _ in range(4):
        _raw_post(a, version)
    assert _three_ok(TestClient(a)) == [200, 200, 200]


def test_deeply_nested_json_is_400():
    deep = b"[" * 5000 + b"]" * 5000
    r = client().post("/v1/audio/speech", content=deep, headers={"content-type": "application/json"})
    assert (r.status_code, r.json()["error"]["type"]) == (400, "invalid_request")


class _StubKokoro:
    made: ClassVar[list] = []

    def __init__(self, model_dir, voices, device):
        _StubKokoro.made.append((tuple(voices), device))
        self.voices = tuple(voices)

    def stream(self, text, voice, speed=1.0):
        yield np.zeros(10, dtype=np.float32)


def _start(monkeypatch, tmp_path, *, gpu=True, voice=None, device=None,
           files=("af_heart", "af_bella", "bm_george", "jf_alpha", "if_sara")):
    from app import server as tts_server

    _StubKokoro.made = []
    voices_dir = tmp_path / "kokoro" / "voices"
    voices_dir.mkdir(parents=True)
    for name in files:
        (voices_dir / f"{name}.pt").write_bytes(b"x")
    monkeypatch.delenv("MVC_SKIP_LOAD", raising=False)
    monkeypatch.setenv("MVC_MODELS_DIR", str(tmp_path))
    if voice is None:
        monkeypatch.delenv("MVC_VOICE", raising=False)
    else:
        monkeypatch.setenv("MVC_VOICE", voice)
    if device is None:
        monkeypatch.delenv("MVC_DEVICE", raising=False)
    else:
        monkeypatch.setenv("MVC_DEVICE", device)
    monkeypatch.setattr(tts_server.logs, "install", lambda service: None)
    monkeypatch.setattr(tts_server, "_cuda_available", lambda: gpu)
    monkeypatch.setattr(tts_server, "KokoroSynth", _StubKokoro)
    monkeypatch.setattr(tts_server, "_importable", lambda module: False)  # no Japanese or Mandarin package
    return TestClient(tts_server._module_app())


def test_start_up_logs_the_device_and_loads_every_english_voice_present(monkeypatch, tmp_path, caplog):
    caplog.set_level("INFO")
    with _start(monkeypatch, tmp_path) as c:
        health = c.get("/health").json()
    assert health["device"] == "cuda" and health["voices"] == ["af_heart", "af_bella", "bm_george", "if_sara"]
    assert _StubKokoro.made == [(("af_heart", "af_bella", "bm_george", "if_sara"), "cuda")]
    assert "speech device: cuda" in caplog.messages


def test_start_up_on_the_cpu_names_it_and_loads_the_model_there(monkeypatch, tmp_path, caplog):
    caplog.set_level("INFO")
    with _start(monkeypatch, tmp_path, gpu=False, device="cpu") as c:
        health = c.get("/health").json()
    assert health["device"] == "cpu"
    assert _StubKokoro.made == [(("af_heart", "af_bella", "bm_george", "if_sara"), "cpu")]
    assert "speech device: cpu" in caplog.messages


def test_voices_endpoint_lists_exactly_the_loaded_voices(monkeypatch, tmp_path):
    with _start(monkeypatch, tmp_path) as c:
        body = c.get("/voices").json()
    assert body["default"] == "af_heart"
    assert [v["id"] for v in body["voices"]] == ["af_heart", "af_bella", "bm_george", "if_sara"]
    assert body["voices"][0] == {"id": "af_heart", "name": "Heart", "language": "en", "accent": "American",
                                "gender": "female"}
    assert body["voices"][2] == {"id": "bm_george", "name": "George", "language": "en", "accent": "British",
                                "gender": "male"}


def test_a_configured_default_goes_first(monkeypatch, tmp_path):
    with _start(monkeypatch, tmp_path, voice="bm_george") as c:
        body = c.get("/voices").json()
        assert c.post("/v1/audio/speech", json={"input": "Hi.", "response_format": "pcm"}).status_code == 200
    assert body["default"] == "bm_george" and body["voices"][0]["id"] == "bm_george"


def test_unknown_voice(monkeypatch, tmp_path):
    with _start(monkeypatch, tmp_path) as c:
        r = c.post("/v1/audio/speech", json={**REQ, "voice": "jf_alpha"})
    assert (r.status_code, r.json()["error"]["type"]) == (400, "invalid_request")


def test_default_voice_from_env_accepts_any_language():
    assert default_voice_from_env({"MVC_VOICE": "if_sara"}) == "if_sara"
    with pytest.raises(ValueError, match="MVC_VOICE"):
        default_voice_from_env({"MVC_VOICE": "xf_nope"})


def test_a_voice_of_a_language_without_its_package_is_not_offered(monkeypatch, tmp_path):
    with pytest.raises(RuntimeError, match="MVC_VOICE"), _start(monkeypatch, tmp_path, voice="jf_alpha"):
        pass


def test_start_up_logs_voices_per_language(monkeypatch, tmp_path, caplog):
    caplog.set_level("INFO")
    with _start(monkeypatch, tmp_path):
        pass
    assert "voices loaded: 4 (en 3, it 1)" in caplog.messages


def test_voices_endpoint_defaults_and_speech_in_italian(monkeypatch, tmp_path):
    with _start(monkeypatch, tmp_path, voice="im_nicola", files=("af_heart", "if_sara", "im_nicola")) as c:
        body = c.get("/voices").json()
        r = c.post("/v1/audio/speech", json={**REQ, "voice": "if_sara"})
    assert body["defaults"] == {"en": "af_heart", "it": "im_nicola"}
    assert {v["language"] for v in body["voices"]} == {"en", "it"}
    assert r.status_code == 200


def test_a_default_voice_without_a_file_refuses_to_start(monkeypatch, tmp_path):
    with pytest.raises(RuntimeError, match="MVC_VOICE"), _start(monkeypatch, tmp_path, voice="af_nova"):
        pass
    assert _StubKokoro.made == []


def test_start_up_without_a_gpu_fails_before_the_model_loads(monkeypatch, tmp_path, caplog):
    with pytest.raises(RuntimeError, match="no CUDA device"), _start(monkeypatch, tmp_path, gpu=False):
        pass
    assert _StubKokoro.made == []
    assert "no CUDA device is available" in caplog.messages


def test_available_letters_without_japanese_and_mandarin_packages():
    assert available_letters(lambda mod: False) == frozenset("abefhip")


def test_available_letters_with_them():
    probed = []
    assert available_letters(lambda mod: probed.append(mod) or True) == frozenset("abefhipjz")
    assert sorted(probed) == ["misaki.ja", "misaki.zh"]


def test_describe_voices_groups_by_language_default_first():
    out = describe_voices(["if_sara", "im_nicola", "af_heart", "bf_emma", "ef_dora"],
                          {"en": "af_heart", "it": "im_nicola", "es": "ef_dora"})
    assert [v["id"] for v in out] == ["af_heart", "bf_emma", "ef_dora", "im_nicola", "if_sara"]
    assert out[0] == {"id": "af_heart", "name": "Heart", "language": "en", "gender": "female", "accent": "American"}
    assert "accent" not in out[3] and out[3]["language"] == "it"


def test_describe_voices_ignores_ids_that_are_not_voices():
    assert [v["id"] for v in describe_voices(["af_heart", "xf_nope"], {})] == ["af_heart"]


def test_voice_defaults_builtin_and_configured_replaces_its_language_only():
    ids = ["af_heart", "am_adam", "if_sara", "im_nicola"]
    assert voice_defaults(ids, "af_heart") == {"en": "af_heart", "it": "if_sara"}
    assert voice_defaults(ids, "im_nicola") == {"en": "af_heart", "it": "im_nicola"}


def test_voice_defaults_builtin_missing_on_disk_takes_first_of_language():
    assert voice_defaults(["if_y", "if_x"], "af_heart") == {"it": "if_x"}


def test_voices_endpoint_shape():
    c = TestClient(create_app(FakeSynth(), voices=["af_heart", "if_sara"]))
    body = c.get("/voices").json()
    assert body["defaults"] == {"en": "af_heart", "it": "if_sara"}
    assert {v["language"] for v in body["voices"]} == {"en", "it"}
    assert c.post("/v1/audio/speech", json={**REQ, "voice": "if_sara"}).status_code == 200


def test_a_bad_tts_setting_stops_the_start_with_one_json_line_and_exit_2():
    import json
    import subprocess
    import sys
    from pathlib import Path

    env = dict(os.environ, MVC_VOICE="Bad Voice 123", MVC_SKIP_LOAD="1")
    done = subprocess.run([sys.executable, "-c", "import app.server"], cwd=Path(__file__).resolve().parents[1], env=env,
                          capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 2
    lines = done.stderr.strip().splitlines()
    assert len(lines) == 1 and "Traceback" not in done.stderr
    line = json.loads(lines[0])
    assert line["service"] == "tts" and line["level"] == "error" and "MVC_VOICE" in line["msg"]
    assert "Bad Voice 123" not in done.stderr  # the value may be text the user wrote


def test_importable_survives_a_module_that_fails_to_import(monkeypatch):
    from app import server as tts_server

    def broken(name):
        raise RuntimeError("dictionary missing")
    monkeypatch.setattr(tts_server.importlib, "import_module", broken)
    assert tts_server._importable("pyopenjtalk") is False


def test_engine_from_env():
    assert engine_from_env({}) == "kokoro"
    assert engine_from_env({"MVC_TTS_ENGINE": "openvino"}) == "openvino"
    with pytest.raises(ValueError, match="^MVC_TTS_ENGINE must be one of kokoro, openvino$"):
        engine_from_env({"MVC_TTS_ENGINE": "onnx"})


def test_threads_from_env():
    assert threads_from_env({}) == 4
    assert threads_from_env({"MVC_TTS_THREADS": "8"}) == 8
    assert threads_from_env({"MVC_TTS_THREADS": "1"}) == 1 and threads_from_env({"MVC_TTS_THREADS": "64"}) == 64


@pytest.mark.parametrize("raw", ["0", "65", "x", "\u0663", "-1", "4.5"])
def test_a_bad_thread_count_is_refused_naming_the_variable(raw):
    with pytest.raises(ValueError, match="^MVC_TTS_THREADS must be an integer within 1..64$"):
        threads_from_env({"MVC_TTS_THREADS": raw})


def test_voice_files_finds_only_the_suffix_asked_for(tmp_path):
    (tmp_path / "voices").mkdir()
    for name in ("af_heart.bin", "bm_george.bin", "if_sara.pt", "readme.bin"):
        (tmp_path / "voices" / name).write_bytes(b"x")
    assert sorted(voice_files(tmp_path, frozenset("abi"), ".bin")) == ["af_heart", "bm_george"]
    assert sorted(voice_files(tmp_path, frozenset("abi"))) == ["if_sara"]


class _StubOpenVino:
    made: ClassVar[list] = []

    def __init__(self, model_dir, voices, threads, cache_dir):
        _StubOpenVino.made.append((model_dir.name, tuple(voices), threads, cache_dir))

    def stream(self, text, voice, speed=1.0):
        yield np.zeros(10, dtype=np.float32)


def _start_ov(monkeypatch, tmp_path, *, threads=None, voice=None,
              files=("af_heart", "bm_george", "ef_dora", "jf_alpha", "zf_xiaobei")):
    from app import engine_ov
    from app import server as tts_server

    _StubOpenVino.made, _StubKokoro.made = [], []
    voices_dir = tmp_path / "kokoro-ov" / "voices"
    voices_dir.mkdir(parents=True)
    for name in files:
        (voices_dir / f"{name}.bin").write_bytes(b"x")
    monkeypatch.delenv("MVC_SKIP_LOAD", raising=False)
    monkeypatch.delenv("MVC_DEVICE", raising=False)
    monkeypatch.setenv("MVC_TTS_ENGINE", "openvino")
    monkeypatch.setenv("MVC_CACHE_DIR", "/cache/tts")
    monkeypatch.setenv("MVC_MODELS_DIR", str(tmp_path))
    for name, value in (("MVC_TTS_THREADS", threads), ("MVC_VOICE", voice)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    monkeypatch.setattr(tts_server.logs, "install", lambda service: None)

    def no_cuda_check():
        raise AssertionError("the openvino engine must not look for CUDA")
    monkeypatch.setattr(tts_server, "_cuda_available", no_cuda_check)
    monkeypatch.setattr(tts_server, "KokoroSynth", _StubKokoro)
    monkeypatch.setattr(tts_server, "_importable", lambda module: True)  # even with the packages, ja and zh stay out
    monkeypatch.setattr(engine_ov, "OpenVinoSynth", _StubOpenVino)
    return TestClient(tts_server._module_app())


def test_the_openvino_engine_loads_its_own_folder_and_voices_on_the_cpu(monkeypatch, tmp_path, caplog):
    caplog.set_level("INFO")
    with _start_ov(monkeypatch, tmp_path, threads="6") as c:
        health = c.get("/health").json()
        assert c.post("/v1/audio/speech", json={**REQ, "voice": "ef_dora"}).status_code == 200
    assert health["device"] == "cpu" and health["voices"] == ["af_heart", "bm_george", "ef_dora"]
    assert _StubOpenVino.made == [("kokoro-ov", ("af_heart", "bm_george", "ef_dora"), 6, "/cache/tts")]
    assert _StubKokoro.made == []
    assert "speech device: cpu" in caplog.messages


def test_the_openvino_engine_offers_no_japanese_or_mandarin_voice(monkeypatch, tmp_path):
    with pytest.raises(RuntimeError, match="MVC_VOICE"), _start_ov(monkeypatch, tmp_path, voice="jf_alpha"):
        pass
    assert _StubOpenVino.made == []


def test_the_openvino_engine_uses_4_threads_by_default(monkeypatch, tmp_path):
    with _start_ov(monkeypatch, tmp_path):
        pass
    assert _StubOpenVino.made[0][2] == 4


def test_ov_letters_are_the_languages_that_need_only_espeak():
    assert frozenset("abefhip") == OV_LETTERS


def test_a_bad_thread_count_stops_the_openvino_start(monkeypatch, tmp_path):
    from app import server as tts_server

    monkeypatch.setenv("MVC_TTS_ENGINE", "openvino")
    monkeypatch.setenv("MVC_TTS_THREADS", "0")
    with pytest.raises(ValueError, match="MVC_TTS_THREADS"):
        tts_server._module_app()


def test_the_kokoro_engine_ignores_the_thread_setting(monkeypatch):
    from app import server as tts_server

    monkeypatch.delenv("MVC_TTS_ENGINE", raising=False)
    monkeypatch.setenv("MVC_TTS_THREADS", "0")
    tts_server._module_app()  # no raise: the setting belongs to the Intel image


def test_a_bad_engine_stops_the_start(monkeypatch):
    from app import server as tts_server

    monkeypatch.setenv("MVC_TTS_ENGINE", "onnx")
    with pytest.raises(ValueError, match="MVC_TTS_ENGINE"):
        tts_server._module_app()
