"""The API keys the agent's client presents. Only their SHA-256 is stored; the key itself goes once into the key file.

The store is a JSON list of {"name", "sha256": hex, "created_at": ISO time}: one named key per machine, so one can be
revoked alone. The server and the `mvc-keys` command are separate processes sharing the file; every write is atomic and
the server calls reload_if_changed() to see the other's changes. Nothing here logs or puts a key in an error message.
"""
import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)

KEY_PREFIX = "mvc_"
FIRST_KEY_NAME = "local"
NAME_RULE = "a key name is 1 to 32 letters, digits, dashes or underscores"
_NAME = re.compile(r"[A-Za-z0-9_-]{1,32}")


def new_key() -> str:
    return KEY_PREFIX + base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")


def _digest(key: str) -> bytes:
    return hashlib.sha256(key.encode("utf-8", "surrogatepass")).digest()


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class KeyStore:
    def __init__(self, path: Path):
        self._path = Path(path)
        self._entries: list[dict] = []
        self._signature: tuple | None = None
        self._entries = self._load()
        self._signature = self._stat()
        if self._unnamed:
            self._write()  # an older file: its keys become "local", and the file says so from now on

    def _stat(self) -> tuple | None:
        try:
            st = self._path.stat()
        except OSError:
            return None
        return st.st_mtime_ns, st.st_size

    def _load(self) -> list[dict]:
        """The entries on disk: {"name", "digest", "created_at"}. Raises ValueError for a file that cannot be read."""
        self._unnamed = False
        if not self._path.exists():
            return []
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                raise TypeError
            entries = []
            for e in raw:
                name = e.get("name")
                if name is None:
                    name, self._unnamed = FIRST_KEY_NAME, True
                if not (isinstance(name, str) and _NAME.fullmatch(name)):
                    raise ValueError
                created = e.get("created_at", "")
                if not isinstance(created, str):
                    raise TypeError
                entries.append({"name": name, "digest": bytes.fromhex(e["sha256"]), "created_at": created})
            return entries
        except (ValueError, TypeError, KeyError, AttributeError, UnicodeDecodeError):
            raise ValueError(f"the key store {self._path} is damaged; delete it to create a new key") from None

    def _write(self) -> None:
        """Atomic: the new content goes to a .tmp file that replaces the store, so no reader sees half a file."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(self._path.name + ".tmp")
        rows = [{"name": e["name"], "sha256": e["digest"].hex(), "created_at": e["created_at"]} for e in self._entries]
        tmp.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self._path)
        self._signature = self._stat()

    def ensure_first_key(self, key_file: Path) -> bool:
        """With no stored key: create one named "local", write it to `key_file` (mode 0600 where the file system has
        modes) and store its hash. True when a key was created. A stored key is never replaced, even when its key file
        is gone."""
        if self._entries:
            return False
        key = new_key()
        key_file = Path(key_file)
        key_file.parent.mkdir(parents=True, exist_ok=True)
        # The key file first, then the store. The other order could lose the key: only its hash would be kept. This
        # order is safe: a write that fails after the key file leaves a key nothing accepts and no stored key, the start
        # fails loudly (the caller exits 2), and the next start makes a new key into the same file, so the file and the
        # store never disagree once a start succeeds.
        fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(key + "\n")
        with contextlib.suppress(PermissionError):  # some bind mounts (Docker Desktop on Windows) refuse chmod
            os.chmod(key_file, 0o600)  # an existing file keeps its mode through O_CREAT
        self._entries = [{"name": FIRST_KEY_NAME, "digest": _digest(key), "created_at": _now()}]
        self._write()
        return True

    def add(self, name: str) -> str:
        """A new key for `name`, returned once; only its hash is kept. ValueError for a bad or taken name."""
        if not (isinstance(name, str) and _NAME.fullmatch(name)):
            raise ValueError(NAME_RULE)
        self._entries = self._load()  # the other process may have changed the file since this one read it
        if any(e["name"] == name for e in self._entries):
            raise ValueError(f"a key named {name} exists; names are unique")
        key = new_key()
        self._entries.append({"name": name, "digest": _digest(key), "created_at": _now()})
        self._write()
        return key

    def revoke(self, name: str) -> bool:
        """Remove the key called `name`; False when there is none."""
        self._entries = self._load()
        kept = [e for e in self._entries if e["name"] != name]
        if len(kept) == len(self._entries):
            return False
        self._entries = kept
        self._write()
        return True

    def names(self) -> list[tuple[str, str]]:
        """(name, created_at) of every key, in the order they were made."""
        return [(e["name"], e["created_at"]) for e in self._entries]

    def reload_if_changed(self) -> set[str]:
        """Read the file again when its mtime or size changed; the names that are gone since the last read. A file that
        cannot be read keeps the keys in memory: a half-written or damaged file must not lock everyone out."""
        signature = self._stat()
        if signature == self._signature:
            return set()
        self._signature = signature  # a broken file is reported once, not every second
        try:
            if signature is None:
                raise ValueError("gone")
            entries = self._load()
        except ValueError:
            log.warning("the key store could not be read; keeping the keys already loaded")
            return set()
        now = {(e["name"], e["digest"]) for e in entries}  # a key replaced under its own name is gone too
        removed = {e["name"] for e in self._entries if (e["name"], e["digest"]) not in now}
        self._entries = entries
        return removed

    def identify(self, presented: str) -> str | None:
        """The name of the key presented, or None."""
        if not isinstance(presented, str):
            return None
        given = _digest(presented)
        found = None
        for e in self._entries:  # every stored key is compared, none skipped
            if hmac.compare_digest(given, e["digest"]):
                found = e["name"]
        return found

    def check(self, presented: str) -> bool:
        return self.identify(presented) is not None
