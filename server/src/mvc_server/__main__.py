"""python -m mvc_server [--listen HOST:PORT]: the server on uvicorn.

URLs and the Host check follow MVC_BIND, the address the user's browser and client reach. --listen is where uvicorn
itself listens, MVC_BIND by default; in a container it is 0.0.0.0:8765 behind the port compose publishes on MVC_BIND.
"""
import argparse
import asyncio
import contextlib
import logging
import os
import sys
import time
from pathlib import Path

import httpx
import uvicorn

from mvc_server import hardening, logs
from mvc_server.config import LOOPBACK_HOSTS, Settings, split_bind
from mvc_server.keys import KeyStore

log = logging.getLogger("mvc_server")

WS_MAX_SIZE = 65536  # whole messages; the per-message budget inside is 32 KB


def check_data_dir(data_dir: Path) -> None:
    """Refuse to start with a data folder this process cannot write; the message names the fix, not any content."""
    with contextlib.suppress(OSError):  # reported below, with the same advice
        data_dir.mkdir(parents=True, exist_ok=True)
    if not (data_dir.is_dir() and os.access(data_dir, os.W_OK | os.X_OK)):
        uid = os.getuid() if hasattr(os, "getuid") else "?"
        raise OSError(f"data folder is not writable by uid {uid}; create ./data and set MVC_UID/MVC_GID in .env to "
                      "your `id -u`/`id -g`")


def prepare_keys(data_dir: Path) -> KeyStore:
    """The key store, with the first key created on the first start. Logs the key file's place, never the key."""
    store = KeyStore(data_dir / "keys.json")
    key_file = data_dir / "client.key"
    if store.ensure_first_key(key_file):
        log.info("API key written to %s", key_file)
    elif not key_file.exists():
        log.warning("%s is missing; delete %s and restart to create a new key", key_file, data_dir / "keys.json")
    return store


def warn_if_open(settings: Settings) -> None:
    """Without a public URL, a bind beyond loopback serves the call page over plain HTTP, which phones refuse."""
    if not settings.public_url and split_bind(settings.bind)[0] not in LOOPBACK_HOSTS:
        log.warning("MVC_BIND listens beyond this computer without MVC_PUBLIC_URL: phones will refuse the "
                    "microphone over plain HTTP")


def uvicorn_config(app, host: str, port: int) -> uvicorn.Config:
    # log_config=None: uvicorn keeps its hands off logging, so its lines go out through the JSON handler.
    return uvicorn.Config(app, host=host.strip("[]"), port=port, ws_max_size=WS_MAX_SIZE, access_log=False,
                          log_config=None, server_header=False)


async def _serve(settings: Settings, store: KeyStore, host: str, port: int) -> None:
    from mvc_server.app import create_app
    from mvc_server.registry import CallRegistry
    from mvc_server.speech import HttpStt, HttpTts
    from mvc_server.vad import SileroVad

    async with httpx.AsyncClient() as client:
        stt = HttpStt(settings.stt_url, client, settings.stt_timeout_s)
        app = create_app(settings, registry=CallRegistry(settings), stt=stt,
                         tts=HttpTts(settings.tts_url, client), vad_factory=SileroVad, key_store=store,
                         clock=time.monotonic)
        await uvicorn.Server(uvicorn_config(app, host, port)).serve()


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mvc_server")
    parser.add_argument("--listen", metavar="HOST:PORT", help="where to listen (default: MVC_BIND)")
    args = parser.parse_args(argv)
    logs.install("server")
    if not hardening.no_dump():
        log.warning("could not mark the process non-dumpable")
    try:
        settings = Settings.from_env()
        host, port = split_bind(args.listen or settings.bind)
        warn_if_open(settings)
        check_data_dir(Path(settings.data_dir))
        store = prepare_keys(Path(settings.data_dir))
    except (ValueError, OSError) as e:  # the messages name variables and paths, never a value the user wrote as text
        log.error("cannot start: %s", e)
        return 2
    asyncio.run(_serve(settings, store, host, port))
    return 0


if __name__ == "__main__":
    sys.exit(main())
