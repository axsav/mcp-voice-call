"""Language rules for the call: which language the agent replies in, and the fixed phrases the server speaks itself.

The voice-id rule and letter-to-language map match the speaking service's (separate container, so a copy).
"""
import re

from mvc_server.echo import words

VOICE_ID = re.compile(r"^([abefhijpz])([fm])_([a-z0-9]+)$")
LETTER_LANGUAGE = {"a": "en", "b": "en", "e": "es", "f": "fr", "h": "hi", "i": "it", "p": "pt", "j": "ja", "z": "zh"}
MIN_SWITCH_WORDS = 3  # a shorter utterance ("OK") is too little to judge the language by

PREVIEW_TEXT = {
    "en": "Hi, this is how I sound on a call.",
    "es": "Hola, así sueno en una llamada.",
    "fr": "Bonjour, voici ma voix pendant un appel.",
    "hi": "नमस्ते, कॉल पर मेरी आवाज़ ऐसी होती है।",
    "it": "Ciao, ecco come suono in una chiamata.",
    "pt": "Olá, é assim que eu soo numa chamada.",
}
ESCAPE_CUE = {
    "en": "Stopped. What should I do instead?",
    "es": "Detenido. ¿Qué debo hacer en su lugar?",
    "fr": "Arrêté. Que dois-je faire à la place ?",
    "hi": "रुक गया। इसके बजाय मुझे क्या करना चाहिए?",
    "it": "Fermato. Cosa devo fare invece?",
    "pt": "Parei. O que devo fazer em vez disso?",
}
QUIET_FAREWELL = {
    "en": "The agent has gone quiet. Ending the call.",
    "es": "El agente se ha quedado en silencio. Termino la llamada.",
    "fr": "L'agent ne répond plus. Je mets fin à l'appel.",
    "hi": "एजेंट चुप हो गया है। कॉल समाप्त कर रहा हूँ।",
    "it": "L'agente è rimasto in silenzio. Termino la chiamata.",
    "pt": "O agente ficou em silêncio. Encerrando a chamada.",
}


def voice_language(voice_id: str) -> str | None:
    m = VOICE_ID.match(voice_id)
    return LETTER_LANGUAGE[m.group(1)] if m else None


def normalise(code: str) -> str:
    """Lower case, without a region: "pt_BR" and "pt-BR" are "pt"."""
    return re.split(r"[-_]", code.strip().lower(), maxsplit=1)[0]


def speakable(listening: tuple[str, ...], available: frozenset[str]) -> tuple[str, ...]:
    """The listening languages the voice side can speak, in listening order; English if none."""
    out = tuple(code for code in map(normalise, listening) if code in available)
    return out or ("en",)


def word_count(text: str) -> int:
    return len(words(text))


def next_reply_language(current: str, text: str, heard: str, speakable: tuple[str, ...]) -> str:
    """Language of the agent's next reply. Short utterances keep `current`; otherwise the language heard,
    or the first speakable one when the heard language cannot be spoken."""
    if word_count(text) < MIN_SWITCH_WORDS:
        return current
    heard = normalise(heard)
    return heard if heard in speakable else speakable[0]
