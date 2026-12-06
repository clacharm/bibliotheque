"""Audit and repair badly converted EPUBs (never touches the original: the repaired book is a new file).

Typical damage seen in scanned/OCR conversions:
  - one <p> per printed line (~55 characters) so lines break in the middle of sentences,
  - the whole text wrapped in <b>, odd stylesheets, straight apostrophes, double spaces.
`repair` rebuilds real paragraphs, removes the bold wrapper, normalises French typography and applies one clean
stylesheet (justified text, no forced font so the reader's own font and size settings work).
"""

import argparse
import html
import posixpath
import re
import statistics
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from biblio import libpath

CONTENT_TYPES = ("application/xhtml+xml", "text/html")
SENTENCE_END = (".", "!", "?", "…", "»", "\u201d", '"', ":", ";", ")")
DIALOGUE = re.compile(r"^\s*[-\u2013\u2014]\s*\S")
HEADING = re.compile(r"^(chapitre|prologue|[ée]pilogue|partie|livre|annexe|remerciements)\b|^\d{1,3}$", re.IGNORECASE)
# A hyphen at the end of a printed line is either a break inside a word or a real hyphen: the book's own vocabulary
# decides, and these lists settle what the book never shows elsewhere.
PARTICLES = {
    "nous", "vous", "en", "y", "il", "ils", "elle", "elles", "on", "je", "tu", "moi", "toi", "lui", "leur", "ce", "t",
    "ci", "là", "à", "de",
}  # fmt: skip
NUMBERS = {
    "un", "une", "deux", "trois", "quatre", "cinq", "six", "sept", "huit", "neuf", "dix", "onze", "douze", "treize",
    "quinze", "seize", "vingt", "trente", "quarante", "cinquante", "soixante", "cent",
}  # fmt: skip
PREFIXES = {
    "anti", "non", "demi", "semi", "socio", "afro", "micro", "mini", "méga", "arc", "quasi", "pseudo", "co", "au",
    "extra", "inter", "gratte", "porte", "vis", "peut", "c'est", "est", "dit", "va", "quelques", "grand", "avant",
    "mi", "espace", "pistolet", "sont", "sommes", "montre", "à", "soit", "sous", "militaro", "court", "rétro", "pare",
    "de", "contre", "bracelets", "passe",
}  # fmt: skip
LINK_OR_STYLE = re.compile(r"<link\b[^>]*stylesheet[^>]*>|<style\b.*?</style>", re.IGNORECASE | re.DOTALL)
P_BLOCK = re.compile(r"<p\b[^>]*>(.*?)</p>", re.IGNORECASE | re.DOTALL)
TAG = re.compile(r"<[^>]+>")
ITALIC = re.compile(r"</?(?:i|em)\b[^>]*>", re.IGNORECASE)
MARKUP_TO_DROP = re.compile(r"</?(?:b|strong|span|font|u|small|big)\b[^>]*>", re.IGNORECASE)

LIGHT_CSS = "p { text-align: justify; hyphens: auto; -webkit-hyphens: auto; orphans: 2; widows: 2; }\n"
CSS = """html, body { margin: 0; padding: 0; }
body { font-size: 1em; line-height: 1.45; text-align: justify; hyphens: auto; -webkit-hyphens: auto; }
p { margin: 0; text-indent: 1.4em; text-align: justify; orphans: 2; widows: 2; }
p.first, p.center, p.noindent { text-indent: 0; }
p.center { text-align: center; }
h1, h2, h3 { text-align: center; text-indent: 0; margin: 1.6em 0 1em; page-break-after: avoid; }
img { max-width: 100%; height: auto; }
"""


# ----------------------------------------------------------------------------------------------- reading the book
def spine_documents(z: zipfile.ZipFile) -> tuple[str, list[str]]:
    """(path of the OPF file, content documents in reading order)."""
    container = ET.fromstring(z.read("META-INF/container.xml"))
    opf_path = next(e.get("full-path") for e in container.iter() if e.tag.endswith("rootfile"))
    opf = ET.fromstring(z.read(opf_path))
    base = posixpath.dirname(opf_path)
    items = {e.get("id"): e for e in opf.iter() if e.tag.endswith("}item") or e.tag == "item"}
    order = [e.get("idref") for e in opf.iter() if e.tag.endswith("itemref")]
    docs = []
    for ref in order:
        item = items.get(ref)
        if item is not None and item.get("media-type") in CONTENT_TYPES:
            docs.append(posixpath.normpath(posixpath.join(base, item.get("href").split("#")[0])))
    return opf_path, docs


def plain(markup: str) -> str:
    return html.unescape(TAG.sub("", markup)).replace("\u00a0", " ")


def body_of(raw: str) -> tuple[str, str, str]:
    m = re.search(r"(<body\b[^>]*>)(.*)(</body>)", raw, re.IGNORECASE | re.DOTALL)
    return (raw[: m.start(2)], m.group(2), raw[m.end(2) :]) if m else ("", raw, "")


# ----------------------------------------------------------------------------------------------- audit
def audit(path: Path) -> dict:
    """Numbers that tell a healthy book from a line-per-paragraph one."""
    with zipfile.ZipFile(path) as z:
        _, docs = spine_documents(z)
        lengths, bold_chars, all_chars, double_spaces, straight = [], 0, 0, 0, 0
        paragraphs: list[str] = []
        for name in docs:
            body = body_of(z.read(name).decode("utf-8", "replace"))[1]
            for m in P_BLOCK.finditer(body):
                text = plain(m.group(1)).strip()
                if not text:
                    continue
                paragraphs.append(text)
                lengths.append(len(text))
                all_chars += len(text)
                bold_chars += sum(
                    len(plain(b))
                    for b in re.findall(r"<(?:b|strong)\b[^>]*>(.*?)</(?:b|strong)>", m.group(1), re.DOTALL)
                )
                double_spaces += len(re.findall(r"\S  +\S", text))
                straight += len(re.findall(r"\w'\w", text))
    mid = sum(
        1 for a, b in zip(paragraphs, paragraphs[1:], strict=False) if not a.endswith(SENTENCE_END) and b[:1].islower()
    )
    return {
        "paragraphs": len(paragraphs),
        "avg_paragraph": round(statistics.mean(lengths)) if lengths else 0,
        "broken_lines": mid,
        "bold_share": round(bold_chars / all_chars, 2) if all_chars else 0,
        "double_spaces": double_spaces,
        "straight_apostrophes": straight,
    }


def is_line_per_paragraph(stats: dict) -> bool:
    return (
        stats["paragraphs"] > 200 and stats["avg_paragraph"] < 90 and stats["broken_lines"] > 0.2 * stats["paragraphs"]
    )


# ----------------------------------------------------------------------------------------------- repairing text
def typography(text: str) -> str:
    """Spaces, apostrophes and French punctuation spacing in a text fragment (tags left alone)."""
    parts = re.split(r"(<[^>]+>)", text)
    out = []
    for part in parts:
        if part.startswith("<"):
            out.append(part)
            continue
        part = re.sub(r"(?<=\w)'(?=\w)", "\u2019", part)  # d'une -> d’une
        part = re.sub(r"[ \t\u00a0]{2,}", " ", part)
        part = re.sub(r"(?<=\S) ([?!;:»])", "\u00a0\\1", part)
        part = re.sub(r"(«) ", "\\1\u00a0", part)
        out.append(part)
    return "".join(out)


class Vocabulary:
    """Words the book spells out in full inside a line, to tell a split word from a real hyphen."""

    def __init__(self, lines: list[str] | None = None):
        self.plain: set[str] = set()
        self.hyphenated: set[str] = set()
        for line in lines or []:
            tokens = re.findall(r"[^\W\d_]+(?:[-'][^\W\d_]+)*", plain(line).replace("\u2019", "'").lower())
            for token in tokens[1:-1]:  # the first and last word of a line may be cut
                (self.hyphenated if "-" in token else self.plain).add(token)

    def keep_hyphen(self, first: str, second: str) -> bool:
        first, second = first.lower(), re.match(r"[^\W\d_]+", second.lower()).group(0)  # type: ignore[union-attr]
        if second in PARTICLES:  # "dit-il", "t-elle", "tête-à-tête", "est-ce"
            return True
        if first in NUMBERS and (second in NUMBERS or second.endswith("ième")):
            return True
        if first + second in self.plain:
            return False
        if f"{first}-{second}" in self.hyphenated:
            return True
        if first in PREFIXES:
            return True
        return len(first) >= 4 and len(second) >= 4 and first in self.plain and second in self.plain


def join_lines(lines: list[str], vocab: Vocabulary | None = None) -> str:
    """Join printed lines into one paragraph, mending words split at the end of a line."""
    vocab = vocab or Vocabulary()
    text = lines[0].strip()
    for nxt in (ln.strip() for ln in lines[1:]):
        last_word = re.search(r"([^\W\d_]+)-$", plain(text))
        if last_word and nxt[:1].islower():
            # a split word is mended without its hyphen; a real hyphen stays and takes no space after it
            text = text + nxt if vocab.keep_hyphen(last_word.group(1), nxt) else text[:-1] + nxt
        else:
            text += " " + nxt
    return re.sub(r"</(i|em)>\s*<\1\b[^>]*>", " ", text)


def reflow(lines: list[str], vocab: Vocabulary | None = None) -> list[str]:
    """Printed lines (inner HTML, only <i>/<em> kept) -> paragraphs."""
    widths = sorted(len(plain(line).strip()) for line in lines if len(plain(line).strip()) > 20)
    full = widths[int(len(widths) * 0.9)] if widths else 70
    paragraphs: list[list[str]] = []
    last_width = 0
    for line in lines:
        text = plain(line).strip()
        if not text:
            paragraphs.append([])  # an empty line is a break
            last_width = 0
            continue
        current = paragraphs[-1] if paragraphs else []
        new = not current
        if current and not new:
            previous = plain(current[-1]).strip()
            if (
                DIALOGUE.match(text)
                or HEADING.match(text)
                or (previous.endswith(SENTENCE_END) and last_width < 0.82 * full)
            ):
                new = True
            if HEADING.match(previous) and len(previous) < 40:
                new = True
        if new:
            paragraphs.append([line])
        else:
            current.append(line)
        last_width = len(text)
    return [join_lines(p, vocab) for p in paragraphs if p]


def render(paragraph: str) -> str:
    text = plain(paragraph).strip()
    if HEADING.match(text) and len(text) < 60:
        return f"<h2>{typography(html.escape(text, quote=False))}</h2>"
    paragraph = re.sub(r"^\s*[-\u2013\u2014]\s*", "\u2014\u00a0", paragraph)  # dialogue dash
    return f"<p>{typography(paragraph)}</p>"


def clean_inline(inner: str) -> str:
    """Keep only italics, escape the rest."""
    inner = re.sub(r"<br\b[^>]*>", " ", inner, flags=re.IGNORECASE)
    pieces = re.split(r"(</?(?:i|em)\b[^>]*>)", MARKUP_TO_DROP.sub("", inner))
    return "".join(p if ITALIC.fullmatch(p) else html.escape(plain(p), quote=False) for p in pieces)


def fix_body(body: str, line_mode: bool, vocab: Vocabulary | None = None) -> str:
    if not line_mode:
        return typography_blocks(body)
    out, pending, last_end = [], [], 0

    def flush() -> None:
        if pending:
            out.extend(render(p) for p in reflow(pending, vocab))
            pending.clear()

    for m in P_BLOCK.finditer(body):
        between = body[last_end : m.start()]
        if between.strip():
            flush()
            out.append(between)
        pending.append(clean_inline(m.group(1)))
        last_end = m.end()
    flush()
    out.append(body[last_end:])
    return "\n".join(out)


def typography_blocks(body: str) -> str:
    """Healthy books: only the text nodes are normalised (double spaces break justification)."""
    return typography(body)


def fix_document(raw: str, css_href: str, line_mode: bool, vocab: Vocabulary | None = None) -> str:
    head_and_open, body, tail = body_of(raw)
    if not head_and_open:
        return raw
    if line_mode:  # the old stylesheet is part of the damage (bold everywhere); a healthy book keeps its own
        head_and_open = LINK_OR_STYLE.sub("", head_and_open)
    link = f'<link rel="stylesheet" type="text/css" href="{css_href}"/>'
    head_and_open = re.sub(r"</head>", link + "</head>", head_and_open, count=1, flags=re.IGNORECASE)
    return head_and_open + fix_body(body, line_mode, vocab) + tail


# ----------------------------------------------------------------------------------------------- the whole book
def repair(src: Path, dst: Path) -> dict:
    before = audit(src)
    line_mode = is_line_per_paragraph(before)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".partial")
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(tmp, "w") as zout:
        opf_path, docs = spine_documents(zin)
        opf_dir = posixpath.dirname(opf_path)
        css_name = posixpath.join(opf_dir, "repair.css")
        wanted = set(docs)
        vocab = (
            Vocabulary(
                [m.group(1) for n in docs for m in P_BLOCK.finditer(body_of(zin.read(n).decode("utf-8", "replace"))[1])]
            )
            if line_mode
            else None
        )
        names = zin.namelist()
        if "mimetype" in names:
            zout.writestr("mimetype", zin.read("mimetype"), compress_type=zipfile.ZIP_STORED)
        for info in zin.infolist():
            name = info.filename
            if name == "mimetype":
                continue
            data = zin.read(name)
            if name in wanted:
                href = posixpath.relpath(css_name, posixpath.dirname(name) or ".")
                data = fix_document(data.decode("utf-8", "replace"), href, line_mode, vocab).encode("utf-8")
            elif name == opf_path:
                text = data.decode("utf-8", "replace")
                text = re.sub(
                    r"</manifest>",
                    '<item id="repair-css" href="repair.css" media-type="text/css"/></manifest>',
                    text,
                    count=1,
                )
                data = text.encode("utf-8")
            zout.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)
        zout.writestr(css_name, CSS if line_mode else LIGHT_CSS)
    tmp.replace(dst)
    after = audit(dst)
    return {"mode": "line-per-paragraph" if line_mode else "typography only", "before": before, "after": after}


def register(data: Path, epub: Path, category: str, author: str, title: str, source: str = "repaired") -> None:
    """Add a repaired EPUB (or a translation) to the library (manifest.db), classified and accepted so nothing
    overwrites it."""
    import hashlib
    import sqlite3

    sha1 = hashlib.sha1(epub.read_bytes()).hexdigest()
    db = sqlite3.connect(data / "manifest.db", timeout=120)
    db.execute(
        """INSERT INTO files(path, name, ext, size, sha1, dest, status, done_at)
           VALUES (?, ?, '.epub', ?, ?, ?, 'copied', datetime('now'))
           ON CONFLICT(path) DO UPDATE SET size = excluded.size, sha1 = excluded.sha1, dest = excluded.dest""",
        (str(epub), epub.name, epub.stat().st_size, sha1, libpath.relative(epub)),
    )
    db.execute(
        """INSERT INTO classification(path, category, author, title, source, status)
           VALUES (?, ?, ?, ?, ?, 'accepted')
           ON CONFLICT(path) DO UPDATE SET category = excluded.category, author = excluded.author,
             title = excluded.title, status = 'accepted'""",
        (str(epub), category, author, title, source),
    )
    db.commit()
    db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path, nargs="?", help="repaired copy to write (default: only audit)")
    args = parser.parse_args()
    if args.target is None:
        print(audit(args.source))
        return 0
    result = repair(args.source, args.target)
    print(result["mode"])
    for key in result["before"]:
        print(f"  {key:22s} {result['before'][key]!s:>8} -> {result['after'][key]!s:>8}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
