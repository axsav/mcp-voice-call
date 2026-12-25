"""HTTP client for the server's call routes. Standard library only."""

import http.client
import ipaddress
import json
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request

from mcp_voice_call import __version__
from mcp_voice_call.keyfile import KeyFileError, read_key

MAX_RESPONSE_BYTES = 1024 * 1024
SESSION_TIMEOUT_S = 3.0  # the session notices (escape, typed, bind) are best effort too
ACK_TIMEOUT_S = 2.0
PAUSED_TIMEOUT_S = 2.0  # the "agent was stopped" notice is best effort: it never waits long
USER_AGENT = f"mcp-voice-call/{__version__}"
KIND_MAX, MESSAGE_MAX = 64, 300  # the server's error type and message are cut to these lengths


# Kinds whose message is already plain words for the agent, so the desk reports the message alone.
PLAIN_KINDS = ("unreachable", "key_file", "ca_file", "certificate", "server_url", "invalid_request_error")


class ServerError(Exception):
    """kind is the server's error type, or http_<status>, unreachable, timeout, bad_request, bad_response, key_file,
    ca_file (the root certificate file cannot be used), certificate (the server's certificate is not trusted) or
    server_url (the server address cannot be used).
    kind and message are cut to KIND_MAX and MESSAGE_MAX characters; callers redact the key before building one."""

    def __init__(self, status, kind, message):
        kind, message = kind[:KIND_MAX], message[:MESSAGE_MAX]
        super().__init__(f"{kind}: {message}")
        self.status = status
        self.kind = kind
        self.message = message


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # the 3xx surfaces as an HTTPError; the key is never sent anywhere else


def unset_if_blank(ca_file):
    """None for a ca_file that is empty or still the plugin's unresolved placeholder (${user_config.ca_file}): the
    plugin host may leave that text in place when the optional setting is not set. Otherwise the value."""
    if not ca_file or ca_file.strip().startswith("${user_config."):
        return None
    return ca_file


def _tls_context(ca_file):
    """The system's roots, or only the one root in ca_file: a server on another computer signs its certificate with its
    own local root, and that root is trusted for this client alone. Raises ServerError (kind ca_file) when the file
    cannot be used; the message names the setting and the path, never the file's content."""
    ca_file = unset_if_blank(ca_file)
    if ca_file is None:
        return ssl.create_default_context()
    try:
        return ssl.create_default_context(cafile=ca_file)
    except FileNotFoundError:
        problem = "the file does not exist"
    except ssl.SSLError:
        problem = "the file is not a certificate"
    except OSError:
        problem = "the file cannot be read"
    raise ServerError(None, "ca_file", f"the ca_file setting cannot be used ({problem}): {ca_file}") from None


_URL_CHARS = re.compile(r"[A-Za-z0-9:/.\[\]#_-]+")  # no @, \\, ?, % or space: nothing two parsers could read two ways
_PAGE_FRAGMENT = re.compile(r"(open\.)?[A-Za-z0-9_-]{1,128}\.[A-Za-z0-9_-]{1,128}")
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin(url):
    """(scheme, host, port) of an http or https address with no user name in it, or None."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port or _DEFAULT_PORTS.get(parts.scheme)
    except ValueError:
        return None
    if parts.scheme not in _DEFAULT_PORTS or not parts.hostname or "@" in parts.netloc:
        return None
    return parts.scheme, parts.hostname.lower(), port


def _is_loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_call_page(server_url, url) -> bool:
    """True when url is a link to the call page of the server at server_url and nothing else: the client opens it in
    the browser and shows it to the user, so a server must not be able to name any other address. A server reached
    on this computer may name itself by another loopback address (127.0.0.1 for localhost), on the same port."""
    if not isinstance(url, str) or not _URL_CHARS.fullmatch(url):
        return False
    ours, theirs = _origin(server_url), _origin(url)
    if ours is None or theirs is None:
        return False
    if ours != theirs and not (theirs[0] == "http" and ours[0] == "http" and ours[2] == theirs[2]
                               and _is_loopback(ours[1]) and _is_loopback(theirs[1])):
        return False
    parts = urllib.parse.urlsplit(url)
    return parts.path == "/call/" and not parts.query and bool(_PAGE_FRAGMENT.fullmatch(parts.fragment))


def _check_server_url(base_url):
    """Raises ServerError (kind server_url) for an address the key must not be sent to: plain http reaches only this
    computer, since on a network the key and every word of the call would travel unprotected."""
    origin = _origin(base_url)
    if origin is None:
        raise ServerError(None, "server_url", "the server_url setting is not an http or https address")
    if origin[0] == "http" and not _is_loopback(origin[1]):
        raise ServerError(None, "server_url", "the server_url setting uses plain http for another computer, which "
                          "would send the key unprotected: use the server's https address (its MVC_PUBLIC_URL)")


class ServerClient:
    def __init__(self, base_url, key, *, ca_file=None, slack_s=15.0, say_timeout_s=100.0):
        _check_server_url(base_url)
        self._base = base_url.rstrip("/")
        self._key = key
        self._has_ca_file = unset_if_blank(ca_file) is not None
        self._slack_s = slack_s
        self._say_timeout_s = say_timeout_s
        # Always a direct connection: proxy settings in the environment would send the key to the proxy.
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=_tls_context(ca_file)), _NoRedirect)

    def create(self, caller, reason, ring_timeout_s, owner_pid=None):
        # The languages and the quiet timeout are the server's configuration, not the agent's to set.
        body = {"caller": caller, "ring_timeout_s": ring_timeout_s}
        if reason is not None:
            body["reason"] = reason
        if owner_pid is not None:
            body["owner_pid"] = owner_pid
        made = self._json("POST", "/v1/calls", self._slack_s, body)
        for name in ("join_url", "open_url"):  # a link to anything but this server's call page is dropped
            if name in made and not is_call_page(self._base, made[name]):
                del made[name]
        return made

    def status(self, call_id, wait_s=0):
        return self._json("GET", f"/v1/calls/{call_id}?wait={wait_s}", wait_s + self._slack_s)

    def say(self, call_id, text, timeout_s=None, language=None):
        """timeout_s, when given, is the request timeout as it is (no slack); otherwise say_timeout_s. language, when
        given, is the language of the text; the server answers 400 for one it cannot speak."""
        timeout = self._say_timeout_s if timeout_s is None else timeout_s
        body = {"text": text, "wait": True}
        if language is not None:
            body["language"] = language
        return self._json("POST", f"/v1/calls/{call_id}/say", timeout, body)

    def listen(self, call_id, after, wait_s, background=False, fresh=False):
        """background: the poll of a background listen, not the agent acting (the server keeps Escape's state). fresh,
        with background: the listen's first poll, which is the agent acting (the server clears Escape's state)."""
        flag = ("&background=1" + ("&fresh=1" if fresh else "")) if background else ""
        return self._json("GET", f"/v1/calls/{call_id}/listen?after={after}&wait={wait_s}{flag}", wait_s + self._slack_s)

    def end(self, call_id, timeout_s=None, reason=None):
        # reason "agent_gone": this client is shutting down because its agent session closed
        path = f"/v1/calls/{call_id}" + (f"?reason={reason}" if reason else "")
        try:
            self._request("DELETE", path, self._slack_s if timeout_s is None else timeout_s)
        except ServerError as e:
            if e.kind != "call_not_found":
                raise

    def heartbeat(self, call_id):
        self._request("POST", f"/v1/calls/{call_id}/heartbeat", self._slack_s)

    def paused(self, call_id):
        """Tells the server the agent was stopped (Escape). Best effort, so on its own short timeout."""
        self._request("POST", f"/v1/calls/{call_id}/paused", PAUSED_TIMEOUT_S)

    def bind(self, call_id, session_id, timeout_s=SESSION_TIMEOUT_S):
        self._request("POST", f"/v1/calls/{call_id}/session", timeout_s, {"session_id": session_id})

    def wake(self, session_id, wait_s):
        return self._json("GET", f"/v1/sessions/{session_id}/wake?wait={wait_s}", wait_s + self._slack_s)

    def escape(self, session_id, timeout_s=SESSION_TIMEOUT_S):
        self._request("POST", f"/v1/sessions/{session_id}/escape", timeout_s)

    def typed(self, session_id, timeout_s=SESSION_TIMEOUT_S):
        self._request("POST", f"/v1/sessions/{session_id}/typed", timeout_s)

    def adopt(self, session_id, owner_pid, timeout_s=SESSION_TIMEOUT_S):
        self._request("POST", f"/v1/sessions/{session_id}/adopt", timeout_s, {"owner_pid": owner_pid})

    def ack(self, call_id, through, timeout_s=ACK_TIMEOUT_S):
        """Tells the server the words up to `through` reached the agent. Best effort, so on a short timeout."""
        self._request("POST", f"/v1/calls/{call_id}/ack", timeout_s, {"through": through})

    def speech(self, call_id, setting, value, timeout_s=SESSION_TIMEOUT_S):
        """Changes one speech choice of the call; the answer holds the three choices now in force."""
        return self._json("POST", f"/v1/calls/{call_id}/speech", timeout_s, {"setting": setting, "value": value})

    def _json(self, method, path, timeout, body=None):
        raw = self._request(method, path, timeout, body)
        try:
            out = json.loads(raw.decode("utf-8"))
        except ValueError:
            out = None
        if not isinstance(out, dict):
            raise ServerError(None, "bad_response", "the server did not answer with a JSON object")
        return out

    def _request(self, method, path, timeout, body=None):
        try:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
            headers = {"Authorization": "Bearer " + self._key, "User-Agent": USER_AGENT, "Accept": "application/json"}
            if data is not None:
                headers["Content-Type"] = "application/json; charset=utf-8"
            req = urllib.request.Request(self._base + path, data=data, headers=headers, method=method)
            with self._opener.open(req, timeout=timeout) as resp:
                return self._read(resp)
        except urllib.error.HTTPError as e:
            try:
                payload = self._read(e)
            except ServerError:
                raise
            except Exception:  # noqa: BLE001 - an unreadable error body still has a status
                payload = b""
            finally:
                e.close()
            raise self._http_error(e.code, payload) from None
        except ServerError:
            raise
        except urllib.error.URLError as e:
            reason = e.reason
            if isinstance(reason, ssl.SSLCertVerificationError):
                raise self._untrusted() from None
            if isinstance(reason, TimeoutError):
                raise ServerError(None, "timeout", "the server did not answer in time") from None
            raise self._unreachable() from None
        except TimeoutError:
            raise ServerError(None, "timeout", "the server did not answer in time") from None
        except http.client.HTTPException as e:
            raise ServerError(None, "bad_response", self._scrub(f"malformed HTTP response: {type(e).__name__}")) from None
        except ssl.SSLCertVerificationError:
            raise self._untrusted() from None
        except OSError:
            raise self._unreachable() from None
        except ValueError:  # a text that cannot be encoded (header, body or host name): never sent; no detail, no key
            raise ServerError(None, "bad_request", "the request could not be built") from None

    @staticmethod
    def _read(resp):
        data = resp.read(MAX_RESPONSE_BYTES + 1)
        if len(data) > MAX_RESPONSE_BYTES:
            raise ServerError(None, "bad_response", "the server response is larger than 1 MiB")
        return data

    def _http_error(self, status, payload):
        kind, message = f"http_{status}", f"the server answered HTTP {status}"
        try:
            err = json.loads(payload.decode("utf-8")).get("error")
            if isinstance(err, dict) and isinstance(err.get("type"), str):
                kind = err["type"]
                if isinstance(err.get("message"), str):
                    message = err["message"]
        except (ValueError, AttributeError):
            pass
        return ServerError(status, self._scrub(kind), self._scrub(message))

    def _unreachable(self):
        # The reason (refused, no route, bad host) adds nothing the agent can act on; the plain sentence does.
        return ServerError(0, "unreachable", f"the voice server is not running at {self._base}")

    def _untrusted(self):
        if self._has_ca_file:
            return ServerError(None, "certificate", f"the certificate of {self._base} is not signed by the root in "
                               "ca_file, or does not name the server's address: check server_url and ca_file")
        return ServerError(None, "certificate", f"the certificate of {self._base} is not trusted: set ca_file to the "
                           "root.crt from the server's setup page")

    def _scrub(self, text):
        return text.replace(self._key, "[redacted]") if self._key else text


class FileKeyClient:
    """A ServerClient whose key comes from the key file, read at the first request that needs it. A file that is
    missing, empty or wrong does not stop the client from starting: every request fails with the file's problem
    (kind key_file) until the file is fixed, and the next request after that works without a restart. A 401 drops the
    cached key, so a key file that was replaced (the server's keys.json was reset) is read again; a certificate error
    drops the client, so a replaced root.crt is read again."""

    def __init__(self, base_url, key_file, **options):
        self._base_url = base_url
        self._key_file = key_file
        self._options = options
        self._client = None

    def _real(self):
        if self._client is None:
            try:
                key = read_key(self._key_file)
            except KeyFileError as e:
                raise ServerError(None, "key_file", str(e)) from None
            self._client = ServerClient(self._base_url, key, **self._options)
        return self._client

    def _call(self, method, *args):
        try:
            return getattr(self._real(), method)(*args)
        except ServerError as e:
            if e.status == 401 or e.kind == "certificate":  # a replaced key file or root.crt: read it again next time
                self._client = None
            raise

    def create(self, caller, reason, ring_timeout_s, owner_pid=None):
        return self._call("create", caller, reason, ring_timeout_s, owner_pid)

    def status(self, call_id, wait_s=0):
        return self._call("status", call_id, wait_s)

    def say(self, call_id, text, timeout_s=None, language=None):
        return self._call("say", call_id, text, timeout_s, language)

    def listen(self, call_id, after, wait_s, background=False, fresh=False):
        return self._call("listen", call_id, after, wait_s, background, fresh)

    def end(self, call_id, timeout_s=None, reason=None):
        return self._call("end", call_id, timeout_s, reason)

    def heartbeat(self, call_id):
        return self._call("heartbeat", call_id)

    def paused(self, call_id):
        return self._call("paused", call_id)

    def bind(self, call_id, session_id, timeout_s=SESSION_TIMEOUT_S):
        return self._call("bind", call_id, session_id, timeout_s)

    def wake(self, session_id, wait_s):
        return self._call("wake", session_id, wait_s)

    def escape(self, session_id, timeout_s=SESSION_TIMEOUT_S):
        return self._call("escape", session_id, timeout_s)

    def typed(self, session_id, timeout_s=SESSION_TIMEOUT_S):
        return self._call("typed", session_id, timeout_s)

    def ack(self, call_id, through, timeout_s=ACK_TIMEOUT_S):
        return self._call("ack", call_id, through, timeout_s)

    def speech(self, call_id, setting, value, timeout_s=SESSION_TIMEOUT_S):
        return self._call("speech", call_id, setting, value, timeout_s)

    def adopt(self, session_id, owner_pid, timeout_s=SESSION_TIMEOUT_S):
        return self._call("adopt", session_id, owner_pid, timeout_s)
