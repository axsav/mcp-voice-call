"""Deterministic Serbian Cyrillic to Latin: not a model, one letter for one letter plus three digraphs."""

_UPPER = {
    "А": "A", "Б": "B", "В": "V", "Г": "G", "Д": "D", "Ђ": "Đ", "Е": "E", "Ж": "Ž", "З": "Z",
    "И": "I", "Ј": "J", "К": "K", "Л": "L", "Љ": "Lj", "М": "M", "Н": "N", "Њ": "Nj", "О": "O",
    "П": "P", "Р": "R", "С": "S", "Т": "T", "Ћ": "Ć", "У": "U", "Ф": "F", "Х": "H", "Ц": "C",
    "Ч": "Č", "Џ": "Dž", "Ш": "Š",
}
_MAP = {**_UPPER, **{k.lower(): v.lower() for k, v in _UPPER.items()}}


def to_latin(text: str) -> str:
    return "".join(_MAP.get(ch, ch) for ch in text)
