"""Find and replace across every paragraph of a translation project, the original or a translated version.

The search runs on the text as the page shows it (entities read, <i> and <b> left out, <br/> a line break) and each
match is mapped back to the stored markup: a replacement keeps the italic and bold around it, and a tag inside the
matched span is kept after the new text. Typography never stands in the way: any space finds a no-break or a narrow
no-break space, a straight apostrophe the curly one; accents and case can be ignored too.
"""

import html
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass

from biblio import translate
from biblio.translate import LETTER, TranslateError

MAX_HITS = 5000  # sent back to the page; the total is counted beyond
AROUND = 60  # characters of context shown on each side of a match
TOKEN = re.compile(r"<[^>]*>|&(?:#\d+|#x[0-9a-fA-F]+|[A-Za-z]\w*);|.", re.DOTALL)
BR = re.compile(r"<br\s*/?>")
SPACES = str.maketrans({"\u00a0": " ", "\u202f": " ", "\u2009": " ", "’": "'", "‘": "'"})
TEMPLATE = re.compile(r"\\(?:g<(\w+)>|(\d{1,2})|(.))", re.DOTALL)
ESCAPES = {"n": "\n", "t": "\t", "\\": "\\"}


class Stale(TranslateError):
    """A match to replace is no longer there: the text changed since it was found."""


@dataclass(frozen=True)
class Query:
    text: str
    regex: bool = False
    case: bool = False  # True: the case must match
    word: bool = False  # whole words only
    accents: bool = False  # True: "eleve" finds "élève"


def fold(text: str, accents: bool) -> str:
    """The text as it is searched: one character for one (so positions stay those of the text shown)."""
    text = text.translate(SPACES)
    if accents:
        text = "".join(unicodedata.normalize("NFD", c)[0] for c in text)
    return text


def pattern(q: Query) -> re.Pattern:
    if not q.text:
        raise TranslateError("Rien à chercher.")
    body = fold(q.text, q.accents)
    if not q.regex:
        body = re.escape(body).replace(r"\ ", " ")
    if q.word:
        body = rf"(?<![{LETTER}])(?:{body})(?![{LETTER}])"
    try:
        return re.compile(body, 0 if q.case else re.IGNORECASE)
    except re.error as exc:
        raise TranslateError(f"Expression régulière incorrecte : {exc}") from exc


def text_map(stored: str) -> tuple[str, list[int], list[int]]:
    """The text shown, and for each of its characters where it starts and ends in the stored markup."""
    plain, starts, ends = [], [], []
    for m in TOKEN.finditer(stored):
        tok = m.group()
        if tok.startswith("<") and len(tok) > 1:
            if not BR.fullmatch(tok):
                continue
            piece = "\n"
        elif tok.startswith("&") and len(tok) > 1:
            piece = html.unescape(tok)
        else:
            piece = tok
        for ch in piece:
            plain.append(ch)
            starts.append(m.start())
            ends.append(m.end())
    return "".join(plain), starts, ends


def matches(stored: str, q: Query) -> list[tuple[str, int, int, re.Match]]:
    """(text shown, start, end, match) of every non-empty match of a stored paragraph."""
    plain, _, _ = text_map(stored)
    return [(plain, m.start(), m.end(), m) for m in pattern(q).finditer(fold(plain, q.accents)) if m.end() > m.start()]


def expand(template: str, m: re.Match, plain: str) -> str:
    """The replacement for one match: \\1 or \\g<name> give the original's own text (accents and all)."""

    def group(t: re.Match) -> str:
        name, number, other = t.groups()
        if other is not None:
            return ESCAPES.get(other, "\\" + other)
        key = int(number) if number else int(name) if name.isdigit() else name
        try:
            s, e = m.span(key)
        except IndexError as exc:
            raise TranslateError(f"Groupe inconnu dans le remplacement : {t.group()}") from exc
        return plain[s:e] if s >= 0 else ""

    return TEMPLATE.sub(group, template)


def markup(text: str) -> str:
    """Typed text as stored: escaped, a line break as <br/>."""
    return html.escape(text, quote=False).replace("\n", "<br/>")


EMPTY_TAGS = re.compile(r"<([ib])></\1>")


def replaced(stored: str, q: Query, template: str, keep: Callable[[int], bool] | None = None) -> tuple[str, int]:
    """The stored paragraph with its matches replaced (those whose start `keep` accepts), and how many were."""
    plain, starts, ends = text_map(stored)
    found = [x for x in matches(stored, q) if keep is None or keep(x[1])]
    out = stored
    for _, s, e, m in reversed(found):  # from the end: the positions before stay right
        a, b = starts[s], ends[e - 1]
        new = expand(template, m, plain) if q.regex else template
        tags = "".join(t for t in re.findall(r"<[^>]*>", stored[a:b]) if not BR.fullmatch(t))
        out = out[:a] + markup(new) + tags + out[b:]
    if found:
        out = EMPTY_TAGS.sub("", translate.balanced(out))
    return out, len(found)


# ----------------------------------------------------------------------------------------------- a whole project
Spot = tuple[int, int, int]  # part, paragraph, start of the match in the text shown


def search(
    name: str, variant: str, q: Query, side: str = "fr", template: str | None = None, parts: set[int] | None = None
) -> dict:
    """Every match in the original ("en") or a version ("fr"), part by part, with its context; with a replacement,
    what each match would become (shown before anything is changed)."""
    pattern(q)  # a bad query is refused before the book is read
    book = translate.load_book(name)
    data = translate.load_variant(name, variant) if side == "fr" else None
    hits, total, where = [], 0, set()
    for n, part in enumerate(book["parts"], 1):
        if parts and n not in parts:
            continue
        if data is None:
            texts = translate.sendable(part)
        else:
            got = data["parts"].get(str(n))
            texts = got["paragraphs"] if got else []
        for k, stored in enumerate(texts, 1):
            for plain, s, e, m in matches(translate.line_breaks(stored), q) if stored else []:
                total += 1
                where.add((n, k))
                if len(hits) >= MAX_HITS:
                    continue
                hit = {
                    "part": n,
                    "paragraph": k,
                    "start": s,
                    "end": e,
                    "before": plain[max(0, s - AROUND) : s],
                    "match": plain[s:e],
                    "after": plain[e : e + AROUND],
                }
                if template is not None:
                    hit["replaced"] = expand(template, m, plain) if q.regex else template
                hits.append(hit)
    return {
        "hits": hits,
        "total": total,
        "paragraphs": len(where),
        "parts": len({n for n, _ in where}),
    }


def replace(
    name: str,
    variant: str,
    q: Query,
    template: str,
    only: set[Spot] | None = None,
    skip: set[Spot] = frozenset(),
    parts: set[int] | None = None,
) -> dict:
    """Replace in a version the matches chosen (`only`), or all of them but those skipped. Each paragraph changed is
    checked again (the points acknowledged are not raised again). `undo` gives back the texts as they were."""
    pattern(q)
    book = translate.load_book(name)
    data = translate.load_variant(name, variant)
    glossary = translate.load_glossary(translate.default_glossary(name))
    undo, count = [], 0
    for key, got in data["parts"].items():
        n = int(key)
        if (parts and n not in parts) or not 1 <= n <= len(book["parts"]):
            continue
        changed = set()
        for k, stored in enumerate(got["paragraphs"], 1):
            if not stored:
                continue

            def keep(s: int, n: int = n, k: int = k) -> bool:
                return (n, k, s) in only if only is not None else (n, k, s) not in skip

            new, done = replaced(translate.line_breaks(stored), q, template, keep)
            if not done:
                continue
            undo.append({"part": n, "paragraph": k, "text": stored})
            got["paragraphs"][k - 1] = new if translate.plain(new) else ""
            changed.add(k)
            count += done
        if changed:
            got["issues"] = translate.recheck(translate.sendable(book["parts"][n - 1]), got, changed, glossary)
    if only is not None and count < len(only):
        raise Stale("Le texte a changé depuis la recherche : relancez-la.")
    if count:
        translate.write_json(translate.project_dir(name) / f"{variant}.json", data)
    return {"replaced": count, "paragraphs": len(undo), "parts": len({u["part"] for u in undo}), "undo": undo}


def restore(name: str, variant: str, texts: list[dict]) -> int:
    """Put back paragraphs as they were before a replacement (`undo` of `replace`)."""
    book = translate.load_book(name)
    data = translate.load_variant(name, variant)
    glossary = translate.load_glossary(translate.default_glossary(name))
    changed: dict[int, set[int]] = {}
    for t in texts:
        n, k = t["part"], t["paragraph"]
        got = data["parts"].get(str(n))
        if not got or not 1 <= k <= len(got["paragraphs"]):
            continue
        got["paragraphs"][k - 1] = t["text"]
        changed.setdefault(n, set()).add(k)
    for n, ks in changed.items():
        got = data["parts"][str(n)]
        got["issues"] = translate.recheck(translate.sendable(book["parts"][n - 1]), got, ks, glossary)
    done = sum(len(ks) for ks in changed.values())
    if done:
        translate.write_json(translate.project_dir(name) / f"{variant}.json", data)
    return done
