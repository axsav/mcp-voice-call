import logging
import os
import sys
import types

import numpy as np
import pytest
from app import server
from app.server import create_app, engine_from_env, pick_language, settings_from_env, whisper_languages
from fastapi.testclient import TestClient


class FakeModel:
    def __init__(self, text="Здраво, како си", language="sr", probs=(("sr", 0.9), ("en", 0.1)), fail=None):
        self.text, self.language, self.probs, self.fail, self.calls = text, language, list(probs), fail, []

    def transcribe(self, audio, language=None, **kw):
        if self.fail:
            raise self.fail
        self.calls.append(types.SimpleNamespace(audio=audio, language=language, kw=kw))
        used = language or self.language
        info = types.SimpleNamespace(language=used, language_probability=dict(self.probs).get(used, 0.0),
                                     all_language_probs=self.probs, duration=len(audio) / 16000)
        return iter([types.SimpleNamespace(text=" " + self.text + " ")]), info


PCM = (np.ones(16000, dtype=np.int16) * 16384).tobytes()  # 1 s at half scale


def post(model, body=PCM, headers=None, **params):
    client = TestClient(create_app(model))
    return client.post("/transcribe", params={"languages": "sr,en", **params}, content=body, headers=headers)


def test_pick_language_any_whisper_code():
    assert pick_language({"de": 0.7, "en": 0.2}, ["en", "de"]) == "de"


def test_pick_language_sr_family():
    assert pick_language({"hr": 0.5, "sr": 0.2, "en": 0.3}, ["sr", "en"]) == "sr"


def test_pick_language_ignores_languages_that_are_not_allowed():
    assert pick_language({"ru": 0.6, "en": 0.3, "sr": 0.1}, ["sr", "en"]) == "en"


def test_pick_language_with_one_choice_or_no_signal():
    assert pick_language({"en": 0.99}, ["sr"]) == "sr" and pick_language({}, ["sr", "en"]) == "sr"


def test_languages_must_be_whisper_codes():
    r = post(FakeModel(), languages="xx")
    assert (r.status_code, r.json()["error"]["type"]) == (400, "invalid_request")
    assert post(FakeModel(), languages="en,de").status_code == 200


def test_latin_only_for_sr():
    assert post(FakeModel(), languages="sr").json()["text"] == "Zdravo, kako si"
    ru = FakeModel(text="Привет", language="ru", probs=(("ru", 1.0),))
    assert post(ru, languages="ru").json()["text"] == "Привет"


def test_reply_shape():
    r = post(FakeModel()).json()
    assert set(r) == {"text", "language", "duration_ms", "stt_ms"}
    assert (r["language"], r["duration_ms"]) == ("sr", 1000) and r["stt_ms"] >= 0


def test_a_croatian_detection_is_run_again_as_serbian():
    m = FakeModel(language="hr", probs=(("hr", 0.8), ("en", 0.2)))
    assert post(m).json()["language"] == "sr" and [c.language for c in m.calls] == [None, "sr"]


def test_an_allowed_detection_is_not_run_again():
    m = FakeModel(text="Hello there", language="en", probs=(("en", 0.95), ("sr", 0.05)))
    assert post(m).json()["text"] == "Hello there"
    assert len(m.calls) == 1


def test_one_allowed_language_is_passed_straight_through():
    m = FakeModel()
    post(m, languages="en")
    assert [c.language for c in m.calls] == ["en"]


def test_audio_reaches_the_model_as_a_float_array_with_the_prompt():
    m = FakeModel()
    post(m, prompt="merge, deploy")
    a = m.calls[0].audio
    assert isinstance(a, np.ndarray) and a.dtype == np.float32 and abs(float(a[0]) - 0.5) < 0.001
    assert m.calls[0].kw["initial_prompt"] == "merge, deploy" and m.calls[0].kw["condition_on_previous_text"] is False


def test_the_prompt_may_come_in_the_x_prompt_header():
    m = FakeModel()
    post(m, headers={"X-Prompt": "merge, deploy"})
    assert m.calls[0].kw["initial_prompt"] == "merge, deploy"


def test_no_prompt_is_none():
    m = FakeModel()
    post(m, prompt="")
    assert m.calls[0].kw["initial_prompt"] is None


def test_beam_defaults_to_5():
    m = FakeModel()
    post(m)
    assert [c.kw["beam_size"] for c in m.calls] == [5]


@pytest.mark.parametrize("beam", [1, 3])
def test_beam_reaches_the_model(beam):
    m = FakeModel()
    assert post(m, beam=beam).status_code == 200
    assert [c.kw["beam_size"] for c in m.calls] == [beam]


@pytest.mark.parametrize("languages", ["sr,en", "en,de", "sr,en,de"])
def test_beam_reaches_both_passes_when_the_language_is_detected(languages):
    m = FakeModel(text="Hello there", language="hr", probs=(("hr", 0.1), ("en", 0.5), ("de", 0.4)))
    assert post(m, languages=languages, beam=2).status_code == 200
    assert m.calls[0].language is None and len(m.calls) == 2
    assert [c.kw["beam_size"] for c in m.calls] == [2, 2]


@pytest.mark.parametrize("beam", ["0", "6", "1.5", "abc", "", "9" * 5000])
def test_a_bad_beam_is_refused(beam):
    m = FakeModel()
    r = post(m, beam=beam)
    assert (r.status_code, r.json()["error"]) == (400, {"type": "invalid_request",
                                                        "message": "beam must be an integer within 1..5"})
    assert m.calls == []


def test_no_segments_is_empty_text():
    m = FakeModel()
    m.transcribe = lambda audio, language=None, **kw: (
        iter([]), types.SimpleNamespace(language="en", language_probability=0.5, all_language_probs=[("en", 0.5)]))
    assert post(m).json()["text"] == ""


@pytest.mark.parametrize("body,params,status", [
    (PCM[:-1], {}, 400), (b"", {}, 400), (PCM, {"languages": "xx"}, 400), (PCM, {"prompt": "x" * 301}, 400),
    (b"\x00" * 1_920_002, {}, 413)])
def test_bad_requests(body, params, status):
    assert post(FakeModel(), body=body, **params).status_code == status


@pytest.mark.parametrize("device, name", [("cuda", "GPU"), ("cpu", "CPU")])
def test_out_of_memory_is_503_and_names_the_device(device, name):
    client = TestClient(create_app(FakeModel(fail=RuntimeError("CUDA out of memory")), device=device))
    r = client.post("/transcribe", params={"languages": "sr,en"}, content=PCM)
    assert (r.status_code, r.json()["error"]["type"]) == (503, "out_of_memory")
    assert r.json()["error"]["message"] == f"the {name} is out of memory"


def test_other_failure_is_500_without_the_message():
    r = post(FakeModel(fail=RuntimeError("secret words")))
    assert r.status_code == 500 and "secret" not in r.text


def test_health():
    got = TestClient(create_app(FakeModel())).get("/health").json()
    assert got == {"status": "healthy", "model": "large-v3", "compute_type": "int8_float16", "device": "cuda"}


def test_settings_from_env():
    assert settings_from_env({}) == ("large-v3", "int8_float16", "cuda")
    assert settings_from_env({"MVC_DEVICE": "cpu", "MVC_STT_MODEL": "small", "MVC_STT_COMPUTE": "int8"}) == (
        "small", "int8", "cpu")
    for model in ("base", "small", "medium", "large-v3-turbo", "large-v3"):
        assert settings_from_env({"MVC_STT_MODEL": model})[0] == model


def test_a_gpu_precision_on_the_cpu_refuses_the_start():
    for compute in ("int8_float16", "float16"):
        with pytest.raises(ValueError, match="^MVC_STT_COMPUTE on the CPU must be one of int8, int8_float32, float32$"):
            settings_from_env({"MVC_DEVICE": "cpu", "MVC_STT_COMPUTE": compute})


def test_an_unknown_device_refuses_the_start():
    with pytest.raises(ValueError, match="^MVC_DEVICE must be cuda or cpu$"):
        settings_from_env({"MVC_DEVICE": "gpu"})


@pytest.mark.parametrize("var", ["MVC_STT_MODEL", "MVC_STT_COMPUTE", "MVC_DEVICE"])
def test_invalid_setting_is_refused_naming_the_variable(var):
    with pytest.raises(ValueError, match=var):
        settings_from_env({var: "nonsense"})


def test_a_bad_stt_setting_stops_the_start_with_one_json_line_and_exit_2():
    import json
    import subprocess
    import sys
    from pathlib import Path

    env = dict(os.environ, MVC_STT_MODEL="secret-model-name", MVC_SKIP_LOAD="1")
    done = subprocess.run([sys.executable, "-c", "import app.server"], cwd=Path(__file__).resolve().parents[1], env=env,
                          capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 2
    lines = done.stderr.strip().splitlines()
    assert len(lines) == 1 and "Traceback" not in done.stderr
    line = json.loads(lines[0])
    assert line["service"] == "stt" and line["level"] == "error" and "MVC_STT_MODEL" in line["msg"]
    assert "secret-model-name" not in done.stderr  # the value may be text the user wrote


# --- the OpenVINO engine ------------------------------------------------------

class FakeOvModel:
    """Shaped like engine_ov.OpenVinoWhisper: info.language_probs is a callable, counted when called."""

    def __init__(self, text="Hello there", language="en", probs=None, device="gpu", fail=None):
        self.text, self.language, self.probs, self.device, self.fail = text, language, probs or {}, device, fail
        self.calls, self.probs_calls = [], 0

    def language_probs(self, audio):
        self.probs_calls += 1
        return dict(self.probs)

    def transcribe(self, audio, *, language=None, beam_size=1, initial_prompt=None, **ignored):
        if self.fail:
            raise self.fail
        self.calls.append(types.SimpleNamespace(language=language, beam_size=beam_size, initial_prompt=initial_prompt))
        info = types.SimpleNamespace(language=language or self.language,
                                     language_probs=lambda: self.language_probs(audio))
        return [types.SimpleNamespace(text=" " + self.text + " ")], info


def test_engine_from_env():
    assert engine_from_env({}) == "faster-whisper"
    assert engine_from_env({"MVC_STT_ENGINE": "openvino"}) == "openvino"
    with pytest.raises(ValueError, match="^MVC_STT_ENGINE must be one of faster-whisper, openvino$"):
        engine_from_env({"MVC_STT_ENGINE": "secret-engine"})


OV = {"MVC_STT_ENGINE": "openvino"}


def test_openvino_settings_from_env():
    assert settings_from_env(OV) == ("large-v3-turbo", "int8", "gpu")
    assert settings_from_env({**OV, "MVC_STT_DEVICE": "cpu"}) == ("large-v3-turbo", "int8", "cpu")
    assert settings_from_env({**OV, "MVC_STT_MODEL": "small"}) == ("small", "int8", "gpu")
    assert settings_from_env({**OV, "MVC_DEVICE": "nonsense"}) == ("large-v3-turbo", "int8", "gpu")


@pytest.mark.parametrize("device", ["GPU", "cuda", "nonsense"])
def test_an_unknown_openvino_device_refuses_the_start(device):
    with pytest.raises(ValueError, match="^MVC_STT_DEVICE must be gpu or cpu$"):
        settings_from_env({**OV, "MVC_STT_DEVICE": device})


def test_an_unknown_openvino_model_refuses_the_start():
    with pytest.raises(ValueError, match="MVC_STT_MODEL"):
        settings_from_env({**OV, "MVC_STT_MODEL": "nonsense"})


def test_openvino_an_allowed_detection_stands_without_the_probability_step():
    m = FakeOvModel(language="en")
    assert post(m, languages="en,sr").json()["language"] == "en"
    assert [c.language for c in m.calls] == [None] and m.probs_calls == 0


def test_openvino_a_croatian_detection_is_run_again_as_serbian_in_latin():
    m = FakeOvModel(text="Здраво, како си", language="hr")
    r = post(m, languages="en,sr").json()
    assert (r["language"], r["text"]) == ("sr", "Zdravo, kako si")
    assert [c.language for c in m.calls] == [None, "sr"] and m.probs_calls == 0


def test_openvino_a_detection_not_allowed_asks_for_the_probabilities_once():
    m = FakeOvModel(language="de", probs={"en": 0.2, "sr": 0.7, "de": 0.1})
    assert post(m, languages="en,sr").json()["language"] == "sr"
    assert [c.language for c in m.calls] == [None, "sr"] and m.probs_calls == 1


def test_openvino_one_language_is_forced_without_detection():
    m = FakeOvModel(language="de")
    assert post(m, languages="sr").json()["language"] == "sr"
    assert [c.language for c in m.calls] == ["sr"] and m.probs_calls == 0


def test_health_reports_the_device_the_model_really_uses():
    got = TestClient(create_app(FakeOvModel(device="cpu"), device="gpu")).get("/health").json()
    assert got["device"] == "cpu"


@pytest.mark.parametrize("used, name", [("gpu", "GPU"), ("cpu", "CPU")])
def test_out_of_memory_names_the_device_the_model_really_uses(used, name):
    client = TestClient(create_app(FakeOvModel(device=used, fail=RuntimeError("out of memory")), device="gpu"))
    r = client.post("/transcribe", params={"languages": "sr,en"}, content=PCM)
    assert (r.status_code, r.json()["error"]["message"]) == (503, f"the {name} is out of memory")


def test_whisper_languages_without_faster_whisper_is_the_built_in_list(monkeypatch):
    monkeypatch.setitem(sys.modules, "faster_whisper", None)  # absent, as in the Intel image
    known = whisper_languages()  # the real function: imported before the autouse fixture replaced it
    assert len(known) == len(server.WHISPER_LANGUAGES) == 100
    assert {"en", "sr", "hr", "bs", "yue"} <= known


def test_the_openvino_warm_up_uses_the_default_beam():
    from app import engine_ov

    assert engine_ov.WARM_UP_BEAM == server.DEFAULT_BEAM


def test_the_openvino_lifespan_loads_the_model_and_reports_its_device(monkeypatch, caplog, tmp_path):
    from app import engine_ov

    loaded, made = [], []

    def fake_engine(path, device, cache_dir):
        loaded.append((path, device, cache_dir))
        made.append(FakeOvModel(device="cpu"))
        return made[-1]

    monkeypatch.setattr(engine_ov, "OpenVinoWhisper", fake_engine)
    monkeypatch.setattr(server.logs, "install", lambda service: None)
    for name, value in {**OV, "MVC_STT_MODEL": "small", "MVC_MODELS_DIR": str(tmp_path),
                        "MVC_CACHE_DIR": "/cache"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("MVC_SKIP_LOAD")
    caplog.set_level(logging.INFO, logger="app.server")
    with TestClient(server._module_app()) as client:
        assert client.get("/health").json()["device"] == "cpu"
    assert loaded == [(tmp_path / "small-ov", "gpu", "/cache")]
    # the engine warms itself up while loading, where a failed first run on the GPU can still fall back
    assert made[0].calls == [] and made[0].probs_calls == 0
    assert any(r.getMessage().startswith("listening on the cpu, ready in ") for r in caplog.records)
