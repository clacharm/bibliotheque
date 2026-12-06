"""Look inside EPUB files and compare their raw text, without any AI.

structure(path) tells how a book is built (sections in reading order with their words, table of contents, kinds
of files, metadata); compare(a, b) lines the two texts up paragraph by paragraph and lists what only one has.
Quotes, dashes, spaces and capitals are ignored, so two packagings of one text come out identical.
"""

import html
import re
import unicodedata
import zipfile
from difflib import SequenceMatcher
from pathlib import Path

from biblio import bookprofile, epub_meta

MAX_ITEMS = 150  # differences listed (the totals count them all)
SHOWN = 400  # characters of a paragraph shown
CONTEXT = 6  # words kept around a changed word
MAX_WORDS = 3000  # longest passage compared word by word
BLOCK_END = re.compile(r"</(p|div|h[1-6]|li|tr|blockquote|section|pre)>|<br\s*/?>", re.IGNORECASE)
KINDS = {
    "texte": (".xhtml", ".html", ".htm"),
    "images": (".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp"),
    "styles": (".css",),
    "polices": (".ttf", ".otf", ".woff", ".woff2"),
    "navigation": (".ncx", ".opf"),
}
QUOTES = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "«": '"', "»": '"', "–": "-", "—": "-", "…": "..."})


def paragraphs(markup: bytes) -> list[str]:
    text = bookprofile.DROP.sub(" ", markup.decode("utf-8", "ignore"))
    text = bookprofile.TAG.sub(" ", BLOCK_END.sub("\n", text))
    lines = (re.sub(r"\s+", " ", html.unescape(line)).strip() for line in text.split("\n"))
    return [line for line in lines if line]


def fold(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(QUOTES).casefold()
    return re.sub(r"[\W_]+", " ", text).strip()


def heading(paras: list[str]) -> str:
    return next((p[:80] for p in paras if len(p) > 1), "")


def read_sections(path: Path) -> list[dict]:
    """Sections of the EPUB in reading order: name, first line, paragraphs."""
    with zipfile.ZipFile(path) as z:
        out = []
        for name in bookprofile.spine_names(z):
            paras = paragraphs(z.read(name))
            out.append({"name": name.rsplit("/", 1)[-1], "title": heading(paras), "paras": paras})
        return out


def structure(path: Path) -> dict:
    with zipfile.ZipFile(path) as z:
        kinds = dict.fromkeys(KINDS, 0)
        others = 0
        for info in z.infolist():
            if info.is_dir():
                continue
            low = info.filename.lower()
            kind = next((k for k, exts in KINDS.items() if low.endswith(exts)), None)
            if kind:
                kinds[kind] += 1
            elif not low.startswith(("meta-inf/", "mimetype")):
                others += 1
        toc = [t for t in bookprofile.chapter_titles(z) if t]
    try:
        meta = {k: v for k, v in epub_meta.read_meta(path).items() if v and k != "summary"}
    except epub_meta.MetaError:
        meta = {}
    sections = read_sections(path)
    rows = [
        {"name": s["name"], "title": s["title"], "words": sum(len(p.split()) for p in s["paras"])} for s in sections
    ]
    return {
        "sections": rows,
        "words": sum(r["words"] for r in rows),
        "toc": toc,
        "files": kinds | {"autres": others},
        "meta": meta,
        "size": path.stat().st_size,
        "_paras": sections,
    }


def word_marks(text_a: str, text_b: str) -> tuple[list, list] | None:
    """The two passages as [text, changed] pieces: only the words that differ are flagged, the rest is cut down
    to a few words of context around each change ("…" in between). None when a passage is too long to compare."""
    wa, wb = text_a.split(), text_b.split()
    if len(wa) > MAX_WORDS or len(wb) > MAX_WORDS:
        return None
    flags_a, flags_b = [True] * len(wa), [True] * len(wb)
    for op, i1, i2, j1, j2 in SequenceMatcher(None, wa, wb, autojunk=False).get_opcodes():
        if op == "equal":
            flags_a[i1:i2] = [False] * (i2 - i1)
            flags_b[j1:j2] = [False] * (j2 - j1)
    return pieces(wa, flags_a), pieces(wb, flags_b)


def pieces(words: list[str], flags: list[bool]) -> list[list]:
    near = [False] * len(words)
    for i, changed in enumerate(flags):
        if changed:
            for k in range(max(0, i - CONTEXT), min(len(words), i + CONTEXT + 1)):
                near[k] = True
    out: list[list] = []
    for w, changed, keep in zip(words, flags, near, strict=True):
        if not keep:
            if not out or out[-1][0] != "…":
                out.append(["…", False])
        elif out and out[-1][1] == changed and out[-1][0] != "…":
            out[-1][0] += " " + w
        else:
            out.append([w, changed])
    return out


def compare(path_a: Path, path_b: Path) -> dict:
    a, b = structure(path_a), structure(path_b)
    flat = []  # (folded paragraph, text, section index, words)
    for side in (a, b):
        items = []
        for i, s in enumerate(side["_paras"]):
            for p in s["paras"]:
                items.append((fold(p), p, i, len(p.split())))
        flat.append([x for x in items if x[0]])
        del side["_paras"]
    left, right = flat
    sm = SequenceMatcher(None, [x[0] for x in left], [x[0] for x in right], autojunk=False)
    same_words = left_only = right_only = 0
    items: list[dict] = []
    counts = {"changed": 0, "only_a": 0, "only_b": 0}

    def where(side: list, side_struct: dict, k: int) -> str:
        row = side_struct["sections"][side[k][2]]
        return row["title"] or row["name"]

    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            same_words += sum(x[3] for x in left[i1:i2])
            continue
        wa, wb = sum(x[3] for x in left[i1:i2]), sum(x[3] for x in right[j1:j2])
        left_only += wa
        right_only += wb
        kind = "changed" if op == "replace" else ("only_a" if op == "delete" else "only_b")
        counts[kind] += 1
        if len(items) < MAX_ITEMS:
            text_a, text_b = " ".join(x[1] for x in left[i1:i2]), " ".join(x[1] for x in right[j1:j2])
            marks = word_marks(text_a, text_b) if op == "replace" else None
            items.append(
                {
                    "a_parts": marks[0] if marks else None,
                    "b_parts": marks[1] if marks else None,
                    "kind": kind,
                    "a": " ".join(x[1] for x in left[i1:i2])[:SHOWN],
                    "b": " ".join(x[1] for x in right[j1:j2])[:SHOWN],
                    "a_where": where(left, a, i1) if i2 > i1 else "",
                    "b_where": where(right, b, j1) if j2 > j1 else "",
                    "a_words": wa,
                    "b_words": wb,
                }
            )
    total = same_words * 2 + left_only + right_only
    return {
        "a": a,
        "b": b,
        "similarity": round(2 * same_words / total, 4) if total else 1.0,
        "same_words": same_words,
        "only_a_words": left_only,
        "only_b_words": right_only,
        "counts": counts,
        "differences": items,
        "truncated": sum(counts.values()) > len(items),
    }
