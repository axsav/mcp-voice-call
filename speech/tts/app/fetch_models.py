"""Download the speech model and every voice into the models volume if they are not there yet.

Runs at container start, before the server. The image sets HF_HUB_OFFLINE=1; the entry command lifts it for this
step only, so the server itself never reaches the network.

A marker file is written once the download has returned. Only the marker means "complete": a half-downloaded
folder (the container was stopped mid-way) has no marker and is fetched again.
"""
import logging
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from app import logs

log = logging.getLogger(__name__)

MODELS_DIR = Path(os.environ.get("MVC_MODELS_DIR", "/models"))
REPO = "hexgrad/Kokoro-82M"
FOLDER = "kokoro"
# a new marker name: a volume filled by an older image (English voices only, marker ".complete") downloads the rest once
MARKER = ".complete-v2"
# the model, its config and every voice
PATTERNS = ("config.json", "kokoro-v1_0.pth", "voices/*")
# the same model converted for OpenVINO, for the Intel image (MVC_TTS_ENGINE=openvino): its own folder and voices
OV_REPO = "OpenVINO/Kokoro-82M-fp16-ov"
OV_FOLDER = "kokoro-ov"
OV_PATTERNS = ("config.json", "openvino_model.*", "voices/*")


# The commit of each repository that is downloaded: what was checked is what a later start gets, whatever is pushed
# to the repository afterwards.
REVISIONS = {REPO: "f3ff3571791e39611d31c381e3a41a3af07b4987", OV_REPO: "7bf2baa2b2441a8f71cec74279ffd20503421549"}


def _download(repo: str, local_dir: Path, patterns: Sequence[str]) -> None:
    from huggingface_hub import snapshot_download

    snapshot_download(repo, revision=REVISIONS[repo], local_dir=local_dir, allow_patterns=list(patterns))


def ensure_model(root: Path = MODELS_DIR, downloader: Callable[[str, Path, Sequence[str]], None] = _download,
                 openvino: bool = False) -> Path:
    """The folder holding the model (the OpenVINO conversion when openvino); downloaded first when its marker is
    absent."""
    folder, repo, patterns = (OV_FOLDER, OV_REPO, OV_PATTERNS) if openvino else (FOLDER, REPO, PATTERNS)
    target = root / folder
    if (target / MARKER).exists():
        log.info("model %s already present", folder)
        return target
    log.info("downloading model %s from %s", folder, repo)
    target.mkdir(parents=True, exist_ok=True)
    downloader(repo, target, patterns)
    (target / MARKER).write_bytes(b"")
    return target


def main() -> int:
    logs.install("tts")
    os.umask(0o022)  # the files must stay readable by the server's user
    ensure_model(openvino=os.environ.get("MVC_TTS_ENGINE") == "openvino")
    return 0


if __name__ == "__main__":
    sys.exit(main())
