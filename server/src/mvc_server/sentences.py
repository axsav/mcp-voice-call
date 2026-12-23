"""Sentence splitter for speech synthesis: each sentence is synthesised and streamed on its own."""
import re

MAX_PIECE = 200

_BOUNDARY = re.compile(r"(?<=[.!?])\s+|(?<=\u0964)\s*")  # whitespace after . ! ? or the Hindi danda (which needs none); "3.5" stays whole


def split_sentences(text: str) -> list[str]:
    """Split at whitespace that follows . ! or ?; pieces over 200 chars are split at the last space before 200.

    A piece with no space in its first 200 chars is cut hard at 200. A piece with no letter or digit in it (a lone
    "..." or "-") is left out: it has nothing to speak, and the speaking server's empty answer for it would count
    as a failure of the whole say.
    """
    out = []
    for piece in _BOUNDARY.split(text.strip()):
        piece = piece.strip()
        while len(piece) > MAX_PIECE:
            cut = piece.rfind(" ", 0, MAX_PIECE + 1)
            if cut <= 0:
                cut = MAX_PIECE
            out.append(piece[:cut].rstrip())
            piece = piece[cut:].lstrip()
        if piece:
            out.append(piece)
    return [p for p in out if any(ch.isalnum() for ch in p)]
