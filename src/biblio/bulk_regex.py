"""Fill the fields of many books from a pattern (regular expression) applied to their titles or file names.

The groups of the pattern are named after the fields they fill: `(?P<author>...)`, `(?P<title>...)`, `(?P<series>...)`,
`(?P<volume>...)`, `(?P<year>...)`... French names work too (`auteur`, `titre`, `série`, `tome`, `année`, `éditeur`).
"""

import re
from dataclasses import dataclass

from biblio.series import number as volume_number

MAX_PATTERN = 400
MAX_TEXT = 600  # characters of a title or file name looked at: a pathological pattern cannot run long on more

# group name -> the field it fills
ALIASES = {
    "title": "title", "titre": "title",
    "author": "author", "auteur": "author", "auteurs": "author",
    "series": "series", "serie": "series", "série": "series", "saga": "series", "cycle": "series",
    "volume": "series_index", "tome": "series_index", "numero": "series_index", "numéro": "series_index",
    "index": "series_index", "n": "series_index", "series_index": "series_index",
    "year": "year", "annee": "year", "année": "year",
    "publisher": "publisher", "editeur": "publisher", "éditeur": "publisher",
    "isbn": "isbn",
    "language": "language", "langue": "language",
    "category": "category", "categorie": "category", "catégorie": "category", "rayon": "category",
}  # fmt: skip
FIELDS = ("title", "author", "series", "series_index", "year", "publisher", "isbn", "language", "category")
ROMAN = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}

# the messages of `re` are English: the usual mistakes, said in French
HINTS = {
    "unterminated character set": "un crochet [ n'est pas refermé par ]",
    "missing ), unterminated subpattern": "une parenthèse ( n'est pas refermée par )",
    "unbalanced parenthesis": "une parenthèse ) ne correspond à aucune parenthèse ouvrante",
    "nothing to repeat": "un signe * + ou ? ne suit rien (il répète ce qui le précède)",
    "multiple repeat": "deux répétitions de suite (par exemple ++ ou **)",
    "bad escape": "un \\ est suivi d'un caractère inconnu (pour un \\ lui-même, écrivez \\\\)",
    "bad character in group name": "le nom d'un groupe ne doit contenir que des lettres, chiffres ou _",
    "unknown group name": "ce nom de groupe n'existe pas dans le motif",
    "missing group name": "il manque le nom après (?P<",
    "unterminated name": "le nom du groupe n'est pas refermé par >",
    "redefinition of group name": "deux groupes portent le même nom",
    "bad character range": "intervalle de caractères à l'envers (par exemple [z-a])",
}


class PatternError(ValueError):
    """The pattern cannot be used; the message is in French and meant to be shown as is."""


def compile_pattern(pattern: str, ignore_case: bool = True) -> re.Pattern:
    if not pattern.strip():
        raise PatternError("Le motif est vide.")
    if len(pattern) > MAX_PATTERN:
        raise PatternError(f"Le motif est trop long ({MAX_PATTERN} caractères au plus).")
    try:
        rx = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error as exc:
        hint = next((v for k, v in HINTS.items() if k in str(exc.msg)), str(exc.msg))
        where = f" à la position {exc.pos + 1}" if exc.pos is not None else ""
        raise PatternError(f"Motif incorrect{where} : {hint}.") from exc
    if not rx.groupindex:
        raise PatternError("Aucun groupe nommé : entourez ce qu'il faut garder de (?P<auteur>…) ou (?P<titre>…).")
    return rx


def field_of(group: str) -> str | None:
    return ALIASES.get(group.lower())


def unknown_groups(rx: re.Pattern) -> list[str]:
    return [g for g in rx.groupindex if field_of(g) is None]


def roman_to_int(text: str) -> int | None:
    t = text.upper()
    if not t or any(c not in ROMAN for c in t):
        return None
    total = 0
    for i, c in enumerate(t):
        v = ROMAN[c]
        total += -v if i + 1 < len(t) and ROMAN[t[i + 1]] > v else v
    return total if 0 < total < 4000 else None


def clean(value: str) -> str:
    return " ".join(value.replace("_", " ").split()).strip(" -–.,;:")


def convert(field: str, raw: str) -> str | int | None:
    """The value to store for a captured text, or None when it cannot be a value of that field."""
    text = clean(raw) if field not in ("isbn", "series_index", "year") else raw.strip()
    if not text:
        return None
    if field == "series_index":
        if re.fullmatch(r"\d+(?:[.,]\d+)?", text):
            return volume_number(text)
        return roman_to_int(text)
    if field == "year":
        m = re.search(r"(?<!\d)(1\d{3}|20\d{2})(?!\d)", text)
        return int(m.group(1)) if m else None
    if field == "isbn":
        digits = re.sub(r"[^0-9Xx]", "", text)
        return digits.upper() if len(digits) in (10, 13) else None
    if field == "language":
        return text[:2].lower() if len(text) >= 2 else None
    return text


def source_text(source: str, title: str, file_name: str | None, underscores: bool = True) -> str:
    """The text the pattern is applied to: the title, or the name of the book's file (without its extension)."""
    text = (file_name or "") if source == "filename" else title
    if underscores:
        text = text.replace("_", " ")
    return text[:MAX_TEXT]


@dataclass
class Match:
    text: str
    fields: dict  # canonical field -> converted value
    raw: dict  # group name -> captured text, as seen by the user
    span: tuple[int, int]


def apply(rx: re.Pattern, text: str) -> Match | None:
    """The first match of the pattern in the text, with the fields it fills; None when it does not match."""
    m = rx.search(text)
    if not m:
        return None
    fields, raw = {}, {}
    for name in rx.groupindex:
        captured = m.group(name)
        if captured is None:
            continue
        raw[name] = captured
        field = field_of(name)
        if field and (value := convert(field, captured)) is not None:
            fields[field] = value
    return Match(text, fields, raw, m.span())


# ready-made patterns offered in the page: (label, pattern, example)
TEMPLATES = [
    ("Titre - Auteur", r"^(?P<titre>.+?) - (?P<auteur>[^-]+)$", "Terrain de chasse - Patricia Briggs"),
    ("Auteur - Titre", r"^(?P<auteur>[^-]+?) - (?P<titre>.+)$", "Patricia Briggs - Terrain de chasse"),
    ("Nom, Prénom - Titre", r"^(?P<auteur>[^,-]+, [^-]+?) - (?P<titre>.+)$", "Camus, Albert - La Peste"),
    ("Série - Tome 3 - Titre", r"^(?P<serie>.+?) - (?:T|Tome )?(?P<tome>\d+) - (?P<titre>.+)$", "Legende - T01 - L'enfant loup"),
    ("Série 12 - Titre", r"^(?P<serie>.+?)[ ._-]+(?:T|Tome )?(?P<tome>\d{1,3})[ ._-]+(?P<titre>.+)$", "Perry Rhodan 160 - Le Monde"),
    ("Titre (année)", r"^(?P<titre>.+?) \((?P<annee>\d{4})\)$", "Dune (1970)"),
    ("Titre - Auteur - année", r"^(?P<titre>.+?) - (?P<auteur>.+?) - (?P<annee>\d{4})$", "Dune - Frank Herbert - 1970"),
]  # fmt: skip
