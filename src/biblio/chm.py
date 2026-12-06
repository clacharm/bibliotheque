"""Read CHM books (compiled Windows help, many old technical books).

A CHM is unpacked once with 7-Zip into the cache (by SHA1), then served as a small web site. The table of contents is
the `.hhc` file of the book. Scripts inside the pages are never run: the reader shows them in a sandboxed frame and the
server adds a Content-Security-Policy to every file.
"""

import html
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

TIMEOUT = 300
MISSING = "7-Zip n'est pas installé (brew install p7zip ; sous Fedora : dnf install p7zip p7zip-plugins)."
PAGE_SUFFIXES = (".htm", ".html")


class ChmError(Exception):
    """The book cannot be read; the message is meant for the reader."""


def _seven_zip() -> str:
    found = shutil.which("7zz") or shutil.which("7z") or shutil.which("7za")
    if not found:
        raise ChmError(MISSING)
    return found


def extract(path: Path, cache: Path, sha1: str) -> Path:
    """The unpacked book (done once). The folder appears at its final place only when 7-Zip has succeeded."""
    site = cache / "chm" / sha1[:2] / sha1
    if site.is_dir():
        return site
    tmp = site.with_name(site.name + ".part")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    try:
        done = subprocess.run(  # noqa: S603
            [_seven_zip(), "x", "-y", "-bd", f"-o{tmp}", str(path)], capture_output=True, timeout=TIMEOUT, check=False
        )
    except subprocess.TimeoutExpired as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        raise ChmError("Ce livre met trop de temps à s'ouvrir.") from exc
    if done.returncode != 0 or not any(tmp.rglob("*")):
        shutil.rmtree(tmp, ignore_errors=True)
        raise ChmError("Ce fichier CHM est illisible.")
    for link in [p for p in tmp.rglob("*") if p.is_symlink()]:
        link.unlink()  # nothing inside an unpacked book may point outside of it
    tmp.rename(site)
    return site


def decode(raw: bytes) -> str:
    for encoding in ("utf-8", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace")


class ContentsParser(HTMLParser):
    """The .hhc file: nested <ul> lists of <object type="text/sitemap"> with Name and Local parameters."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[dict] = []
        self.depth = 0
        self.current: dict | None = None

    def handle_starttag(self, tag, attrs):  # noqa: ANN001
        a = {k.lower(): v or "" for k, v in attrs}
        if tag == "ul":
            self.depth += 1
        elif tag == "object" and a.get("type", "").lower() == "text/sitemap":
            self.current = {"title": "", "path": "", "level": max(self.depth - 1, 0)}
        elif tag == "param" and self.current is not None:
            name, value = a.get("name", "").lower(), html.unescape(a.get("value", ""))
            if name == "name" and not self.current["title"]:
                self.current["title"] = value.strip()
            elif name == "local" and not self.current["path"]:
                self.current["path"] = value.strip().split("#")[0]

    def handle_endtag(self, tag):  # noqa: ANN001
        if tag == "ul":
            self.depth = max(self.depth - 1, 0)
        elif tag == "object" and self.current is not None:
            if self.current["title"]:
                self.items.append(self.current)
            self.current = None


def contents(site: Path) -> list[dict]:
    """Table of contents: [{title, path, level}] in reading order (empty when the book has none)."""
    hhc = next((p for p in sorted(site.rglob("*")) if p.suffix.lower() == ".hhc"), None)
    if hhc is None:
        return []
    parser = ContentsParser()
    parser.feed(decode(hhc.read_bytes()))
    return parser.items


def resolve(site: Path, rel: str) -> Path | None:
    """A file of the unpacked book. The names inside a CHM ignore case, so the lookup does too."""
    base = site.resolve()
    parts = [p for p in re.split(r"[\\/]+", rel) if p and p != "."]
    if not parts or ".." in parts:
        return None
    current = base
    for part in parts:
        if not current.is_dir():
            return None
        match = current / part
        if not match.exists():
            wanted = part.lower()
            match = next((c for c in current.iterdir() if c.name.lower() == wanted), None)
            if match is None:
                return None
        current = match
    full = current.resolve()
    return full if full.is_file() and full.is_relative_to(base) else None


def start_page(site: Path, items: list[dict]) -> str | None:
    """Where to open the book: the first entry of its contents, else its first page."""
    for item in items:
        if item["path"] and resolve(site, item["path"]):
            return item["path"]
    first = next((p for p in sorted(site.rglob("*")) if p.suffix.lower() in PAGE_SUFFIXES), None)
    return first.relative_to(site).as_posix() if first else None
