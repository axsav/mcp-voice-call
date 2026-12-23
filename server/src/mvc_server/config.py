"""Server settings: defaults from the spec, overridable from MVC_* environment variables."""
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, fields
from urllib.parse import urlsplit

from mvc_server.choices import BEAMS, SPEEDS
from mvc_server.languages import VOICE_ID

END_SILENCE_RANGE_MS = (500, 2000)
ECHO_GUARD_RANGE_MS = (0, 1000)
RING_TIMEOUT_RANGE_S = (1, 300)
STT_TIMEOUT_RANGE_S = (5, 300)
STT_MODELS = ("base", "small", "medium", "large-v3-turbo", "large-v3")  # the names the stt service knows
WHISPER_LANGUAGES = (
    "en", "zh", "de", "es", "ru", "ko", "fr", "ja", "pt", "tr", "pl", "ca", "nl", "ar", "sv", "it", "id", "hi", "fi",
    "vi", "he", "uk", "el", "ms", "cs", "ro", "da", "hu", "ta", "no", "th", "ur", "hr", "bg", "lt", "la", "mi", "ml",
    "cy", "sk", "te", "fa", "lv", "bn", "sr", "az", "sl", "kn", "et", "mk", "br", "eu", "is", "hy", "ne", "mn", "bs",
    "kk", "sq", "sw", "gl", "mr", "pa", "si", "km", "sn", "yo", "so", "af", "oc", "ka", "be", "tg", "sd", "gu", "am",
    "yi", "lo", "uz", "fo", "ht", "ps", "tk", "nn", "mt", "sa", "lb", "my", "bo", "tl", "mg", "as", "tt", "haw", "ln",
    "ha", "ba", "jw", "su", "yue",
)  # the codes Whisper large-v3 accepts as a language hint
MAX_PROMPT_CHARS = 300  # the glossary is the listening service's prompt: Settings and the stt service both use this

LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")
_PUBLIC_URL_FORM = "MVC_PUBLIC_URL must be https://HOST:PORT, such as https://192.168.1.50:8443"

_HOST_CHARS = re.compile(r"[A-Za-z0-9.-]+")  # what Caddy receives raw: no IPv6 literal, no space, no markup

_KINDS = {int: "an integer", float: "a number", tuple: "a comma separated list"}


def _var(field: str) -> str:
    """The environment variable that sets a field."""
    return "MVC_" + field.upper()


def _within(field: str, value, bounds: tuple) -> None:
    lo, hi = bounds
    if not lo <= value <= hi:
        raise ValueError(f"{_var(field)} must be within {lo}..{hi}, got {value}")


def split_bind(bind: str) -> tuple[str, int]:
    """MVC_BIND as (host, port); an IPv6 host keeps its brackets."""
    host, sep, port = bind.rpartition(":")
    if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError(f"{_var('bind')} must be host:port, such as 127.0.0.1:8765")
    return host, int(port)


def parse_public_url(url: str) -> tuple[str, str, int]:
    """MVC_PUBLIC_URL as (origin, host, port): the origin is https://host:port with the host in lower case; for port
    443 it is https://host, as browsers send it. Only that exact form is taken: no other scheme, port-less address,
    path, user name, query, fragment, IPv6 literal or character outside letters, digits, dot and hyphen in the host."""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise ValueError(_PUBLIC_URL_FORM) from None
    if (parts.scheme != "https" or not host or port is None or not _HOST_CHARS.fullmatch(host) or parts.path or parts.query or parts.fragment
            or parts.username is not None or parts.password is not None or "@" in parts.netloc):
        raise ValueError(_PUBLIC_URL_FORM)
    if any(c.isspace() for c in url):
        raise ValueError(_PUBLIC_URL_FORM)
    return (f"https://{host}" if port == 443 else f"https://{host}:{port}"), host, port


@dataclass(frozen=True)
class Settings:
    bind: str = "127.0.0.1:8765"
    listen_languages: tuple = ("en",)
    voice: str = "af_heart"
    stt_model: str = "large-v3"
    glossary: str = ""
    speaking_speed: str = "normal"  # the call page can change it during a call
    listening: str = "accurate"  # likewise: fast or accurate
    end_silence_ms: int = 900
    min_speech_ms: int = 250  # speech must add up to this to open a turn
    speech_gap_ms: int = 160  # a pause up to this long inside a word does not start that count again
    pre_roll_ms: int = 200
    tail_ms: int = 200
    max_utterance_s: int = 60
    echo_guard_ms: int = 300  # a transcript this long after the agent stops still counts as over its speech (and may be its echo)
    vad_threshold: float = 0.5
    max_live_calls: int = 1
    max_call_s: int = 1800
    ring_timeout_default_s: int = 120
    ring_timeout_max_s: int = 300
    quiet_timeout_default_s: int = 120
    quiet_timeout_max_s: int = 300
    heartbeat_timeout_s: float = 15.0  # the agent's client beats every 5 s; this long without one ends the call
    say_max_chars: int = 1000
    say_per_minute: int = 20
    listen_wait_max_s: int = 30
    heard_keep: int = 20
    phone_away_s: int = 60
    phone_silence_s: float = 5.0  # an active call's page that sends nothing this long is treated as gone
    stt_timeout_s: int = 15  # how long one listening request may take; a CPU needs more than a GPU
    stt_url: str = "http://stt:9200"
    tts_url: str = "http://tts:9300"
    data_dir: str = "/data"  # the key store (keys.json) and the key file for the client (client.key)
    public_url: str = ""  # https://HOST:PORT, where phones and other computers on the network reach the server; empty: local only
    network_port: int = 8443  # the port the proxy publishes on the network; the public URL's port must equal it
    cert_port: int = 8080  # the port the root certificate is downloaded from (plain HTTP)
    caddy_url: str = "http://caddy:80"  # the proxy's address on the compose network, read by the setup page

    def __post_init__(self) -> None:
        """Refuse what every request would refuse later. Errors name the variable, never the glossary's text."""
        _within("end_silence_ms", self.end_silence_ms, END_SILENCE_RANGE_MS)
        _within("echo_guard_ms", self.echo_guard_ms, ECHO_GUARD_RANGE_MS)
        _within("stt_timeout_s", self.stt_timeout_s, STT_TIMEOUT_RANGE_S)
        _within("ring_timeout_default_s", self.ring_timeout_default_s, (1, self.ring_timeout_max_s))
        _within("quiet_timeout_default_s", self.quiet_timeout_default_s, (1, self.quiet_timeout_max_s))
        for name in ("min_speech_ms", "speech_gap_ms"):
            if getattr(self, name) < 0:
                raise ValueError(f"{_var(name)} must not be negative, got {getattr(self, name)}")
        for name in ("phone_silence_s", "heartbeat_timeout_s"):
            if not getattr(self, name) > 0:
                raise ValueError(f"{_var(name)} must be over 0, got {getattr(self, name)}")
        if self.max_live_calls < 1:
            raise ValueError(f"{_var('max_live_calls')} must be at least 1, got {self.max_live_calls}")
        if not self.listen_languages or not all(self.listen_languages):
            raise ValueError(f"{_var('listen_languages')} must list at least one language code")
        if any(code not in WHISPER_LANGUAGES for code in self.listen_languages):
            raise ValueError(f"{_var('listen_languages')} holds a code Whisper does not know; use codes such as en, sr, de")
        if self.stt_model not in STT_MODELS:
            raise ValueError(f"{_var('stt_model')} must be one of {', '.join(STT_MODELS)}")
        if self.speaking_speed not in SPEEDS:
            raise ValueError(f"{_var('speaking_speed')} must be one of {', '.join(SPEEDS)}")
        if self.listening not in BEAMS:
            raise ValueError(f"{_var('listening')} must be one of {', '.join(BEAMS)}")
        if not VOICE_ID.match(self.voice):
            raise ValueError(f"{_var('voice')} must be a Kokoro voice id such as af_heart or if_sara, got {self.voice!r}")
        bind_host, _ = split_bind(self.bind)
        if self.public_url:
            _, _, public_port = parse_public_url(self.public_url)
            if bind_host not in LOOPBACK_HOSTS:
                raise ValueError(f"{_var('bind')} must stay on loopback (127.0.0.1, localhost or [::1]) when "
                                 f"{_var('public_url')} is set")
            if public_port != self.network_port:
                raise ValueError(f"{_var('public_url')}'s port must equal {_var('network_port')} ({self.network_port})")
        if len(self.glossary) > MAX_PROMPT_CHARS:
            raise ValueError(f"{_var('glossary')} is {len(self.glossary)} characters; the listening service takes "
                             f"at most {MAX_PROMPT_CHARS}")

    @staticmethod
    def from_env(env: Mapping[str, str] = os.environ) -> "Settings":
        """Read MVC_<FIELD NAME IN UPPER CASE>; unset variables keep the default. Errors name the variable."""
        values = {}
        for f in fields(Settings):
            raw = env.get(_var(f.name))
            if raw is None:
                continue
            try:
                if f.type is tuple:
                    values[f.name] = tuple(part.strip() for part in raw.split(",") if part.strip())
                else:
                    values[f.name] = f.type(raw)
            except ValueError:
                raise ValueError(f"{_var(f.name)} must be {_KINDS.get(f.type, 'valid')}") from None
        return Settings(**values)
