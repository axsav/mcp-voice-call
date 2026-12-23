"""The voices the speaking service offers: read once, then asked for by language."""
import logging

from mvc_server.config import Settings
from mvc_server.languages import voice_language
from mvc_server.speech import Tts

log = logging.getLogger(__name__)

_VOICE_FIELDS = ("id", "name", "language", "gender", "accent")
_FALLBACK_VOICE = "af_heart"


class VoiceCatalog:
    """GET /voices of the speaking service. Until it has been read, only English is available."""

    def __init__(self, tts: Tts, settings: Settings):
        self._tts = tts
        self._settings = settings
        self._defaults: dict[str, str] | None = None
        self._voices: list[dict] = []

    async def load(self) -> None:
        """Read the list once; a failure keeps nothing, and the next call tries again."""
        if self._defaults is not None:
            return
        try:
            body = await self._tts.voices()
        except Exception as e:  # noqa: BLE001 - a call still works, in English, without the list
            log.warning("voice list unavailable: %s", type(e).__name__)
            return
        defaults = body.get("defaults") if isinstance(body, dict) else None
        listed = body.get("voices") if isinstance(body, dict) else None
        if not isinstance(defaults, dict) or not isinstance(listed, list):
            log.warning("voice list unavailable: unexpected shape")
            return
        self._voices = [{k: v[k] for k in _VOICE_FIELDS if isinstance(v.get(k), str)}
                        for v in listed if isinstance(v, dict) and isinstance(v.get("id"), str)]
        self._defaults = {k: v for k, v in defaults.items() if isinstance(k, str) and isinstance(v, str)}

    def available(self) -> frozenset[str]:
        if self._defaults is None:
            return frozenset({"en"})
        return frozenset(self._defaults)

    def defaults(self) -> dict[str, str]:
        if self._defaults is None:
            voice = self._settings.voice
            return {"en": voice if voice_language(voice) == "en" else _FALLBACK_VOICE}
        return dict(self._defaults)

    def offered(self, languages: tuple) -> list[dict]:
        """The voices of these languages, in the service's order."""
        return [dict(v) for v in self._voices if v.get("language", voice_language(v["id"])) in languages]
