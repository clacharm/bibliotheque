"""Read MOBI / AZW3 books in the browser by converting them once to EPUB (cached by SHA1).

The `mobi` package unpacks the book: KF8 files already contain an EPUB, older MOBI files give one sloppy HTML
document plus images. The HTML is rewritten as well-formed XHTML (the stdlib is the only parser available), cut into
chapters at the page-break markers, and zipped with a minimal OPF so that epub.js can display it.
"""

import html
import re
import shutil
import zipfile
from html.parser import HTMLParser
from pathlib import Path

import mobi

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
SKIP_CONTENT = {"script", "style", "head", "title"}
IMAGE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif"}
MAX_CHAPTER_BYTES = 400_000  # a book without page breaks is still cut so that epub.js stays responsive


class XhtmlWriter(HTMLParser):
    """Turns tag soup into well-formed XHTML, split into chapters at <mbp:pagebreak/>."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.chapters: list[list[str]] = [[]]
        self.stack: list[str] = []
        self.skipping = 0
        self.size = 0

    def _emit(self, text: str) -> None:
        self.chapters[-1].append(text)
        self.size += len(text)

    def _new_chapter(self) -> None:
        if not self.chapters[-1]:
            return
        for tag in reversed(self.stack):
            self._emit(f"</{tag}>")
        self.chapters.append([f"<{t}>" for t in self.stack])
        self.size = 0

    def handle_starttag(self, tag, attrs):  # noqa: ANN001
        if tag.startswith("mbp:") or tag in ("html", "body"):
            if tag == "mbp:pagebreak":
                self._new_chapter()
            return
        if tag in SKIP_CONTENT:
            self.skipping += 1
            return
        if self.skipping:
            return
        shown = "".join(f' {k}="{html.escape(v or k, quote=True)}"' for k, v in attrs if re.fullmatch(r"[\w:-]+", k))
        if tag in VOID:
            self._emit(f"<{tag}{shown}/>")
            return
        self._emit(f"<{tag}{shown}>")
        self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):  # noqa: ANN001
        if tag == "mbp:pagebreak":
            self._new_chapter()
        elif tag in VOID:
            self.handle_starttag(tag, attrs)
        elif not tag.startswith("mbp:") and not self.skipping:
            self.handle_starttag(tag, attrs)
            self.handle_endtag(tag)

    def handle_endtag(self, tag):  # noqa: ANN001
        if tag in SKIP_CONTENT:
            self.skipping = max(0, self.skipping - 1)
            return
        if self.skipping or tag in VOID or tag not in self.stack:
            return
        while self.stack:
            top = self.stack.pop()
            self._emit(f"</{top}>")
            if top == tag:
                break
        if self.size > MAX_CHAPTER_BYTES and not self.stack:
            self._new_chapter()

    def handle_data(self, data):  # noqa: ANN001
        if not self.skipping:
            self._emit(html.escape(data, quote=False))

    def result(self) -> list[str]:
        for tag in reversed(self.stack):
            self._emit(f"</{tag}>")
        return ["".join(c) for c in self.chapters if "".join(c).strip()]


def decode(raw: bytes) -> str:
    for enc in ("utf-8", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def page(title: str, body: str) -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml"><head><meta charset="utf-8"/>'
        f"<title>{html.escape(title)}</title></head><body>{body}</body></html>"
    )


def build_epub(html_file: Path, title: str, target: Path) -> None:
    """Package an unpacked MOBI (one HTML file and its images) as a small EPUB."""
    writer = XhtmlWriter()
    writer.feed(decode(html_file.read_bytes()))
    chapters = writer.result() or ["<p></p>"]
    root = html_file.parent
    images = [p for p in root.rglob("*") if p.suffix.lower() in IMAGE_TYPES and p.is_file()]
    manifest = [f'<item id="c{i}" href="c{i}.xhtml" media-type="application/xhtml+xml"/>' for i in range(len(chapters))]
    manifest += [
        f'<item id="i{i}" href="{html.escape(p.relative_to(root).as_posix())}" media-type="{IMAGE_TYPES[p.suffix.lower()]}"/>'
        for i, p in enumerate(images)
    ]
    opf = (
        '<?xml version="1.0" encoding="utf-8"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0" '
        'unique-identifier="id"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f'<dc:title>{html.escape(title)}</dc:title><dc:identifier id="id">mobi-{html.escape(html_file.stem)}</dc:identifier>'
        "<dc:language>fr</dc:language></metadata><manifest>"
        + "".join(manifest)
        + "</manifest><spine>"
        + "".join(f'<itemref idref="c{i}"/>' for i in range(len(chapters)))
        + "</spine></package>"
    )
    container = (
        '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
        "</rootfiles></container>"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".part")
    with zipfile.ZipFile(tmp, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container)
        zf.writestr("OEBPS/content.opf", opf)
        for i, body in enumerate(chapters):
            zf.writestr(f"OEBPS/c{i}.xhtml", page(title, body))
        for p in images:
            zf.write(p, f"OEBPS/{p.relative_to(root).as_posix()}")
    tmp.replace(target)


def to_epub(source: Path, title: str, target: Path) -> Path:
    """Convert a .mobi/.azw3 to an EPUB at `target` (kept if it already exists)."""
    if target.is_file():
        return target
    work, produced = mobi.extract(str(source))
    try:
        out = Path(produced)
        if out.suffix.lower() == ".epub":
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(out, target)
        else:
            build_epub(out, title, target)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return target


def cache_path(data: Path, sha1: str) -> Path:
    return data / "cache" / "mobi" / f"{sha1}.epub"
