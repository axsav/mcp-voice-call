"""Who may call this service: the server, over the compose network.

A web page in the user's browser must not. Where the container's address can be reached from the host (Docker on
Linux), a page could otherwise send requests here and keep the service busy. Two rules keep pages out:

- The Host must be an IP address, localhost, a name without a dot (a compose service name) or a name under an ending
  kept for private networks (host.docker.internal). No site on the internet has such a name, so a page whose own
  domain is pointed at this address (DNS rebinding) is refused.
- A request with a body must carry the content type the server sends. A page of another site cannot send that type
  without asking first (a CORS preflight), and this service never answers one.
"""

import ipaddress
import json

PRIVATE_ENDINGS = (".internal", ".local", ".localhost", ".lan", ".home.arpa")  # never names on the internet
POST_TYPE = "application/octet-stream"


def _name(host: str) -> str:
    host = host.strip().lower()
    if host.startswith("["):  # [::1] or [::1]:9200
        return host[1:].split("]", 1)[0]
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def is_local(host: str) -> bool:
    """True for a Host header that names an IP address, localhost, a name without a dot or a name under a private
    ending, with or without a port."""
    name = _name(host)
    try:
        ipaddress.ip_address(name)
    except ValueError:
        if name.endswith(PRIVATE_ENDINGS):
            name = name.replace(".", "")
        return bool(name) and all(c.isalnum() or c in "-_" for c in name)
    return True


async def _refuse(send, status: int, kind: str, message: str) -> None:
    body = json.dumps({"error": {"type": kind, "message": message}}).encode("utf-8")
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


class OnlyTheServer:
    """ASGI middleware: answers 421 for a Host that is not local and 415 for a body of another content type."""

    def __init__(self, app):
        self._app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope["headers"])
            if not is_local(headers.get(b"host", b"").decode("latin-1")):
                await _refuse(send, 421, "misdirected_request", "this service answers only on the compose network")
                return
            if scope["method"] not in ("GET", "HEAD"):
                sent = headers.get(b"content-type", b"").decode("latin-1").split(";", 1)[0].strip().lower()
                if sent != POST_TYPE:
                    await _refuse(send, 415, "unsupported_media_type", f"the body must be {POST_TYPE}")
                    return
        await self._app(scope, receive, send)
