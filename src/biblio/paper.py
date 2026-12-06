"""Books on paper: a flag on a digital book ("I also have it on paper") and books that exist on paper only.

manifest.db keeps both (library.db is rebuilt from it):
  paper_files  sha1 of a digital file -> where the paper copy is; the work of that file is "papier"
  paper_books  books without any file: status 'papier' (owned) or 'souhaite' (wished), shown as works `paper|<id>`
"""

import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_files (sha1 TEXT PRIMARY KEY, location TEXT);
CREATE TABLE IF NOT EXISTS paper_books (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL, author TEXT, category TEXT NOT NULL DEFAULT '_A-classer',
    series TEXT, series_index INTEGER,
    year INTEGER, publisher TEXT, language TEXT, isbn TEXT, summary TEXT, subjects TEXT,
    location TEXT, status TEXT NOT NULL DEFAULT 'papier',  -- papier | souhaite
    added_at TEXT DEFAULT (datetime('now'))
);
"""
BOOK_FIELDS = (
    "title", "author", "category", "series", "series_index", "year", "publisher", "language", "isbn", "summary",
    "subjects", "location", "status",
)  # fmt: skip
# library.db work column -> paper_books column
COLUMN_OF = {"paper_location": "location"}


def is_paper_key(key: str) -> bool:
    return key.startswith("paper|")


def paper_id(key: str) -> int:
    return int(key.split("|", 1)[1])


def set_flag(man: sqlite3.Connection, shas: list[str], on: bool, location: str | None = None) -> None:
    for sha in shas:
        if on:
            man.execute("INSERT OR REPLACE INTO paper_files(sha1, location) VALUES (?, ?)", (sha, location))
        else:
            man.execute("DELETE FROM paper_files WHERE sha1 = ?", (sha,))


def update_book(man: sqlite3.Connection, book_id: int, values: dict) -> None:
    """Write fields of a paper-only book; keys are work fields (paper_location, wish are translated)."""
    cols = {}
    for k, v in values.items():
        if k == "wish":
            cols["status"] = "souhaite" if v else "papier"
        elif k in COLUMN_OF:
            cols[COLUMN_OF[k]] = v
        elif k in BOOK_FIELDS and k != "status":
            cols[k] = v
    if cols:
        man.execute(
            f"UPDATE paper_books SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?", [*cols.values(), book_id]
        )
