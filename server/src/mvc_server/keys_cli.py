"""`mvc-keys`: add, list and revoke the named API keys. Run it where the data folder is (in the container:
`docker compose exec server mvc-keys add laptop`). The running server notices the change within a second."""
import argparse
import sys
from pathlib import Path

from mvc_server.config import Settings
from mvc_server.keys import KeyStore


def main(argv: list[str] | None = None, *, data_dir: Path | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mvc-keys", description="Manage the API keys of mcp-voice-call.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("add", help="make a key for a machine; it is shown once").add_argument("name")
    sub.add_parser("list", help="the names and dates of the keys, never the keys")
    sub.add_parser("revoke", help="remove a key; its call ends").add_argument("name")
    args = parser.parse_args(argv)
    data_dir = Path(data_dir) if data_dir is not None else Path(Settings.from_env().data_dir)
    try:
        store = KeyStore(data_dir / "keys.json")
    except ValueError as e:
        print(f"mvc-keys: {e}", file=sys.stderr)
        return 1
    if args.command == "add":
        try:
            key = store.add(args.name)
        except ValueError as e:
            print(f"mvc-keys: {e}", file=sys.stderr)
            return 1
        print(key)
        print(f"Key for {args.name}: save it in that machine's key file; it is not shown again.", file=sys.stderr)
    elif args.command == "list":
        for name, created in store.names():
            print(f"{name}\t{created}")
    elif not store.revoke(args.name):
        print(f"mvc-keys: no key named {args.name}", file=sys.stderr)
        return 1
    else:
        print(f"Revoked {args.name}.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
