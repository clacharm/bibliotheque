"""Books on paper: add a book that has no file, look for the digital book it may be, remove a paper-only book."""

import csv
import io
import sqlite3

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator

from biblio import paper, series
from biblio.build_db import author_key, normalize, refresh_work_authors
from biblio.web.classify_api import library_rw, paths, valid_category

router = APIRouter(prefix="/api/paper")


def manifest() -> sqlite3.Connection:
    _, man, _ = paths()
    db = sqlite3.connect(man, timeout=60)
    db.row_factory = sqlite3.Row
    db.executescript(paper.SCHEMA)
    return db


class NewBook(BaseModel):
    title: str = Field(min_length=1)
    author: str | None = None
    category: str = "_A-classer"
    series: str | None = None
    series_index: float | None = Field(default=None, ge=0, le=100000)

    @field_validator("series_index")
    @classmethod
    def tidy_index(cls, value: float | None) -> float | None:
        return None if value is None else series.number(value)
    year: int | None = None
    location: str | None = None  # shelf, box, lent to...
    wish: bool = False  # wished, not owned


@router.get("/matches")
def matches(title: str, author: str = "") -> dict:
    """Digital books that look like this one: tick "papier" on them rather than adding a second entry."""
    lib = library_rw()
    needle, akey = normalize(title), author_key(author or None)
    out = []
    for r in lib.execute("SELECT id, title, author, author_key, paper FROM works WHERE key NOT LIKE 'paper|%'"):
        t = normalize(r["title"])
        if (
            needle
            and (needle == t or (len(needle) > 6 and (needle in t or t in needle)))
            and (not akey or not r["author_key"] or akey == r["author_key"])
        ):
            out.append({"id": r["id"], "title": r["title"], "author": r["author"], "paper": bool(r["paper"])})
        if len(out) >= 10:
            break
    return {"items": out}


@router.get("/wishlist")
def wishlist(format: str = "csv") -> Response:
    """The wished books, to take shopping: csv (spreadsheet), txt (plain list) or md."""
    if format not in ("csv", "txt", "md"):
        raise HTTPException(422, "Format : csv, txt ou md")
    rows = (
        library_rw()
        .execute(
            """SELECT author, title, series, series_index, year, category FROM works WHERE wish = 1
           ORDER BY coalesce(author, '~') COLLATE NOCASE, series, series_index, title COLLATE NOCASE"""
        )
        .fetchall()
    )
    if format == "csv":
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["Auteur", "Titre", "Série", "N°", "Année", "Rayon"])
        writer.writerows(
            [
                [
                    r["author"] or "",
                    r["title"],
                    r["series"] or "",
                    r["series_index"] or "",
                    r["year"] or "",
                    r["category"],
                ]
                for r in rows
            ]
        )
        body = "\ufeff" + out.getvalue()  # BOM: spreadsheets read the accents
        media = "text/csv; charset=utf-8"
    else:
        lines = []
        for r in rows:
            vol = (
                f" ({r['series']}, tome {r['series_index']})"
                if r["series"] and r["series_index"]
                else f" ({r['series']})"
                if r["series"]
                else ""
            )
            lines.append(f"{r['author'] + ' — ' if r['author'] else ''}{r['title']}{vol}")
        body = ("\n".join(f"- {x}" for x in lines) if format == "md" else "\n".join(lines)) + "\n"
        media = "text/plain; charset=utf-8"
    return Response(
        body, media_type=media, headers={"Content-Disposition": f'attachment; filename="liste-de-souhaits.{format}"'}
    )


@router.post("")
def create(body: NewBook) -> dict:
    if not valid_category(body.category):
        raise HTTPException(422, "Categorie invalide")
    title = body.title.strip()
    man = manifest()
    try:
        man.execute("BEGIN IMMEDIATE")
        cur = man.execute(
            """INSERT INTO paper_books(title, author, category, series, series_index, year, location, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                title,
                (body.author or "").strip() or None,
                body.category,
                (body.series or "").strip() or None,
                body.series_index if body.series else None,
                body.year,
                (body.location or "").strip() or None,
                "souhaite" if body.wish else "papier",
            ),
        )
        book_id = cur.lastrowid
        man.commit()
    finally:
        man.close()
    lib = library_rw()
    name = (body.author or "").strip() or None
    sname = (body.series or "").strip() or None
    lcur = lib.execute(
        """INSERT INTO works(key, title, author, author_key, category, year, series, series_index, series_key,
               paper, paper_location, wish)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (f"paper|{book_id}", title, name, author_key(name) or None, body.category, body.year, sname,
         body.series_index if sname else None, f"~|{series.fold(sname)}" if sname else None,
         int(not body.wish), (body.location or "").strip() or None, int(body.wish)),
    )  # fmt: skip
    refresh_work_authors(lib, lcur.lastrowid, name)
    lib.execute(
        "INSERT INTO search(rowid, title, author, category, filenames, extra) VALUES (?, ?, ?, ?, '', '')",
        (lcur.lastrowid, title, name or "", body.category),
    )
    lib.commit()
    return {"id": lcur.lastrowid}


@router.delete("/{work_id}")
def remove(work_id: int) -> dict:
    """Forget a paper-only book (digital books are never deleted here)."""
    lib = library_rw()
    row = lib.execute("SELECT key FROM works WHERE id = ?", (work_id,)).fetchone()
    if row is None or not paper.is_paper_key(row["key"]):
        raise HTTPException(404, "Livre papier introuvable")
    man = manifest()
    try:
        man.execute("DELETE FROM paper_books WHERE id = ?", (paper.paper_id(row["key"]),))
        man.commit()
    finally:
        man.close()
    for table, col in (("work_authors", "work_id"), ("works", "id")):
        lib.execute(f"DELETE FROM {table} WHERE {col} = ?", (work_id,))
    lib.execute("DELETE FROM search WHERE rowid = ?", (work_id,))
    lib.commit()
    return {"ok": True}
