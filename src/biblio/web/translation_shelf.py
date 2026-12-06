"""A translation put on the library's shelves, next to its original.

The original is found in library.db by the path the project was made from (or the file's fingerprint): its record
gives the EPUB its series, year and subjects, and the translation its place (same category, same author folder).
The translation is a work of its own ("Title — traduction"), in the same series, in French. Putting it again (after
corrections) replaces the same file: `library.json` in the project folder remembers where each version went.

What library.db is rebuilt from (manifest.db) gets the classification, the series and the language as well, so a
rebuild keeps the book where it was put.
"""

import hashlib
import json
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

from fastapi import HTTPException

from biblio import enrich, epubfix, translate
from biblio.build_db import author_key, refresh_work_authors, work_key
from biblio.filenames import target_name
from biblio.web.classify_api import UNSORTED, library_rw, paths
from biblio.web.import_api import destination, library_dir
from biblio.web.works_api import SERIES_SCHEMA, mirror_series, store_series

RECORD = "library.json"  # its name is reserved: no version can be called "library"


def sha1_of(path: Path) -> str:
    return hashlib.sha1(path.read_bytes()).hexdigest()


def original_of(book: dict) -> dict | None:
    """The library's record of the book a project was made from, or None (no library, or a book from elsewhere)."""
    lib_path, _, _ = paths()
    if not lib_path.exists():
        return None
    db = sqlite3.connect(f"file:{lib_path}?mode=ro", uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    source = book.get("source") or ""
    try:
        row = db.execute(
            "SELECT w.* FROM works w JOIN files f ON f.work_id = w.id WHERE f.path = ?", (source,)
        ).fetchone()
        if row is None:
            row = db.execute(
                "SELECT w.* FROM works w JOIN files f ON f.work_id = w.id JOIN origins o ON o.sha1 = f.sha1 "
                "WHERE o.path = ?",
                (source,),
            ).fetchone()
        if row is None and source and Path(source).is_file():
            row = db.execute(
                "SELECT w.* FROM works w JOIN files f ON f.work_id = w.id WHERE f.sha1 = ?", (sha1_of(Path(source)),)
            ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        db.close()
    return dict(row) if row else None


def records(project: Path) -> dict:
    path = project / RECORD
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def shelve(epub: Path, title: str, book: dict, original: dict | None, project: Path, key: str) -> dict:
    """Copy the exported EPUB into the library and show it there; `key` names the version and layout."""
    root = library_dir()
    if not root.parent.is_dir():
        raise HTTPException(503, f"Disque de la bibliothèque absent : {root.parent}")
    original = original or {}
    author = original.get("author") or book.get("author") or None
    category = original.get("category") or UNSORTED
    series, index = original.get("series"), original.get("series_index")
    year = original.get("year")
    sha, size = sha1_of(epub), epub.stat().st_size
    known = records(project)
    previous = known.get(key)

    lib = library_rw()
    try:
        row = (
            lib.execute("SELECT id, work_id FROM files WHERE path = ?", (previous["path"],)).fetchone()
            if previous
            else None
        )
        if row:
            dest, work_id = Path(previous["path"]), row["work_id"]
        else:
            name = target_name(author, title, series, index, ".epub")
            dest, work_id = destination(root, category, author, name, sha), None
        dest.parent.mkdir(parents=True, exist_ok=True)
        partial = dest.with_name(dest.name + ".partial")
        shutil.copyfile(epub, partial)
        partial.replace(dest)
        if row:
            lib.execute("UPDATE files SET sha1 = ?, size = ? WHERE id = ?", (sha, size, row["id"]))
        else:
            found = lib.execute("SELECT id FROM works WHERE key = ?", (work_key(author, title),)).fetchone()
            if found:  # the same title already there (another version): one more file of that work
                work_id = found["id"]
                lib.execute("UPDATE search SET filenames = filenames || ' ' || ? WHERE rowid = ?", (dest.name, work_id))
            else:
                work_id = lib.execute(
                    "INSERT INTO works(key, title, author, author_key, category) VALUES (?, ?, ?, ?, ?)",
                    (work_key(author, title), title, author, author_key(author) or None, category),
                ).lastrowid
                refresh_work_authors(lib, work_id, author)
                lib.execute(
                    "INSERT INTO search(rowid, title, author, category, filenames) VALUES (?, ?, ?, ?, ?)",
                    (work_id, title, author or "", category, dest.name),
                )
            lib.execute(
                "INSERT INTO files(work_id, sha1, ext, size, path) VALUES (?, ?, '.epub', ?, ?)",
                (work_id, sha, size, str(dest)),
            )
        lib.execute("UPDATE works SET language = 'fr', year = coalesce(year, ?) WHERE id = ?", (year, work_id))
        if series and original.get("series_key"):  # the original's own series, whatever its key
            lib.execute(
                "UPDATE works SET series = ?, series_index = ?, series_key = ? WHERE id = ?",
                (series, index, original["series_key"], work_id),
            )
        elif series:
            mirror_series(lib, work_id, series, index)
        lib.commit()
        series_key = lib.execute("SELECT series_key FROM works WHERE id = ?", (work_id,)).fetchone()["series_key"]
    finally:
        lib.close()

    lib_path, manifest, _ = paths()
    epubfix.register(lib_path.parent, dest, category, author or "", title, source="translation")
    man = sqlite3.connect(manifest, timeout=120)
    try:
        man.executescript(SERIES_SCHEMA + enrich.SCHEMA)
        if previous and previous.get("sha1") and previous["sha1"] != sha:  # the file it replaces is gone
            man.execute("DELETE FROM series_overrides WHERE sha1 = ?", (previous["sha1"],))
            man.execute("DELETE FROM enrichment WHERE sha1 = ?", (previous["sha1"],))
        if series:
            store_series(man, sha, series, index)
        man.execute(
            "INSERT OR REPLACE INTO enrichment(sha1, status, source, kind, language, year, fetched_at) "
            "VALUES (?, 'accepted', 'translation', 'book', 'fr', ?, datetime('now'))",
            (sha, year),
        )
        man.commit()
    finally:
        man.close()

    known[key] = {
        "path": str(dest),
        "sha1": sha,
        "work_id": work_id,
        "at": datetime.now().isoformat(timespec="seconds"),
    }
    translate.write_json(project / RECORD, known)
    return {"work_id": work_id, "path": str(dest), "updated": bool(row), "series_key": series_key, "title": title}
