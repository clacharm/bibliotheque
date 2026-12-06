"""A quick reading of one book file: how long it is, how it is cut, how it starts and ends.

Used to see why two copies that should be the same book differ (a complete collection against an abridged
edition, extra notes, another translation...). Nothing is sent anywhere here; the AI gets the result as text.
"""

import html
import re
import zipfile
from functools import lru_cache
from pathlib import Path
from xml.etree import ElementTree as ET

from biblio import epub_meta

WORDS_PER_PAGE = 300  # to turn a word count into an estimated number of printed pages
MAX_BYTES = 300_000_000
MAX_CHAPTERS = 30
EXCERPT = 500
TAG = re.compile(r"<[^>]+>")
DROP = re.compile(r"<(script|style)\b.*?</\1>|<head\b.*?</head>", re.IGNORECASE | re.DOTALL)
IMAGE = re.compile(r"\.(jpe?g|png|gif|webp|svg)$", re.IGNORECASE)
TEXT_EXT = (".xhtml", ".html", ".htm")


def plain(markup: bytes) -> str:
    text = html.unescape(TAG.sub(" ", DROP.sub(" ", markup.decode("utf-8", "ignore"))))
    return re.sub(r"\s+", " ", text).strip()


def spine_names(z: zipfile.ZipFile) -> list[str]:
    """The text files of an EPUB in reading order (the OPF spine), else every page by name."""
    names = set(z.namelist())
    try:
        opf_name = epub_meta.opf_path(z)
        root = ET.fromstring(z.read(opf_name))
        base = opf_name.rsplit("/", 1)[0] + "/" if "/" in opf_name else ""
        href = {e.get("id"): e.get("href", "") for e in root.iter() if e.tag.endswith("}item") or e.tag == "item"}
        order = [e.get("idref") for e in root.iter() if e.tag.endswith("}itemref") or e.tag == "itemref"]
        found = []
        for idref in order:
            ref = href.get(idref, "")
            name = (base + ref.split("#")[0]).replace("%20", " ")
            if name in names and name.lower().endswith(TEXT_EXT):
                found.append(name)
        if found:
            return found
    except (epub_meta.MetaError, ET.ParseError, KeyError):
        pass
    return sorted(n for n in names if n.lower().endswith(TEXT_EXT))


def chapter_titles(z: zipfile.ZipFile) -> list[str]:
    """Entries of the table of contents (EPUB 2 NCX or EPUB 3 nav), as written."""
    for name in z.namelist():
        low = name.lower()
        if low.endswith(".ncx"):
            raw = z.read(name).decode("utf-8", "ignore")
            return [plain(t.encode()) for t in re.findall(r"<navLabel>\s*<text>(.*?)</text>", raw, re.DOTALL)]
    for name in z.namelist():
        if name.lower().endswith((".xhtml", ".html")) and "nav" in name.lower():
            raw = z.read(name).decode("utf-8", "ignore")
            block = re.search(r"<nav[^>]*epub:type=\"toc\".*?</nav>", raw, re.DOTALL) or re.search(
                r"<nav.*?</nav>", raw, re.DOTALL
            )
            if block:
                return [plain(a.encode()) for a in re.findall(r"<a\b[^>]*>(.*?)</a>", block.group(0), re.DOTALL)]
    return []


def epub_profile(path: Path) -> dict:
    out: dict = {}
    with zipfile.ZipFile(path) as z:
        try:
            out["meta"] = {
                k: v
                for k, v in epub_meta.read_meta(path).items()
                if v and k in ("title", "author", "year", "publisher", "language", "isbn")
            }
        except epub_meta.MetaError:
            out["meta"] = {}
        sections = spine_names(z)
        texts = [plain(z.read(n)) for n in sections]
        out["images"] = sum(1 for n in z.namelist() if IMAGE.search(n))
        titles = [t for t in chapter_titles(z) if t]
    words = sum(len(t.split()) for t in texts)
    body = [t for t in texts if len(t) > 800]
    out |= {
        "sections": len(sections),
        "words": words,
        "pages": round(words / WORDS_PER_PAGE),
        "chapter_count": len(titles),
        "chapters": titles[:MAX_CHAPTERS],
        "start": body[0][:EXCERPT] if body else "",
        "end": body[-1][-EXCERPT:] if len(body) > 1 else "",
    }
    return out


def pdf_profile(path: Path) -> dict:
    from pypdf import PdfReader

    reader = PdfReader(path)
    n = len(reader.pages)
    first = ""
    for page in reader.pages[: min(n, 8)]:  # the title pages are often empty or only an image
        first = " ".join((page.extract_text() or "").split())
        if len(first) > 200:
            break
    meta = reader.metadata
    return {
        "pages": n,
        "pages_exact": True,
        "meta": {k: str(v) for k, v in (("title", meta and meta.title), ("author", meta and meta.author)) if v},
        "start": first[:EXCERPT],
    }


@lru_cache(maxsize=256)
def cached(path: str, size: int, mtime_ns: int) -> dict:
    p = Path(path)
    if p.suffix.lower() == ".epub":
        return epub_profile(p)
    if p.suffix.lower() == ".pdf":
        return pdf_profile(p)
    return {}


def profile(path: str) -> dict:
    """What can be read of the file; {'error': ...} when it cannot, {} for a format that is not read."""
    p = Path(path)
    try:
        stat = p.stat()
    except OSError:
        return {"error": "fichier absent du disque"}
    if stat.st_size > MAX_BYTES:
        return {"error": "fichier trop gros pour une lecture rapide"}
    try:
        return cached(path, stat.st_size, stat.st_mtime_ns)
    except Exception as exc:  # noqa: BLE001 - a damaged file must not stop the comparison
        return {"error": f"illisible ({exc.__class__.__name__})"}


def summary(p: dict) -> str:
    """The profile as one short text for the AI."""
    if not p:
        return "format non lu"
    if p.get("error"):
        return p["error"]
    parts = []
    if "pages" in p:
        parts.append(f"{p['pages']} pages" if p.get("pages_exact") else f"≈ {p['pages']} pages ({p['words']} mots)")
    if p.get("sections"):
        parts.append(f"{p['sections']} sections")
    if p.get("chapter_count"):
        parts.append(
            f"{p['chapter_count']} entrées de table des matières : " + " | ".join(p["chapters"][:MAX_CHAPTERS])
        )
    if p.get("images"):
        parts.append(f"{p['images']} images")
    meta = ", ".join(f"{k} {v}" for k, v in (p.get("meta") or {}).items())
    if meta:
        parts.append(f"métadonnées : {meta}")
    if p.get("start"):
        parts.append(f"début : « {p['start']} »")
    if p.get("end"):
        parts.append(f"fin : « {p['end']} »")
    return "; ".join(parts)
