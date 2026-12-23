import json
import logging
import sys
import types
from pathlib import Path

import numpy as np
import pytest
from app import engine_ov
from app.engine_ov import gpu_problem, log_mel, mel_filters

NODE = "/dev/dri/renderD128"


def test_a_listed_gpu_is_no_problem():
    assert gpu_problem(["CPU", "GPU.0"]) is None


def test_no_render_node_names_dev_dri():
    assert "/dev/dri" in gpu_problem(["CPU"], nodes=[])


def test_no_permission_names_the_group_id_to_set():
    problem = gpu_problem(["CPU"], nodes=[NODE], can_use=lambda *_: False, owner_gid=lambda _: 990)
    assert "MVC_RENDER_GID" in problem and "990" in problem


def test_a_usable_node_without_a_gpu_blames_the_driver():
    assert "driver" in gpu_problem(["CPU"], nodes=[NODE], can_use=lambda *_: True)


@pytest.mark.parametrize("n_mels", [128, 80])
def test_mel_filters(n_mels):
    filters = mel_filters(n_mels)
    assert filters.shape == (n_mels, 201)
    assert (filters >= 0).all() and (filters.sum(axis=1) > 0).all()


def test_silence_is_the_floor_everywhere():
    features = log_mel(np.zeros(16000, np.float32), mel_filters(128))
    assert features.shape == (1, 128, 3000) and features.dtype == np.float32
    assert np.allclose(features, (np.log10(1e-10) + 4) / 4) and np.allclose(features, -1.5)


def test_a_1_khz_tone_is_brightest_in_the_band_around_1_khz():
    filters = mel_filters(128)
    one_khz = 25  # the FFT bin of 1 kHz: 8000 Hz over 200 bins
    nearest = int(filters[:, one_khz].argmax())  # of the filters peaking at 1 kHz, the one that peaks highest there
    assert filters[nearest].argmax() == one_khz
    tone = np.sin(2 * np.pi * 1000 * np.arange(16000 * 3) / 16000).astype(np.float32)
    features = log_mel(tone, filters)
    assert int(features[0, :, 100].argmax()) == nearest
    assert features.min() >= features.max() - 2 - 1e-6


def test_audio_past_30_s_is_cut_to_3000_frames():
    assert log_mel(np.zeros(40 * 16000, np.float32), mel_filters(80)).shape == (1, 80, 3000)


# --- OpenVinoWhisper over fake OpenVINO modules -----------------------------

LANGS = {"<|en|>": 50259, "<|de|>": 50261, "<|sr|>": 50303}
START = 50258
VOCAB = 50400


class FakeRequest:
    def __init__(self, path, record):
        self.path, self.record = path, record
        self.tensors = {"last_hidden_state": np.ones((1, 1500, 8), np.float32)}

    def infer(self, inputs):
        self.record.append((Path(self.path).name, inputs))

    def reset_state(self):
        self.record.append(("reset", None))

    def get_tensor(self, name):
        return types.SimpleNamespace(data=self.tensors[name])


class FakeOpenVino:
    """openvino and openvino_genai as the engine uses them; GPU loads raise when gpu_fails, and a run on a device in
    run_fails raises. Like the real pipeline, a run on N_FFT / 2 samples or fewer raises."""

    def __init__(self, devices=("CPU", "GPU"), gpu_fails=False, run_fails=()):
        self.devices, self.gpu_fails, self.run_fails = list(devices), gpu_fails, set(run_fails)
        self.pipes, self.compiled, self.inferred, self.generated, self.samples = [], [], [], [], []
        self.streamers, self.pieces = [], []  # what generate was given to stop it, and the pieces it reports
        logits = np.zeros((1, 1, VOCAB), np.float32)
        logits[0, 0, LANGS["<|de|>"]] = 2.0
        self.logits = logits
        fake = self

        class Core:
            available_devices = fake.devices

            def compile_model(self, path, device, config):
                fake.compiled.append((path, device, config))
                request = FakeRequest(path, fake.inferred)
                request.tensors["logits"] = fake.logits
                return types.SimpleNamespace(create_infer_request=lambda: request)

        class Result:
            languages = ("<|de|>",)

            def __str__(self):
                return getattr(fake, "text", " Hallo")

        class ASRPipeline:
            def __init__(self, path, device, **options):
                if device == "GPU" and fake.gpu_fails:
                    raise RuntimeError("secret driver words")
                fake.pipes.append((path, device, options))
                self.device = device

            def generate(self, audio, **options):
                if self.device in fake.run_fails:
                    raise RuntimeError("secret kernel words")
                if len(audio) <= engine_ov.N_FFT // 2:
                    raise RuntimeError("the audio is too short")
                streamer = options.pop("streamer", None)
                fake.streamers.append(streamer)
                if streamer is not None and fake.pieces:
                    for piece in fake.pieces:
                        if streamer(piece):
                            break
                fake.generated.append(options)
                fake.samples.append(len(audio))
                return Result()

        self.openvino = types.ModuleType("openvino")
        self.openvino.Core = Core
        self.genai = types.ModuleType("openvino_genai")
        self.genai.ASRPipeline = ASRPipeline


@pytest.fixture
def model_dir(tmp_path):
    (tmp_path / "generation_config.json").write_text(json.dumps({"decoder_start_token_id": START, "lang_to_id": LANGS}))
    (tmp_path / "preprocessor_config.json").write_text(json.dumps({"feature_size": 80}))
    return tmp_path


@pytest.fixture
def fake_ov(monkeypatch):
    def install(**kw):
        fake = FakeOpenVino(**kw)
        monkeypatch.setitem(sys.modules, "openvino", fake.openvino)
        monkeypatch.setitem(sys.modules, "openvino_genai", fake.genai)
        return fake

    return install


def warnings_of(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


def test_the_gpu_is_used_when_it_loads(model_dir, fake_ov, caplog):
    fake = fake_ov()
    model = engine_ov.OpenVinoWhisper(model_dir, "gpu", "/cache")
    assert model.device == "gpu"
    assert fake.pipes == [(str(model_dir), "GPU", {"CACHE_DIR": "/cache"})]
    assert {device for _path, device, _config in fake.compiled} == {"GPU"}
    assert warnings_of(caplog) == []


def test_the_cpu_is_asked_for_by_its_openvino_name(model_dir, fake_ov, caplog):
    fake = fake_ov(devices=["CPU"])
    model = engine_ov.OpenVinoWhisper(model_dir, "cpu", "")
    assert model.device == "cpu" and fake.pipes == [(str(model_dir), "CPU", {})]
    assert warnings_of(caplog) == []  # the CPU was chosen: no warning


def test_a_wrong_render_group_runs_on_the_cpu_with_one_warning_naming_the_id(model_dir, fake_ov, caplog, monkeypatch):
    fake = fake_ov(devices=["CPU"])
    monkeypatch.setattr(engine_ov, "gpu_problem", lambda available: gpu_problem(
        available, nodes=[NODE], can_use=lambda *_: False, owner_gid=lambda _: 990))
    model = engine_ov.OpenVinoWhisper(model_dir, "gpu", "")
    assert model.device == "cpu" and [device for _p, device, _o in fake.pipes] == ["CPU"]
    [warning] = warnings_of(caplog)
    assert warning.startswith("listening runs on the CPU and will be slow:")
    assert "MVC_RENDER_GID" in warning and "990" in warning


def test_a_gpu_that_does_not_load_falls_back_naming_only_the_exception_type(model_dir, fake_ov, caplog):
    fake = fake_ov(gpu_fails=True)
    model = engine_ov.OpenVinoWhisper(model_dir, "gpu", "")
    assert model.device == "cpu" and [device for _p, device, _o in fake.pipes] == ["CPU"]
    [warning] = warnings_of(caplog)
    assert warning.startswith("listening runs on the CPU and will be slow:")
    assert "RuntimeError" in warning and "secret" not in warning


def test_a_gpu_whose_first_run_fails_falls_back_naming_only_the_exception_type(model_dir, fake_ov, caplog):
    fake = fake_ov(run_fails={"GPU"})
    model = engine_ov.OpenVinoWhisper(model_dir, "gpu", "")
    assert model.device == "cpu" and [device for _p, device, _o in fake.pipes] == ["GPU", "CPU"]
    assert {device for _path, device, _config in fake.compiled[-2:]} == {"CPU"}  # the probability step too
    [warning] = warnings_of(caplog)
    assert warning.startswith("listening runs on the CPU and will be slow:")
    assert "did not load on the GPU" in warning and "RuntimeError" in warning and "secret" not in warning
    assert len(fake.generated) == 2  # the warm-up's two runs, once more, on the CPU


def test_a_first_run_that_fails_on_the_cpu_stops_the_start(model_dir, fake_ov):
    fake_ov(run_fails={"CPU"})
    with pytest.raises(RuntimeError):
        engine_ov.OpenVinoWhisper(model_dir, "cpu", "")


def test_a_gpu_fallback_whose_cpu_run_fails_too_stops_the_start(model_dir, fake_ov):
    fake_ov(run_fails={"GPU", "CPU"})
    with pytest.raises(RuntimeError):
        engine_ov.OpenVinoWhisper(model_dir, "gpu", "")


def test_the_warm_up_runs_each_beam_the_device_uses_and_the_probability_step(model_dir, fake_ov):
    fake = fake_ov()
    engine_ov.OpenVinoWhisper(model_dir, "gpu", "")
    # a short token limit: on silence the model would otherwise invent text up to the full limit
    assert fake.generated == [{"task": "transcribe", "num_beams": 1, "max_new_tokens": 8, "language": "<|en|>"}]
    assert fake.samples == [16000]
    fake = fake_ov(devices=["CPU"])
    engine_ov.OpenVinoWhisper(model_dir, "gpu", "")
    # the CPU also runs the wide beam, on a clip that is not short
    assert fake.generated == [{"task": "transcribe", "num_beams": 5, "max_new_tokens": 8, "language": "<|en|>"},
                              {"task": "transcribe", "num_beams": 1, "max_new_tokens": 8, "language": "<|en|>"}]
    assert fake.samples == [24000, 16000]
    assert [name for name, _inputs in fake.inferred] == ["openvino_encoder_model.xml", "reset",
                                                          "openvino_decoder_model.xml"]


def loaded(fake_ov, model_dir, **kw):
    """The fake modules and a model loaded on the GPU, with the records of its warm-up cleared."""
    fake = fake_ov(**kw)
    model = engine_ov.OpenVinoWhisper(model_dir, "gpu", "")
    fake.generated.clear()
    fake.streamers.clear()
    fake.inferred.clear()
    fake.samples.clear()
    return fake, model


def test_audio_under_one_second_is_padded_to_one_second_for_the_pipeline(model_dir, fake_ov):
    fake, model = loaded(fake_ov, model_dir)
    for n in (1, 200, 201, 15999):
        segments, _info = model.transcribe(np.ones(n, np.float32), language="en")
        assert [s.text for s in segments] == [" Hallo"]
    model.transcribe(np.zeros(16001, np.float32), language="en")
    assert fake.samples == [16000, 16000, 16000, 16000, 16001]


def test_language_probs_come_from_one_encoder_and_one_decoder_step(model_dir, fake_ov):
    fake, model = loaded(fake_ov, model_dir)
    probs = model.language_probs(np.zeros(16000, np.float32))
    assert set(probs) == {"en", "de", "sr"} and abs(sum(probs.values()) - 1) < 1e-9
    assert max(probs, key=probs.get) == "de"
    encoder, reset, decoder = fake.inferred
    assert encoder[0] == "openvino_encoder_model.xml" and encoder[1]["input_features"].shape == (1, 80, 3000)
    assert reset == ("reset", None)
    assert decoder[0] == "openvino_decoder_model.xml" and decoder[1]["input_ids"].tolist() == [[START]]


def test_transcribe_passes_language_beam_and_prompt(model_dir, fake_ov):
    fake, model = loaded(fake_ov, model_dir)
    segments, info = model.transcribe(np.zeros(32000, np.float32), language="sr", beam_size=3, initial_prompt="deploy",
                                      condition_on_previous_text=False)
    assert [s.text for s in segments] == [" Hallo"] and info.language == "sr"
    assert fake.generated == [{"task": "transcribe", "num_beams": 1, "max_new_tokens": 440, "language": "<|sr|>",
                               "initial_prompt": "deploy"}]


def test_transcribe_reports_the_detected_language_and_probs_on_demand(model_dir, fake_ov):
    fake, model = loaded(fake_ov, model_dir)
    _segments, info = model.transcribe(np.zeros(16000, np.float32))
    assert info.language == "de" and "language" not in fake.generated[0]
    assert fake.inferred == []  # the probability step runs only when asked
    probs = info.language_probs()
    assert max(probs, key=probs.get) == "de"


def test_audio_past_30_s_turns_timestamps_on(model_dir, fake_ov):
    fake, model = loaded(fake_ov, model_dir)
    model.transcribe(np.zeros(30 * 16000, np.float32))
    model.transcribe(np.zeros(31 * 16000, np.float32))
    assert ["return_timestamps" in g for g in fake.generated] == [False, True]


def test_the_driver_message_says_which_chips_the_image_supports():
    message = gpu_problem(["CPU"], nodes=[NODE], can_use=lambda *_: True)
    assert "the Intel driver offers no GPU" in message and "11th-generation" in message and "CPU setup" in message


@pytest.mark.parametrize("written", ["............", " ...", "", " ?!"])
def test_text_without_a_letter_or_digit_is_no_text(model_dir, fake_ov, written):
    fake, model = loaded(fake_ov, model_dir)
    fake.text = written  # what the model writes for a clip with no speech in it
    segments, _info = model.transcribe(np.zeros(16000, np.float32), language="en", beam_size=5)
    assert [s.text for s in segments] == [""]


def test_text_with_a_digit_is_kept(model_dir, fake_ov):
    fake, model = loaded(fake_ov, model_dir)
    fake.text = " 7."
    segments, _info = model.transcribe(np.zeros(16000, np.float32), language="en")
    assert [s.text for s in segments] == [" 7."]


@pytest.mark.parametrize(("written", "kept"), [
    (" ".join(["Red."] * 300), "Red."),
    ("Okay. " + " ".join(["Red."] * 40), "Okay. Red."),
    (" ".join(["Thank you."] * 12), "Thank you."),
    (" ".join(["thank you very much"] * 9) + " thank you", "thank you very much"),   # the limit cut the last one
    (" ".join(["Red."] * 20) + " and then blue.", "Red. and then blue."),
    ("Red. red. RED. " + " ".join(["red."] * 6), "Red."),
    ("Op, op, op, op, op, op, op, op.", "Op,"),                                       # punctuation does not hide it
    ("no no no no no no no", "no no no no no no no"),                                 # seven: a person can say that
    ("one two three four five six seven eight", "one two three four five six seven eight"),
    ("I said yes. I said yes. I said yes.", "I said yes. I said yes. I said yes."),
    ("", ""),
])
def test_a_phrase_repeated_eight_times_or_more_is_said_once(written, kept):
    assert engine_ov.collapse_repeats(written) == kept


def test_a_loop_from_the_model_reaches_the_caller_as_one_phrase(model_dir, fake_ov):
    fake, model = loaded(fake_ov, model_dir)
    fake.text = " " + " ".join(["Red."] * 300)
    segments, _info = model.transcribe(np.zeros(16000, np.float32), language="en", beam_size=5)
    assert [s.text for s in segments] == ["Red."]


@pytest.mark.parametrize(("seconds", "beam"), [(0.3, 1), (1.0, 1), (1.49, 1), (1.5, 5), (4.0, 5)])
def test_on_the_cpu_a_clip_under_a_second_and_a_half_is_decoded_with_a_beam_of_one(model_dir, fake_ov, seconds, beam):
    # with a wider beam the model can write to its token limit on one short word: 12 s for a "Red." was measured
    fake, model = loaded(fake_ov, model_dir, devices=["CPU"])
    model.transcribe(np.ones(int(seconds * 16000), np.float32), language="en", beam_size=5)
    assert [g["num_beams"] for g in fake.generated] == [beam]


def test_a_beam_of_one_stays_one_on_a_long_clip(model_dir, fake_ov):
    fake, model = loaded(fake_ov, model_dir)
    model.transcribe(np.ones(5 * 16000, np.float32), language="en", beam_size=1)
    assert [g["num_beams"] for g in fake.generated] == [1]


@pytest.mark.parametrize("beam", [1, 5])
def test_on_the_gpu_every_clip_is_decoded_with_a_beam_of_one(model_dir, fake_ov, beam):
    fake, model = loaded(fake_ov, model_dir)
    model.transcribe(np.ones(5 * 16000, np.float32), language="en", beam_size=beam)
    assert [g["num_beams"] for g in fake.generated] == [1]


def test_a_transcription_that_writes_too_long_is_stopped(model_dir, fake_ov, monkeypatch, caplog):
    fake, model = loaded(fake_ov, model_dir)
    now = [100.0]
    monkeypatch.setattr(engine_ov.time, "monotonic", lambda: now[0])
    model.transcribe(np.ones(32000, np.float32), language="en")
    (streamer,) = fake.streamers
    assert streamer("more") is False and caplog.records == []     # inside the limit: goes on, and no warning
    now[0] += engine_ov.WRITE_LIMIT_S
    assert streamer("more") is True                               # the limit is over: True stops the model

    stops, real = [], fake.genai.ASRPipeline.generate

    def slow_generate(self, audio, **options):  # a model that takes six seconds for each piece it writes
        for _ in range(3):
            now[0] += 6.0
            stops.append(options["streamer"]("piece"))
            if stops[-1]:
                break
        return real(self, audio, **options)
    monkeypatch.setattr(fake.genai.ASRPipeline, "generate", slow_generate)
    model.transcribe(np.ones(32000, np.float32), language="en")
    assert stops == [False, False, True]  # the limit counts from the first piece
    assert [r.getMessage() for r in caplog.records] == [
        "a transcription was stopped after 10 s of writing; its text may be cut short"]


def test_a_slow_start_before_the_first_piece_is_not_writing(model_dir, fake_ov, monkeypatch, caplog):
    fake, model = loaded(fake_ov, model_dir)
    now = [100.0]
    monkeypatch.setattr(engine_ov.time, "monotonic", lambda: now[0])
    stops, real = [], fake.genai.ASRPipeline.generate

    def slow_start(self, audio, **options):  # thirty seconds of preparing, then two quick pieces, then a slow end
        now[0] += 30.0
        stops.append(options["streamer"]("one"))
        now[0] += 1.0
        stops.append(options["streamer"]("two"))
        now[0] += 30.0
        return real(self, audio, **options)
    monkeypatch.setattr(fake.genai.ASRPipeline, "generate", slow_start)
    segments, _info = model.transcribe(np.ones(32000, np.float32), language="en")
    assert stops == [False, False] and [s.text for s in segments] == [" Hallo"]
    assert caplog.records == []


def test_the_wide_beam_on_the_cpu_gets_nothing_to_stop_it(model_dir, fake_ov):
    fake, model = loaded(fake_ov, model_dir, devices=["CPU"])
    model.transcribe(np.ones(5 * 16000, np.float32), language="en", beam_size=5)
    assert fake.streamers == [None]
