"""Manuals kept as one `.manuel.zip` (format pdfbundle): one book made of several PDF sections.

The archive holds a `manifest.json` (title, make, model, language, the sections with their labels) and the PDFs in
reading order. The library shows it as one book, the reader shows one section at a time, and an e-reader gets one PDF
with a bookmark per section (built once, kept in the conversion cache).
"""

import io
import json
import sqlite3
import zipfile
from collections.abc import Iterable
from pathlib import Path
from typing import IO

from pdfbundle import SUFFIX, Bundle, BundleError, is_bundle_name
from pypdf import PdfWriter

EXT = SUFFIX  # ".manuel.zip": the extension recorded for these books, never ".zip"
LABEL = "Manuel (PDF en sections)"
META_SCHEMA = """
CREATE TABLE IF NOT EXISTS bundle_meta (   -- manifest.json of each .manuel.zip, read once (the archive may be online-only)
    sha1 TEXT PRIMARY KEY, meta TEXT NOT NULL
);
"""
# Manuals that were split into files and now live in one archive (bundle_manuals.py). `bundles` holds the archives
# (one per group of files, like `merged` for the merged PDFs), `bundled` every original file and where it went.
BUNDLES_SCHEMA = """
CREATE TABLE IF NOT EXISTS bundles (
    rel_dir TEXT PRIMARY KEY, title TEXT NOT NULL, category TEXT NOT NULL, dest TEXT NOT NULL,
    sha1 TEXT NOT NULL, size INTEGER NOT NULL, parts INTEGER NOT NULL, created_at TEXT
);
CREATE TABLE IF NOT EXISTS bundled (
    path TEXT PRIMARY KEY,           -- files.path of the original chapter
    sha1 TEXT NOT NULL,
    rel_dir TEXT NOT NULL,           -- bundles.rel_dir: the archive that holds it
    part_file TEXT NOT NULL,         -- its name inside the archive
    removed_at TEXT                  -- set once the copy outside the archive has been deleted (--remove-originals)
);
CREATE INDEX IF NOT EXISTS idx_bundled_rel_dir ON bundled(rel_dir);
"""
READ_ERRORS = (BundleError, OSError, zipfile.BadZipFile, KeyError, ValueError)


def has_table(man: sqlite3.Connection, name: str) -> bool:
    return man.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (name,)).fetchone() is not None


def bundled_paths(man: sqlite3.Connection) -> set[str]:
    """Original paths of the files now inside an archive: never shown as books of their own."""
    return {r[0] for r in man.execute("SELECT path FROM bundled")} if has_table(man, "bundled") else set()


def split_name(name: str) -> tuple[str, str]:
    """('Nissan-D40', '.manuel.zip'), ('Dune', '.epub'): the suffix as written, a manual's double suffix kept whole."""
    if is_bundle_name(name):
        return name[: -len(EXT)], name[-len(EXT) :]
    path = Path(name)
    return path.stem, path.suffix


def ext_of(name: str | Path) -> str:
    """The book format of a file name, lower case: '.manuel.zip' for a manual in sections (a plain zip is '.zip')."""
    return split_name(Path(name).name)[1].lower()


def tagged(path: Path, tag: str) -> Path:
    """`dir/Name__tag.ext`: a free name next to a taken one, the extension (even '.manuel.zip') left intact."""
    stem, suffix = split_name(path.name)
    return path.with_name(f"{stem}__{tag}{suffix}")


def read_meta(path: Path) -> dict:
    """What the library needs from the manifest; raises BundleError (French message) on an unreadable archive."""
    with Bundle(path) as bundle:
        m = bundle.manifest
        return {
            "title": m.title,
            "make": m.make,
            "model": m.model,
            "language": m.language,
            "codes": list(m.codes),
            "sections": [{"file": p.file, "label": p.label, "size": p.size, "sha1": p.sha1} for p in m.parts],
        }


def cached_meta(man: sqlite3.Connection, sha1: str, path: Path) -> dict | None:
    """The manifest of an archive, from manifest.db when it was read before; None when it cannot be read."""
    man.executescript(META_SCHEMA)
    row = man.execute("SELECT meta FROM bundle_meta WHERE sha1 = ?", (sha1,)).fetchone()
    if row:
        return json.loads(row[0])
    try:
        meta = read_meta(path)
    except READ_ERRORS:
        return None
    remember(man, sha1, meta)
    return meta


def remember(man: sqlite3.Connection, sha1: str, meta: dict) -> None:
    man.executescript(META_SCHEMA)
    man.execute("INSERT OR REPLACE INTO bundle_meta(sha1, meta) VALUES (?, ?)", (sha1, json.dumps(meta)))
    man.commit()


def subjects_of(meta: dict) -> str | None:
    """Make, model and codes as the work's subjects (a JSON list, like the enrichment writes): searchable and shown."""
    words = [w for w in (meta.get("make"), meta.get("model"), *meta.get("codes", [])) if w]
    return json.dumps(words, ensure_ascii=False) if words else None


def sections(path: Path) -> list[dict]:
    return read_meta(path)["sections"]


def section_bytes(path: Path, index: int) -> bytes:
    """The PDF of one section (0 = the first in reading order); IndexError when there is no such section."""
    with Bundle(path) as bundle:
        if not 0 <= index < len(bundle.parts):
            raise IndexError(index)
        return bundle.read(bundle.parts[index].file)


def write_pdf(items: Iterable[tuple[str | IO[bytes], str]], target: Path) -> Path:
    """One PDF from (PDF path or stream, bookmark label) pairs in reading order; written atomically."""
    writer = PdfWriter()
    try:
        for source, label in items:
            writer.append(source, outline_item=label)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".partial")
        try:
            with tmp.open("wb") as fh:
                writer.write(fh)
            tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)
    finally:
        writer.close()
    return target


def to_pdf(source: Path, target: Path) -> Path:
    """The whole manual as one PDF, one bookmark per section (kept at `target`, reused when it exists)."""
    if target.is_file():
        return target
    with Bundle(source) as bundle:
        return write_pdf(((io.BytesIO(bundle.read(p.file)), p.label) for p in bundle.parts), target)


def convert_target(data: Path, sha1: str) -> Path:
    return data / "cache" / "convert" / f"{sha1}.pdf"
