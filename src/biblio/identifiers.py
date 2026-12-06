"""Extract bibliographic identifiers (ISBN, DOI, arXiv id) and hints from a local book file."""

import logging
import re
import shutil
import subprocess
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree

from pypdf import PdfReader

logging.getLogger("pypdf").setLevel(logging.CRITICAL)  # damaged scans are common and handled (no hints)

PDF_PAGES_SCANNED = 8
ISBN_AFTER_LABEL = re.compile(r"ISBN(?:-1[03])?\s*[:\s]?\s*((?:97[89][\s-]?)?[\d][\d\s-]{8,15}[\dXx])", re.I)
ISBN_IN_URN = re.compile(r"(?:isbn[:=]?|urn:isbn:)\s*([\dXx-]{10,17})", re.I)
DOI = re.compile(r"\b(10\.\d{4,9}/[^\s\"<>]+)", re.I)
ARXIV_NEW = re.compile(r"arXiv:\s*(\d{4}\.\d{4,5})(?:v\d+)?", re.I)
ARXIV_OLD = re.compile(r"arXiv:\s*([a-z-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?", re.I)
ARXIV_FILENAME = re.compile(r"^(\d{4}\.\d{4,5})(?:v\d+)?$")


@dataclass
class LocalInfo:
    isbn: str | None = None
    doi: str | None = None
    arxiv_id: str | None = None
    title: str | None = None
    author: str | None = None
    pages: int | None = None
    found: dict[str, str] = field(default_factory=dict)


def valid_isbn(raw: str) -> str | None:
    """Return the normalised ISBN-10/13 if the checksum is right, else None."""
    digits = re.sub(r"[\s-]", "", raw).upper()
    if len(digits) == 13 and digits.isdigit() and digits[:3] in {"978", "979"}:
        total = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(digits[:12]))
        return digits if (10 - total % 10) % 10 == int(digits[12]) else None
    if len(digits) == 10 and digits[:9].isdigit() and (digits[9].isdigit() or digits[9] == "X"):
        total = sum((10 - i) * int(d) for i, d in enumerate(digits[:9]))
        total += 10 if digits[9] == "X" else int(digits[9])
        return digits if total % 11 == 0 else None
    return None


def isbn13(isbn: str) -> str:
    """Convert a valid ISBN-10 to ISBN-13 (APIs match best on 13)."""
    if len(isbn) == 13:
        return isbn
    core = "978" + isbn[:9]
    total = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(core))
    return core + str((10 - total % 10) % 10)


def scan_text(text: str, info: LocalInfo) -> None:
    if not info.isbn:
        for rx in (ISBN_AFTER_LABEL, ISBN_IN_URN):
            for m in rx.finditer(text):
                if isbn := valid_isbn(m.group(1)):
                    info.isbn, info.found["isbn"] = isbn13(isbn), "text"
                    break
            if info.isbn:
                break
    if not info.arxiv_id and (m := ARXIV_NEW.search(text) or ARXIV_OLD.search(text)):
        info.arxiv_id, info.found["arxiv_id"] = m.group(1), "text"
    if not info.doi and (m := DOI.search(text)):
        info.doi, info.found["doi"] = m.group(1).rstrip(".,;)]}"), "text"


def from_epub(path: Path, info: LocalInfo) -> None:
    try:
        with zipfile.ZipFile(path) as zf:
            container = ElementTree.fromstring(zf.read("META-INF/container.xml"))
            ns = {"c": "urn:oasis:names:tc:opendocument:xmlns:container"}
            opf = ElementTree.fromstring(zf.read(container.find(".//c:rootfile", ns).get("full-path")))  # type: ignore[union-attr]
    except (OSError, KeyError, AttributeError, zipfile.BadZipFile, ElementTree.ParseError):
        return
    dc = "{http://purl.org/dc/elements/1.1/}"
    for ident in opf.iter(f"{dc}identifier"):
        scan_text(
            f"ISBN {ident.text or ''}" if re.fullmatch(r"[\dXx-]{10,17}", ident.text or "") else ident.text or "", info
        )
    if (t := opf.find(f".//{dc}title")) is not None and t.text:
        info.title = t.text.strip()
    if (a := opf.find(f".//{dc}creator")) is not None and a.text:
        info.author = a.text.strip()


def from_pdf(path: Path, info: LocalInfo) -> None:
    try:
        reader = PdfReader(str(path))
        info.pages = len(reader.pages)
        meta = reader.metadata
        if meta:
            title = (meta.title or "").strip()
            if len(title) > 5 and not title.lower().endswith((".pdf", ".doc", ".docx", ".tex", ".dvi")):
                info.title = title
            info.author = (meta.author or "").strip() or None
        for page in reader.pages[:PDF_PAGES_SCANNED]:
            scan_text(page.extract_text() or "", info)
    except Exception:  # noqa: BLE001 - pypdf raises many types on damaged files; a bad PDF just yields no hints
        return


def from_comic(path: Path, info: LocalInfo) -> None:
    """ComicInfo.xml (the ComicRack standard) inside a .cbz/.cbr: series, number, title, writer."""
    raw = None
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as zf:
                name = next((n for n in zf.namelist() if n.lower().endswith("comicinfo.xml")), None)
                raw = zf.read(name) if name else None
        elif shutil.which("bsdtar"):
            out = subprocess.run(  # noqa: S603
                ["bsdtar", "-xOf", str(path), "ComicInfo.xml"], capture_output=True, timeout=60, check=False
            )
            raw = out.stdout or None
        root = ElementTree.fromstring(raw) if raw else None
    except (OSError, KeyError, zipfile.BadZipFile, ElementTree.ParseError, subprocess.TimeoutExpired):
        return
    if root is None:
        return
    get = lambda tag: (root.findtext(tag) or "").strip() or None  # noqa: E731
    series, number, title = get("Series"), get("Number"), get("Title")
    info.title = " ".join(x for x in (series, f"T{number}" if number else None, title) if x) or None
    info.author = get("Writer")
    if info.title:
        info.found["comicinfo"] = "xml"


def extract(path: Path) -> LocalInfo:
    info = LocalInfo()
    if m := ARXIV_FILENAME.match(path.stem):
        info.arxiv_id, info.found["arxiv_id"] = m.group(1), "filename"
    suffix = path.suffix.lower()
    if suffix == ".epub":
        from_epub(path, info)
    elif suffix == ".pdf":
        from_pdf(path, info)
    elif suffix in (".cbz", ".cbr"):
        from_comic(path, info)
    return info
