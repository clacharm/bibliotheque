"""Spell detection and text editing for French EPUBs (never touches the original: the corrected book is a new file).

Scanned books converted by OCR keep misread words ("rnilitaire", "Ie", "d'une" read as "cl'une", "l 'homme"...).
`analyze` lists the suspect words of a book with ranked suggestions and context; the editing functions rewrite
text nodes only, so tags and attributes are never touched.

How a word becomes a suspect:
  - it is absent from the French frequency list (pyspellchecker, offline) and from the user's own dictionary;
  - the book's own vocabulary decides the rest: a capitalised word that keeps coming back is a proper name, a word
    repeated many times is the book's vocabulary, a word met once or twice is probably a misreading;
  - suggestions are dictionary words reached by known OCR confusions (rn/m, cl/d, l/I/1, 0/o, vv/w, ii/u, missing
    accents...) or by one edit, ranked by frequency, with a bonus when the book itself uses the word.
Two more kinds of suspects span several tokens: a word cut in two ("mili taire", "gratte- ciel") and a space before an
apostrophe ("l 'homme", "Il 'y").
"""

import html
import itertools
import math
import re
import unicodedata
import zipfile
from bisect import bisect_right
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path

from biblio import epubfix

ANALYSIS_VERSION = 1
APOSTROPHES = "'’ʼ"
ALPHABET = "abcdefghijklmnopqrstuvwxyzàâäçéèêëîïôöùûüÿœæ"
WORD = re.compile(r"[^\W_]+(?:['’ʼ\-‐‑][^\W_]+)*")
ATOM = re.compile(r"[^\W_]+")
SPACED_APOSTROPHE = re.compile(r"(?<![^\W_'’])([^\W\d_]+)([  ]+)(['’])(?=[^\W\d_])")
CAPITAL_I_ELISION = re.compile(r"(?<![^\W_'’-])([I1|])(?=['’][^\W\d_])")
SPLIT_HYPHEN = re.compile(r"(?<=[^\W\d_])-\s+(?=[a-zàâçéèêëîïôùûü])")
SENTENCE_START = set('.!?…:;»«"“”—–-([')
ELISIONS = {
    "l", "d", "j", "m", "t", "s", "c", "n", "qu", "jusqu", "lorsqu", "puisqu", "quoiqu", "presqu", "quelqu",
    "aujourd", "entr", "prud", "grand",
}  # fmt: skip
SUBJECTS = {"il", "elle", "on", "ils", "elles", "je", "tu", "nous", "vous", "ce", "qui"}
# Tokens that are in the frequency list but are mostly OCR debris or abbreviations in a novel.
NOT_WORDS = {
    "cl", "dl", "ml", "ri", "ut", "cc", "bd", "cg", "ct", "dg", "dm", "dt", "hg", "hl", "px", "if", "do", "no", "er",
    "us", "ha", "x", "h", "dé", "mû", "ès", "nô", "çà", "ii", "vv",
}  # fmt: skip
# Confusions of the character recognition, in both directions, on lower-case text ("I" is read as "i" here).
# Cost 1: typical (rn/m, cl/d, l/I/1...); cost 2: occasional, only trusted when nothing else fits.
OCR_PAIRS = (
    ("rn", "m", 1), ("m", "rn", 1), ("cl", "d", 1), ("d", "cl", 1), ("vv", "w", 1), ("w", "vv", 1), ("ii", "u", 1),
    ("u", "ii", 1), ("ri", "n", 1), ("n", "ri", 1), ("li", "h", 1), ("h", "li", 1), ("l", "i", 1), ("i", "l", 1),
    ("1", "l", 1), ("1", "i", 1), ("0", "o", 1), ("5", "s", 1), ("ï", "i", 1), ("i", "ï", 1), ("c", "e", 2),
    ("e", "c", 2), ("u", "n", 2), ("n", "u", 2), ("t", "l", 2), ("l", "t", 2), ("f", "t", 2), ("t", "f", 2),
    ("o", "a", 2), ("a", "o", 2), ("e", "o", 2), ("o", "e", 2), ("o", "0", 2),
)  # fmt: skip
ORDINAL = re.compile(
    r"(?!0[^\d])\d+(?:er|re|ère|e|ème|è|es|ès|nd|nde|d|s|h|min|km|cm|mm|kg|g|m|ms|hz|ko|mo|go|to|%|°)?", re.IGNORECASE
)
ROMAN = re.compile(r"[IVXLCDM]{2,}(?:e|ème|re)?|[IVXLCDM]+er")
BOOK_VOCABULARY = 6  # an unknown word seen this often is the book's own vocabulary
STRONG = 300  # dictionary frequency from which an OCR/accent candidate is trusted on a word repeated in the book

BLOCK_TAGS = frozenset(
    {
        "p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "ul", "ol", "dl", "dt", "dd", "blockquote", "td", "th",
        "tr", "table", "section", "article", "aside", "header", "footer", "body", "br", "hr", "pre", "figure",
        "figcaption", "caption", "nav", "center", "address",
    }
)  # fmt: skip
SKIPPED_TAGS = frozenset({"script", "style", "title"})
TAGS = re.compile(r"<!--.*?-->|<!\[CDATA\[.*?\]\]>|<[!?][^>]*>|<[^>]+>", re.DOTALL)
TAG_NAME = re.compile(r"<(/?)\s*([A-Za-z][\w:-]*)")


# ----------------------------------------------------------------------------------------------- reading the markup
@dataclass
class Node:
    """A text node: where it sits in the raw markup and its text with entities decoded."""

    start: int
    end: int
    text: str


@dataclass
class Paragraph:
    """Consecutive text nodes between two block boundaries (inline tags such as <i> do not break it)."""

    index: int
    nodes: list[Node] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "".join(n.text for n in self.nodes)


def parse_paragraphs(raw: str) -> list[Paragraph]:
    prefix, body, _ = epubfix.body_of(raw)
    base = len(prefix)
    paragraphs: list[Paragraph] = []
    current: list[Node] = []
    skipping: str | None = None
    pos = 0

    def close() -> None:
        nonlocal current
        if any(n.text.strip() for n in current):
            paragraphs.append(Paragraph(len(paragraphs), current))
        current = []

    def add_text(end: int) -> None:
        if end > pos and skipping is None:
            current.append(Node(base + pos, base + end, html.unescape(body[pos:end])))

    for m in TAGS.finditer(body):
        add_text(m.start())
        pos = m.end()
        tag = TAG_NAME.match(m.group())
        if not tag:
            continue
        closing, name = tag.group(1) == "/", tag.group(2).lower()
        if name in SKIPPED_TAGS:
            skipping = None if closing else (None if m.group().endswith("/>") else name)
        if name in BLOCK_TAGS:
            close()
    add_text(len(body))
    close()
    return paragraphs


def read_documents(path: Path) -> list[tuple[str, str]]:
    """(name, markup) of the content documents in reading order; a document that is not UTF-8 is left out."""
    out = []
    with zipfile.ZipFile(path) as z:
        _, docs = epubfix.spine_documents(z)
        for name in docs:
            try:
                out.append((name, z.read(name).decode("utf-8")))
            except (KeyError, UnicodeDecodeError):
                continue
    return out


# ----------------------------------------------------------------------------------------------- words
@dataclass
class Atom:
    start: int
    end: int
    word: str
    sep: str  # the character right after it when it is joined to the next part ("l'" -> "'"), else ""


def atoms(text: str) -> Iterator[Atom]:
    """Words of a text, compounds split at apostrophes and hyphens ("l’homme" -> "l", "homme")."""
    for m in WORD.finditer(text):
        token = m.group()
        for part in ATOM.finditer(token):
            sep = token[part.end()] if part.end() < len(token) else ""
            yield Atom(m.start() + part.start(), m.start() + part.end(), part.group(), sep)


def significant(text: str) -> Iterator[Atom]:
    """Atoms worth checking: not a single letter, not an elided article or pronoun ("l'", "qu'", "aujourd'")."""
    for a in atoms(text):
        if len(a.word) > 1 and not (a.sep and a.sep in APOSTROPHES and a.word.lower() in ELISIONS):
            yield a


def strip_accents(word: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", word) if not unicodedata.combining(c))


def match_case(model: str, word: str) -> str:
    if len(model) > 1 and model.isupper():
        return word.upper()
    if model[:1].isupper():
        return word[:1].upper() + word[1:]
    return word


def edits1(word: str) -> Iterator[str]:
    """Every string one deletion, swap, replacement or insertion away."""
    for i in range(len(word) + 1):
        left, right = word[:i], word[i:]
        if right:
            yield left + right[1:]
            if len(right) > 1:
                yield left + right[1] + right[0] + right[2:]
            for c in ALPHABET:
                yield left + c + right[1:]
        for c in ALPHABET:
            yield left + c + right


def ocr_variants(word: str, budget: int = 3) -> dict[str, int]:
    """Words reachable by OCR confusions -> total cost (see OCR_PAIRS), up to the budget."""
    seen = {word: 0}
    frontier = [word]
    while frontier:
        nxt = []
        for w in frontier:
            for a, b, cost in OCR_PAIRS:
                if seen[w] + cost > budget:
                    continue
                at = w.find(a)
                while at != -1:
                    v = w[:at] + b + w[at + len(a) :]
                    if v not in seen or seen[w] + cost < seen[v]:
                        if v not in seen:
                            nxt.append(v)
                        seen[v] = seen[w] + cost
                    at = w.find(a, at + 1)
        frontier = nxt
    del seen[word]
    return seen


class Dictionary:
    """French word frequencies (offline list shipped with pyspellchecker) plus an accent-less index."""

    def __init__(self, freq: dict[str, int]):
        self.freq = {w: f for w, f in freq.items() if w not in NOT_WORDS and w.isalpha()}
        for letter in ELISIONS:  # "d" in "d'abord" is a word here: "cl'abord" must lead to it
            self.freq.setdefault(letter, 600)
        self.plain: dict[str, list[str]] = {}
        for w in self.freq:
            self.plain.setdefault(strip_accents(w), []).append(w)

    def known(self, word: str) -> bool:
        return word in self.freq

    def with_accents(self, word: str) -> list[str]:
        return [w for w in self.plain.get(strip_accents(word), []) if w != word]


@lru_cache(maxsize=1)
def french() -> Dictionary:
    from spellchecker import SpellChecker

    return Dictionary(SpellChecker(language="fr").word_frequency.dictionary)


def suggest(word: str, dic: Dictionary, book: Counter, limit: int = 6) -> list[dict]:
    """Ranked corrections for an unknown lower-case word: [{"word", "why"}]."""
    found: dict[str, tuple[float, str]] = {}

    def offer(candidate: str, why: str, bonus: float) -> None:
        freq = dic.freq.get(candidate)
        if freq is None or candidate == word:
            return
        score = math.log10(freq + 1) + bonus + (3 if book.get(candidate, 0) >= 2 else 0)
        score += 5 if len(word) <= 3 and candidate in ELISIONS else 0  # "cl'abord" -> "d'abord"
        if candidate not in found or score > found[candidate][0]:
            found[candidate] = (score, why)

    for c in dic.with_accents(word):
        offer(c, "accent", 4)
    variants = ocr_variants(word)
    for v, cost in variants.items():
        offer(v, "ocr", 4.5 - cost)
        for c in dic.with_accents(v):  # a confusion and a missing accent together
            offer(c, "ocr", 3.5 - cost)
    for e in edits1(word):
        offer(e, "edit", 0)
    if not found:  # two steps in an OCR-like way: one confusion, then one slip
        for v, cost in variants.items():
            if cost == 1:
                for e in edits1(v):
                    offer(e, "ocr", 0.5)
    ranked = sorted(found.items(), key=lambda kv: -kv[1][0])[:limit]
    return [{"word": w, "why": why} for w, (_, why) in ranked]


# ----------------------------------------------------------------------------------------------- finding spans
def surface_regex(surfaces: Iterable[str]) -> re.Pattern | None:
    """One pattern for several surfaces (spaces inside match any whitespace; whole words only)."""
    alts = []
    for s in sorted(set(surfaces), key=lambda s: (-len(s), s)):
        if not s.strip():
            continue
        body = r"\s+".join(re.escape(part) for part in s.split())
        tail = r"(?![^\W_])" if s[-1].isalnum() else ""
        alts.append(body + tail)
    return re.compile(r"(?<![^\W_])(?:" + "|".join(alts) + ")") if alts else None


def normalize_surface(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def find_spans(text: str, surfaces: Iterable[str]) -> list[tuple[int, int, str]]:
    """(start, end, surface) of every whole-word occurrence of the surfaces."""
    pattern = surface_regex(surfaces)
    if pattern is None:
        return []
    return [(m.start(), m.end(), normalize_surface(m.group())) for m in pattern.finditer(text)]


def snippet(text: str, start: int, end: int, width: int = 70) -> dict:
    """Words around a span, on one line: {"before", "word", "after"}."""

    def clean(s: str) -> str:
        return re.sub(r"\s+", " ", s)

    before, after = clean(text[max(0, start - width) : start]), clean(text[end : end + width])
    if start > width:
        before = "…" + before.split(" ", 1)[-1] if " " in before else before
    if len(text) - end > width:
        after = after.rsplit(" ", 1)[0] + "…" if " " in after else after
    return {"before": before, "word": clean(text[start:end]), "after": after}


# ----------------------------------------------------------------------------------------------- analysis
def ignorable(word: str) -> bool:
    if len(word) < 2 or word.isdigit() or ORDINAL.fullmatch(word):
        return True
    return bool(ROMAN.fullmatch(word)) or (word.isupper() and len(word) <= 5 and not any(c.isdigit() for c in word))


def digits_fixed(word: str) -> list[str]:
    return [word.replace("0", "o").replace("1", "l").replace("5", "s"), word.replace("1", "i").replace("0", "o")]


@dataclass
class Stats:
    total: int = 0
    capitalised: int = 0
    mid_sentence: int = 0


def is_sentence_start(text: str, start: int) -> bool:
    j = start - 1
    while j >= 0 and text[j] in "  \n\t\r":
        j -= 1
    return j < 0 or text[j] in SENTENCE_START


def collect_stats(texts: Iterable[str]) -> tuple[Counter, dict[str, Stats], Counter]:
    surfaces: Counter = Counter()
    stats: dict[str, Stats] = {}
    lower: Counter = Counter()
    for text in texts:
        for a in significant(text):
            w = a.word
            lw = w.lower()
            surfaces[w] += 1
            lower[lw] += 1
            st = stats.setdefault(lw, Stats())
            st.total += 1
            if w[0].isupper() and not w.isupper():
                st.capitalised += 1
                if not is_sentence_start(text, a.start):
                    st.mid_sentence += 1
    return surfaces, stats, lower


def judge(word: str, st: Stats, dic: Dictionary, book: Counter) -> dict | None:
    """Is this surface form a suspect? -> {"kind", "suggestions", "score"} or None."""
    lw = word.lower()
    if ignorable(word) or dic.known(lw):
        return None
    mixed = any(c.isdigit() for c in word) and any(c.isalpha() for c in word)
    capitalised = word[0].isupper() and not word.isupper()
    capital_i = word.replace("I", "l").lower()  # "I" read for "l": "Ie", "cIarifié"
    if "I" in word and capital_i != lw and dic.known(capital_i):
        rest = [x for x in suggest(lw, dic, book) if x["word"] != capital_i]
        found = [{"word": capital_i, "why": "ocr"}, *rest]
        return {"kind": "unknown", "suggestions": found, "score": 1.0}  # lower case: see adapt_case
    if mixed:
        fixes = [c for c in digits_fixed(lw) if dic.known(c)]
        if not fixes:
            return None
        return {
            "kind": "unknown",
            "suggestions": [{"word": match_case(word, c), "why": "ocr"} for c in fixes],
            "score": 1.0,
        }
    if capitalised or not word.islower():
        name = st.mid_sentence >= 2 or (st.total >= 3 and st.capitalised / st.total >= 0.9)
        if name:
            return None
    suggestions = suggest(lw, dic, book)
    strong = [s for s in suggestions if s["why"] in ("ocr", "accent") and dic.freq.get(s["word"], 0) >= STRONG]
    n = st.total
    if capitalised or not word.islower():
        if not strong:  # an unknown capitalised word met once or twice is taken for a name
            return None
    elif n >= BOOK_VOCABULARY:
        if not (strong and (book.get(strong[0]["word"], 0) >= n or dic.freq[strong[0]["word"]] >= 5000)):
            return None
    elif n >= 3 and not suggestions:
        return None
    score = (1.0 if strong else 0.6 if suggestions else 0.3) + (0.1 if n <= 2 else 0)
    cased = [{"word": match_case(word, s["word"]), "why": s["why"]} for s in suggestions]
    return {"kind": "unknown", "suggestions": cased, "score": round(score, 2)}


def spaced_apostrophe_fix(first: str, apostrophe: str) -> list[dict]:
    low = first.lower()
    if low in ELISIONS:
        return [{"word": f"{first}{apostrophe}", "why": "apostrophe"}]
    out = [{"word": f"{first} n{apostrophe}", "why": "négation"}] if low in SUBJECTS else []
    return out + [{"word": f"{first} ", "why": "apostrophe"}]


def free(covered: list[tuple[int, int]], start: int, end: int) -> bool:
    return not any(start < b and a < end for a, b in covered)


def analyze(path: Path, dic: Dictionary | None = None, max_contexts: int = 3) -> dict:
    """Suspect words of a book. Occurrences are [doc index, paragraph index, start, end] in the paragraph text."""
    dic = dic or french()
    documents = read_documents(path)
    texts: list[tuple[int, int, str]] = []
    for d, (_, raw) in enumerate(documents):
        texts.extend((d, p.index, p.text) for p in parse_paragraphs(raw))
    surfaces, stats, book = collect_stats(t for _, _, t in texts)
    verdicts: dict[str, dict | None] = {w: judge(w, stats[w.lower()], dic, book) for w in surfaces}
    unknown = {w.lower() for w, v in verdicts.items() if v is not None} | {
        w for w in book if len(w) > 1 and not dic.known(w) and not ignorable(w)
    }
    suspects: dict[str, dict] = {}

    def record(key: str, info: dict, d: int, p: int, text: str, start: int, end: int) -> None:
        s = suspects.setdefault(key, {"word": key, **info, "count": 0, "occurrences": [], "contexts": []})
        s["count"] += 1
        s["occurrences"].append([d, p, start, end])
        if len(s["contexts"]) < max_contexts:
            s["contexts"].append({"occurrence": [d, p, start, end], **snippet(text, start, end)})

    for d, p, text in texts:
        covered: list[tuple[int, int]] = []

        for m in SPACED_APOSTROPHE.finditer(text):
            fix = spaced_apostrophe_fix(m.group(1), m.group(3))
            key = normalize_surface(text[m.start(1) : m.end(3)])
            record(key, {"kind": "space", "suggestions": fix, "score": 0.9}, d, p, text, m.start(1), m.end(3))
            covered.append((m.start(1), m.end(3)))
        for m in CAPITAL_I_ELISION.finditer(text):
            record(m.group(1) + "’", {"kind": "unknown", "suggestions": [{"word": "l’", "why": "ocr"}], "score": 1.0},
                   d, p, text, m.start(1), m.end(1) + 1)  # fmt: skip
            covered.append((m.start(1), m.end(1) + 1))
        for m in SPLIT_HYPHEN.finditer(text):
            left = re.search(r"[^\W\d_]+$", text[: m.start()])
            right = re.match(r"[^\W\d_]+", text[m.end() :])
            if not left or not right:
                continue
            a, b = left.group(), right.group()
            joined = (a + b).lower()
            fixes = [{"word": a + b, "why": "coupure"}] if dic.known(joined) else []
            fixes.append({"word": f"{a}-{b}", "why": "trait d'union"})
            start, end = left.start(), m.end() + right.end()
            if free(covered, start, end):
                record(normalize_surface(text[start:end]), {"kind": "join", "suggestions": fixes, "score": 0.8},
                       d, p, text, start, end)  # fmt: skip
                covered.append((start, end))
        words = list(ATOM.finditer(text))
        for first, second in itertools.pairwise(words):
            gap = text[first.end() : second.start()]
            a, b = first.group(), second.group()
            if gap.strip("  \n") or not gap or min(len(a), len(b)) < 2:
                continue
            la, lb = a.lower(), b.lower()
            if (la not in unknown and lb not in unknown) or not dic.known(la + lb) or len(la + lb) < 5:
                continue
            if free(covered, first.start(), second.end()):
                fix = [{"word": match_case(a, la + lb), "why": "coupure"}]
                record(normalize_surface(f"{a} {b}"), {"kind": "join", "suggestions": fix, "score": 0.85},
                       d, p, text, first.start(), second.end())  # fmt: skip
                covered.append((first.start(), second.end()))
        for a in significant(text):
            v = verdicts.get(a.word)
            if v is not None and free(covered, a.start, a.end):
                record(a.word, v, d, p, text, a.start, a.end)

    items = sorted(suspects.values(), key=lambda s: (-s["score"], s["count"], s["word"]))
    return {
        "version": ANALYSIS_VERSION,
        "docs": [name for name, _ in documents],
        "words": sum(book.values()),
        "suspects": items,
    }


# ----------------------------------------------------------------------------------------------- editing text
def adapt_case(old: str, new: str, text: str, start: int) -> str:
    """ "Ie" read for "le" is capitalised only where a sentence starts."""
    if old[:1] == "I" and new[:1] == "l" and is_sentence_start(text, start):
        return new[0].upper() + new[1:]
    return new


def corrected_text(text: str, rules: dict[str, str], spans: Iterable[tuple[int, int, str]] = ()) -> str:
    """A paragraph text with the word rules (surface -> replacement) and exact spans (start, end, new) applied."""
    found = [(s, e, adapt_case(text[s:e], new, text, s)) for s, e, new in spans]
    found += [(s, e, adapt_case(key, rules[key], text, s)) for s, e, key in find_spans(text, rules) if key in rules]
    out, pos = [], 0
    for s, e, new in sorted(found, key=lambda t: (t[0], -t[1])):
        if s < pos:  # overlapping: the first one wins
            continue
        out += [text[pos:s], new]
        pos = e
    out.append(text[pos:])
    return "".join(out)


def distribute(paragraph: Paragraph, new_text: str) -> list[tuple[Node, str]]:
    """New text of each node of the paragraph so that together they read `new_text`; changes are placed by diff."""
    nodes = paragraph.nodes
    old = paragraph.text
    if len(nodes) == 1:
        return [(nodes[0], new_text)]
    bounds = []
    total = 0
    for n in nodes:
        total += len(n.text)
        bounds.append(total)
    pieces: list[list[str]] = [[] for _ in nodes]

    def node_at(i: int) -> int:
        return min(bisect_right(bounds, i), len(nodes) - 1)

    def keep(i1: int, i2: int) -> None:
        while i1 < i2:
            k = node_at(i1)
            stop = min(i2, bounds[k])
            pieces[k].append(old[i1:stop])
            i1 = stop

    for tag, i1, i2, j1, j2 in SequenceMatcher(None, old, new_text, autojunk=False).get_opcodes():
        if tag == "equal":
            keep(i1, i2)
            continue
        target = node_at(i1) if i1 < i2 else node_at(max(i1 - 1, 0))  # a pure insertion joins the text before it
        pieces[target].append(new_text[j1:j2])
    return [(n, "".join(p)) for n, p in zip(nodes, pieces, strict=True)]


def rewrite_document(raw: str, texts: dict[int, str]) -> str:
    """The markup with some paragraphs' text replaced ({paragraph index: new text}); only text nodes change."""
    edits = []
    for p in parse_paragraphs(raw):
        new = texts.get(p.index)
        if new is None or new == p.text:
            continue
        for node, text in distribute(p, new):
            if text != node.text:
                edits.append((node.start, node.end, html.escape(text, quote=False)))
    for start, end, text in sorted(edits, reverse=True):
        raw = raw[:start] + text + raw[end:]
    return raw


def merge_paragraphs(raw: str, indices: list[int]) -> str:
    """Join adjacent <p> elements with one space, retaining inline markup and link targets."""
    selected = sorted(set(indices))
    if len(selected) < 2 or selected != list(range(selected[0], selected[-1] + 1)):
        raise ValueError("Sélectionnez au moins deux paragraphes consécutifs.")
    paragraphs = parse_paragraphs(raw)
    if selected[0] < 0 or selected[-1] >= len(paragraphs):
        raise ValueError("Paragraphe inexistant.")
    # Trim actual text nodes, including whitespace inside emphasis, before inserting the single separator.
    raw = rewrite_document(raw, {i: paragraphs[i].text.strip() for i in selected})
    paragraphs = parse_paragraphs(raw)
    elements = list(re.finditer(r"(<p\b[^>]*>)(.*?)(</p\s*>)", raw, re.IGNORECASE | re.DOTALL))
    group = []
    for i in selected:
        para = paragraphs[i]
        element = next(
            (m for m in elements if m.start(2) <= para.nodes[0].start and para.nodes[-1].end <= m.end(2)), None
        )
        if element is None:
            raise ValueError("La fusion concerne les paragraphes <p> ; conservez les titres et les listes séparément.")
        if group and element.start() == group[-1].start():
            raise ValueError("Ces lignes sont déjà dans le même paragraphe HTML ; retirez le saut <br/> dans Source.")
        if group and re.sub(r"<!--.*?-->", "", raw[group[-1].end() : element.start()], flags=re.DOTALL).strip():
            raise ValueError("Ces paragraphes sont séparés par une image, une section ou un autre élément à conserver.")
        group.append(element)
    contents = [group[0].group(2).strip()]
    for element in group[1:]:
        anchors = re.findall(r'\b(id|xml:id)\s*=\s*([\'"])(.*?)\2', element.group(1), re.IGNORECASE | re.DOTALL)
        targets = dict.fromkeys(html.unescape(value) for _, _, value in anchors)
        spans = "".join(f'<span id="{html.escape(value, quote=True)}"></span>' for value in targets)
        contents.append(spans + element.group(2).strip())
    merged = group[0].group(1) + " ".join(contents) + group[0].group(3)
    return raw[: group[0].start()] + merged + raw[group[-1].end() :]


def split_corrections(corrections: list[dict]) -> tuple[dict[str, str], dict, dict]:
    """(word rules, exact spans by (document, paragraph), whole-paragraph texts by (document, paragraph))."""
    rules: dict[str, str] = {}
    spans: dict[tuple[str, int], list[tuple[int, int, str]]] = {}
    overrides: dict[tuple[str, int], str] = {}
    for c in corrections:
        if c["op"] == "word":
            rules[c["old"]] = c["new"]
        elif c["op"] == "occurrence":
            spans.setdefault((c["doc"], c["para"]), []).append((c["start"], c["end"], c["new"]))
        elif c["op"] == "paragraph":
            overrides[(c["doc"], c["para"])] = c["after"]
    return rules, spans, overrides


def current_text(text: str, doc: str, para: int, corrections: list[dict]) -> str:
    """What one paragraph reads after the corrections."""
    rules, spans, overrides = split_corrections(corrections)
    if (doc, para) in overrides:
        return overrides[(doc, para)]
    return corrected_text(text, rules, spans.get((doc, para), ()))


def write_corrected(src: Path, dst: Path, corrections: list[dict]) -> int:
    """Replay the corrections on the original into a new EPUB; returns the number of paragraphs changed."""
    rules, spans, overrides = split_corrections(corrections)
    changed = 0
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".partial")
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(tmp, "w") as zout:
        _, docs = epubfix.spine_documents(zin)
        wanted = set(docs)
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename in wanted:
                try:
                    raw = data.decode("utf-8")
                except UnicodeDecodeError:
                    raw = None
                if raw is not None:
                    texts = {}
                    for p in parse_paragraphs(raw):
                        key = (info.filename, p.index)
                        new = overrides.get(key)
                        if new is None:
                            new = corrected_text(p.text, rules, spans.get(key, ()))
                        if new != p.text:
                            texts[p.index] = new
                    if texts:
                        changed += len(texts)
                        data = rewrite_document(raw, texts).encode("utf-8")
            zout.writestr(info, data, compress_type=info.compress_type)
    tmp.replace(dst)
    return changed
