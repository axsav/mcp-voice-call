"""Silero speech detector: 16 kHz mono PCM16 frames in, speech probability out."""
import numpy as np


class SileroVad:
    """Wraps the Silero VAD ONNX model.

    The model takes 512-sample windows with the previous 64 samples in front and
    keeps a recurrent state between windows. Callers send frames of any size
    (the page sends 320 samples), so the class buffers them.
    """

    def __init__(self, model_path: str | None = None):
        import importlib.util
        import os

        import onnxruntime as ort

        if model_path is None:  # the pip package ships the model; locating it this way does not import torch
            pkg = importlib.util.find_spec("silero_vad").submodule_search_locations[0]
            model_path = os.path.join(pkg, "data", "silero_vad.onnx")
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        self._s = ort.InferenceSession(model_path, sess_options=opts, providers=["CPUExecutionProvider"])
        self.reset()

    def reset(self) -> None:
        self._state = np.zeros((2, 1, 128), np.float32)
        self._context = np.zeros((1, 64), np.float32)
        self._buf = np.zeros(0, np.float32)
        self._last = 0.0

    def prob(self, frame: bytes) -> float:
        """Feed one frame; return the probability of the latest complete window (the previous one if none completed)."""
        self._buf = np.concatenate([self._buf, np.frombuffer(frame, "<i2").astype(np.float32) / 32768])
        while len(self._buf) >= 512:
            window = np.concatenate([self._context, self._buf[None, :512]], axis=1)
            self._buf = self._buf[512:]
            out, self._state = self._s.run(
                None, {"input": window, "state": self._state, "sr": np.array(16000, dtype=np.int64)}
            )
            self._context = window[:, -64:]
            self._last = float(out[0][0])
        return self._last
