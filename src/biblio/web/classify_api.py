"""Classification review API: assign categories by author or by selection.

Choices are persisted in manifest.db (classification.status = 'accepted', which
classify.py never overwrites) and mirrored into library.db so the UI updates at once.
Nothing is moved on disk here.
"""

import os
import sqlite3
import tomllib
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/classify")

UNDEFINED_GENRE = "Romans/_Genre-a-definir"
UNSORTED = "_A-classer"


def paths() -> tuple[Path, Path, Path]:
    data = Path(os.environ.get("BIBLIO_DATA", "data"))
    return data / "library.db", data / "manifest.db", Path(os.environ.get("BIBLIO_STRUCTURE", "structure.toml"))


def library_rw() -> sqlite3.Connection:
    lib, _, _ = paths()
    if not lib.exists():
        raise HTTPException(503, "Base absente (lancer build_db.py)")
    db = sqlite3.connect(lib, timeout=30)
    db.row_factory = sqlite3.Row
    return db


class Assignment(BaseModel):
    category: str = Field(min_length=1)
    author_key: str | None = None
    from_category: str = UNDEFINED_GENRE  # with author_key: only move works still in this category
    work_ids: list[int] = []


def ensure_classification(man: sqlite3.Connection, sha: str) -> None:
    """A classification row for every copied file of this content, so that an edit survives library.db rebuilds.

    Files never classified have no row, and build_db then falls back to the folder: an UPDATE of nothing is lost.
    """
    man.execute(
        """INSERT OR IGNORE INTO classification(path, category, source, status)
           SELECT path, '_A-classer', 'manual', 'proposed' FROM files WHERE sha1 = ? AND status = 'copied'""",
        (sha,),
    )


def valid_category(category: str) -> bool:
    return not category.startswith("/") and ".." not in category.split("/") and "\\" not in category


@router.get("/summary")
def summary() -> dict:
    db = library_rw()

    def count(category: str) -> int:
        return db.execute("SELECT count(*) FROM works WHERE category = ?", (category,)).fetchone()[0]

    return {"genre_undefined": count(UNDEFINED_GENRE), "unsorted": count(UNSORTED)}


@router.get("/targets")
def targets() -> list[str]:
    _, _, structure = paths()
    configured = tomllib.loads(structure.read_text(encoding="utf-8")).get("targets", []) if structure.exists() else []
    db = library_rw()
    used = [r[0] for r in db.execute("SELECT DISTINCT category FROM works")]
    return sorted({*configured, *used} - {UNDEFINED_GENRE, UNSORTED})


@router.get("/authors")
def authors(
    category: str = UNDEFINED_GENRE,
    q: str = "",
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> dict:
    """Authors still to place, with a genre suggested from their already-classified books."""
    db = library_rw()
    like = f"%{q.strip()}%"
    rows = db.execute(
        """SELECT w.author_key, min(w.author) AS author, count(*) AS n,
               (SELECT w2.category FROM works w2
                 WHERE w2.author_key = w.author_key AND w2.category LIKE 'Romans/%'
                   AND w2.category NOT IN (?, 'Romans/Autres')
                 GROUP BY w2.category ORDER BY count(*) DESC LIMIT 1) AS suggestion,
               group_concat(w.title, ' · ') AS sample
           FROM works w
           WHERE w.category = ? AND w.author_key IS NOT NULL AND w.author LIKE ?
           GROUP BY w.author_key ORDER BY n DESC, w.author_key LIMIT ? OFFSET ?""",
        (UNDEFINED_GENRE, category, like, limit, offset),
    ).fetchall()
    total = db.execute(
        "SELECT count(DISTINCT author_key) FROM works WHERE category = ? AND author_key IS NOT NULL AND author LIKE ?",
        (category, like),
    ).fetchone()[0]
    return {"total": total, "items": [{**dict(r), "sample": (r["sample"] or "")[:160]} for r in rows]}


@router.post("/assign")
def assign(body: Assignment) -> dict:
    if not valid_category(body.category):
        raise HTTPException(422, "Categorie invalide")
    if not body.author_key and not body.work_ids:
        raise HTTPException(422, "Indiquer author_key ou work_ids")

    lib = library_rw()
    if body.author_key:
        ids = [
            r[0]
            for r in lib.execute(
                "SELECT id FROM works WHERE author_key = ? AND category = ?", (body.author_key, body.from_category)
            )
        ]
    else:
        ids = body.work_ids
    if not ids:
        return {"updated_works": 0, "updated_files": 0}

    marks = ",".join("?" * len(ids))
    shas = [r[0] for r in lib.execute(f"SELECT sha1 FROM files WHERE work_id IN ({marks})", ids)]

    _, manifest, _ = paths()
    man = sqlite3.connect(manifest, timeout=60)
    try:
        man.execute("BEGIN IMMEDIATE")
        updated = 0
        for sha in shas:
            ensure_classification(man, sha)
            cur = man.execute(
                """UPDATE classification SET category = ?, status = 'accepted'
                   WHERE path IN (SELECT path FROM files WHERE sha1 = ? AND status = 'copied')""",
                (body.category, sha),
            )
            updated += cur.rowcount
        man.commit()
    except sqlite3.Error:
        man.rollback()
        raise
    finally:
        man.close()

    lib.execute(f"UPDATE works SET category = ? WHERE id IN ({marks})", [body.category, *ids])
    lib.execute(f"UPDATE search SET category = ? WHERE rowid IN ({marks})", [body.category, *ids])
    lib.commit()
    return {"updated_works": len(ids), "updated_files": updated}
