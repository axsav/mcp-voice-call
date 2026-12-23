"""Download the speech model into the models volume if it is not there yet.

Runs at container start, before the server. The image sets HF_HUB_OFFLINE=1; the entry command lifts it for this
step only, so the server itself never reaches the network.

A marker file is written once the download has returned. Only the marker means "complete": a half-downloaded
folder (the container was stopped mid-way, or the weights arrived before the other files) has no marker and is
fetched again; the download itself resumes what is already there.
"""
import logging
import os
import sys
from collections.abc import Callable
from pathlib import Path

from app import logs

log = logging.getLogger(__name__)

MODELS_DIR = Path(os.environ.get("MVC_MODELS_DIR", "/models"))
MARKER = ".complete"
REPOS = {
    "base": "Systran/faster-whisper-base",
    "small": "Systran/faster-whisper-small",
    "medium": "Systran/faster-whisper-medium",
    "large-v3": "Systran/faster-whisper-large-v3",
    "large-v3-turbo": "dropbox-dash/faster-whisper-large-v3-turbo",  # was mobiuslabsgmbh/, which redirects here
}
OV_REPOS = {name: f"OpenVINO/whisper-{name}-int8-ov" for name in REPOS}  # the OpenVINO engine's int8 conversions


# The commit of each repository that is downloaded: what was checked is what a later start gets, whatever is pushed
# to the repository afterwards.
REVISIONS = {
    "Systran/faster-whisper-base": "ebe41f70d5b6dfa9166e2c581c45c9c0cfc57b66",
    "Systran/faster-whisper-small": "536b0662742c02347bc0e980a01041f333bce120",
    "Systran/faster-whisper-medium": "08e178d48790749d25932bbc082711ddcfdfbc4f",
    "Systran/faster-whisper-large-v3": "edaa852ec7e145841d8ffdb056a99866b5f0a478",
    "dropbox-dash/faster-whisper-large-v3-turbo": "0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf",
    "OpenVINO/whisper-base-int8-ov": "0606293f0511136ada21755a265492f623a934b8",
    "OpenVINO/whisper-small-int8-ov": "5b831719e093f86e1970be663e524fe001489f9b",
    "OpenVINO/whisper-medium-int8-ov": "8d43cce846729381f56bd45a1c70925cee2222ff",
    "OpenVINO/whisper-large-v3-int8-ov": "5603442ef51120fc1d5bb6c8749d01592b14acb5",
    "OpenVINO/whisper-large-v3-turbo-int8-ov": "b568445dd5dc8c695bde596f8acbb4694fd6ba64",
}


def _download(repo: str, local_dir: Path) -> None:
    from huggingface_hub import snapshot_download

    snapshot_download(repo, revision=REVISIONS[repo], local_dir=local_dir)


def ensure_model(model: str, root: Path = MODELS_DIR, downloader: Callable[[str, Path], None] = _download,
                 openvino: bool = False) -> Path:
    """The folder holding the model; downloaded first when its marker is absent. The OpenVINO conversion is kept
    beside the others, in <name>-ov."""
    target, repo = (root / f"{model}-ov", OV_REPOS[model]) if openvino else (root / model, REPOS[model])
    if (target / MARKER).exists():
        log.info("model %s already present", target.name)
        return target
    log.info("downloading model %s from %s", target.name, repo)
    target.mkdir(parents=True, exist_ok=True)
    downloader(repo, target)
    (target / MARKER).write_bytes(b"")
    return target


def main() -> int:
    from app.server import engine_from_env, settings_from_env

    logs.install("stt")
    try:
        model, _compute, _device = settings_from_env(os.environ)
    except ValueError as e:
        log.error("%s", e)
        return 2
    os.umask(0o022)  # the files must stay readable by the server's user
    ensure_model(model, openvino=engine_from_env(os.environ) == "openvino")
    return 0


if __name__ == "__main__":
    sys.exit(main())
