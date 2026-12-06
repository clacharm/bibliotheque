"""What the EPUB files say about themselves versus what the library records: a cache of the OPF metadata, and the
`works.meta_diff` flag shown as the « différent » badge.

The identity of a file in the library is its hash when it came in (`files.sha1`). Writing metadata into an EPUB changes
its bytes but not that identity: every table keyed by it (classification, enrichment, covers, hidden files) keeps
working, and a copy of the original file still matches it when it is dropped in the inbox again.
"""

import json
import sqlite3
from pathlib import Path

from biblio import epub_meta
from biblio.epub_meta import MetaError

SCHEMA = """
CREATE TABLE IF NOT EXISTS epub_state (
    sha1 TEXT PRIMARY KEY,      -- identity of the file (hash when it entered the library)
    opf TEXT,                   -- JSON of what the EPUB says (epub_meta.read_meta), NULL when unreadable
    error TEXT,
    checked_size INTEGER, checked_mtime REAL, checked_at TEXT,
    written_at TEXT, backup TEXT
);
"""
BASE_COLUMNS = (
    "w.id, w.title, w.author, w.year, w.publisher, w.language, w.isbn, w.summary, w.subjects, w.series, w.series_index"
)


def ensure_library(lib: sqlite3.Connection) -> None:
    """Older library.db files lack the flag: add it (a rebuild creates it too)."""
    if "meta_diff" not in {r[1] for r in lib.execute("PRAGMA table_info(works)")}:
        lib.execute("ALTER TABLE works ADD COLUMN meta_diff INTEGER NOT NULL DEFAULT 0")
        lib.commit()


def base_of(row: sqlite3.Row | dict) -> dict:
    """The library's record of a book, in the shape epub_meta compares and writes."""
    subjects = row["subjects"]
    try:
        subjects = json.loads(subjects) if isinstance(subjects, str) else (subjects or [])
    except ValueError:
        subjects = []
    return {
        "title": row["title"], "author": row["author"], "year": row["year"], "publisher": row["publisher"],
        "language": row["language"], "isbn": row["isbn"], "summary": row["summary"], "subjects": subjects,
        "series": row["series"], "series_index": row["series_index"],
    }  # fmt: skip


def stat_key(path: Path) -> tuple[int, float] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_size, st.st_mtime


def read_into_cache(man: sqlite3.Connection, sha1: str, path: Path, written: bool = False) -> dict | None:
    """Read the EPUB's metadata and remember it; None when the book cannot be read."""
    key = stat_key(path)
    if key is None:
        return None
    try:
        meta, error = epub_meta.read_meta(path), None
    except MetaError as exc:
        meta, error = None, str(exc)
    man.execute(
        """INSERT INTO epub_state(sha1, opf, error, checked_size, checked_mtime, checked_at, written_at)
           VALUES (?, ?, ?, ?, ?, datetime('now'), CASE WHEN ? THEN datetime('now') END)
           ON CONFLICT(sha1) DO UPDATE SET opf = excluded.opf, error = excluded.error, checked_size = excluded.checked_size,
               checked_mtime = excluded.checked_mtime, checked_at = excluded.checked_at,
               written_at = CASE WHEN ? THEN datetime('now') ELSE epub_state.written_at END""",
        (sha1, json.dumps(meta) if meta else None, error, key[0], key[1], written, written),
    )
    man.commit()
    return meta


def refresh_flags(lib: sqlite3.Connection, man: sqlite3.Connection, work_ids: list[int] | None = None) -> int:
    """Set `works.meta_diff` from the cached EPUB metadata; returns how many books are flagged."""
    ensure_library(lib)
    man.executescript(SCHEMA)
    cached = {r[0]: json.loads(r[1]) for r in man.execute("SELECT sha1, opf FROM epub_state WHERE opf IS NOT NULL")}
    where, params = "", []
    if work_ids:
        where, params = f" AND w.id IN ({','.join('?' * len(work_ids))})", list(work_ids)
    flagged: dict[int, bool] = {}
    cursor = lib.cursor()
    cursor.row_factory = sqlite3.Row  # the caller's connection may return plain tuples
    for r in cursor.execute(
        f"SELECT {BASE_COLUMNS}, f.sha1 AS file_sha FROM works w JOIN files f ON f.work_id = w.id WHERE f.ext = '.epub'{where}",
        params,
    ):
        epub = cached.get(r["file_sha"])
        if epub is not None:
            flagged[r["id"]] = flagged.get(r["id"], False) or bool(epub_meta.differences(base_of(r), epub))
    for wid, differs in flagged.items():
        lib.execute("UPDATE works SET meta_diff = ? WHERE id = ?", (int(differs), wid))
    lib.commit()
    return sum(flagged.values())
