"""Edit a work's metadata and consolidate it with online sources.

Edits are written to manifest.db (the source of truth), so they survive library.db rebuilds:
  title / author / category -> `classification` rows (status 'accepted'), as in the Classer page
  other metadata            -> `enrichment` rows (status 'accepted', source 'manual')
and are mirrored into library.db so the UI shows them immediately.
"""

import json
import sqlite3
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, field_validator

from biblio import enrich, identifiers, paper, settings
from biblio import series as series_mod
from biblio.build_db import author_key, refresh_work_authors, work_key
from biblio.web import enrich_api
from biblio.web.classify_api import ensure_classification, library_rw, paths, valid_category

router = APIRouter(prefix="/api/works")

TEXT_FIELDS = ("author", "publisher", "isbn", "language", "summary", "doi", "arxiv_id", "paper_location")
META_FIELDS = ("year", "publisher", "isbn", "language", "summary", "subjects", "doi", "arxiv_id")


class WorkEdit(BaseModel):
    title: str | None = Field(default=None, min_length=1)
    author: str | None = None
    category: str | None = None
    year: int | None = None
    publisher: str | None = None
    isbn: str | None = None
    language: str | None = None
    summary: str | None = None
    subjects: list[str] | None = None
    doi: str | None = None
    arxiv_id: str | None = None
    series: str | None = None
    series_index: float | None = Field(default=None, ge=0, le=100000)

    @field_validator("series_index")
    @classmethod
    def tidy_index(cls, value: float | None) -> float | None:
        return None if value is None else series_mod.number(value)
    paper: bool | None = None  # I also have it on paper (digital books); paper-only books keep it
    paper_location: str | None = None
    wish: bool | None = None  # paper-only books: wished, not owned


SERIES_SCHEMA = """
CREATE TABLE IF NOT EXISTS series_overrides (
    sha1 TEXT PRIMARY KEY, series TEXT, series_index INTEGER  -- series NULL: this book belongs to no series
);
"""


def store_series(man: sqlite3.Connection, sha: str, name: str | None, index: int | None) -> None:
    """Remember a hand-set series (or 'no series') for a file; build_db honours it at every rebuild."""
    man.execute(
        "INSERT OR REPLACE INTO series_overrides(sha1, series, series_index) VALUES (?, ?, ?)", (sha, name, index)
    )


def mirror_series(lib: sqlite3.Connection, work_id: int, name: str | None, index: int | None) -> None:
    key = f"~|{series_mod.fold(name)}" if name else None
    lib.execute(
        "UPDATE works SET series = ?, series_index = ?, series_key = ? WHERE id = ?",
        (name, index if name else None, key, work_id),
    )
    series_mod.unify_series_keys(lib)


def blank_to_none(value: str | None) -> str | None:
    return (value or "").strip() or None


REWORK_SCHEMA = """
CREATE TABLE IF NOT EXISTS rework_files (sha1 TEXT PRIMARY KEY, noted_at TEXT DEFAULT (datetime('now')));
"""


class ReworkBody(BaseModel):
    file_id: int
    on: bool = True


@router.post("/rework")
def rework(body: ReworkBody) -> dict:
    """Flag (or unflag) a file as to be reworked: badly converted, misspelt, to repair with the EPUB tools."""
    lib = library_rw()
    row = lib.execute("SELECT sha1, work_id FROM files WHERE id = ?", (body.file_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Fichier introuvable")
    _, manifest, _ = paths()
    man = sqlite3.connect(manifest, timeout=60)
    man.executescript(REWORK_SCHEMA)
    try:
        if body.on:
            man.execute("INSERT OR IGNORE INTO rework_files(sha1) VALUES (?)", (row["sha1"],))
        else:
            man.execute("DELETE FROM rework_files WHERE sha1 = ?", (row["sha1"],))
        man.commit()
    finally:
        man.close()
    flagged = (
        any(r[0] == row["sha1"] for r in lib.execute("SELECT sha1 FROM files WHERE work_id = ?", (row["work_id"],)))
        and body.on
    )
    others = [
        r[0]
        for r in lib.execute("SELECT sha1 FROM files WHERE work_id = ? AND sha1 != ?", (row["work_id"], row["sha1"]))
    ]
    man = sqlite3.connect(manifest, timeout=60)
    try:
        still = bool(others) and bool(
            man.execute(f"SELECT 1 FROM rework_files WHERE sha1 IN ({','.join('?' * len(others))})", others).fetchone()
        )
    finally:
        man.close()
    lib.execute("UPDATE works SET rework = ? WHERE id = ?", (int(flagged or still), row["work_id"]))
    lib.commit()
    return {"ok": True, "rework": bool(flagged or still)}


@router.patch("/{work_id}")
def edit_work(work_id: int, body: WorkEdit) -> dict:
    sent = body.model_fields_set
    lib = library_rw()
    work = lib.execute(
        "SELECT id, key, title, author, category, series, series_index, paper FROM works WHERE id = ?", (work_id,)
    ).fetchone()
    if work is None:
        raise HTTPException(404, "Oeuvre introuvable")
    if "title" in sent and body.title is None:
        raise HTTPException(422, "Le titre ne peut pas etre vide")
    if "category" in sent and not (body.category and valid_category(body.category)):
        raise HTTPException(422, "Categorie invalide")

    new_series = blank_to_none(body.series) if "series" in sent else work["series"]
    new_index = (body.series_index if "series_index" in sent else work["series_index"]) if new_series else None
    series_changed = (new_series, new_index) != (work["series"], work["series_index"])

    values: dict = {}
    for name in sent - {"series", "series_index"}:
        v = getattr(body, name)
        if name in TEXT_FIELDS:
            v = blank_to_none(v)
        elif name == "subjects":
            v = [x.strip() for x in v or [] if x.strip()] or None
        values[name] = v
    shas = [r[0] for r in lib.execute("SELECT sha1 FROM files WHERE work_id = ?", (work_id,))]

    _, manifest, _ = paths()
    man = sqlite3.connect(manifest, timeout=60)
    man.executescript(
        enrich.SCHEMA + SERIES_SCHEMA + paper.SCHEMA
    )  # before BEGIN: executescript commits any open transaction
    try:
        man.execute("BEGIN IMMEDIATE")
        if paper.is_paper_key(work["key"]):  # a book without file: its fields live in paper_books
            fields = {k: v for k, v in values.items() if k not in ("paper",)}
            if series_changed:
                fields |= {"series": new_series, "series_index": new_index}
            paper.update_book(man, paper.paper_id(work["key"]), fields)
            if "wish" in values:
                values["paper"] = int(not values["wish"])  # owned on paper unless it is only wished
        elif "paper" in values or "paper_location" in values:
            on = bool(values["paper"]) if "paper" in values else bool(work["paper"])
            paper.set_flag(man, shas, on, values.get("paper_location") if on else None)
        for sha in shas:
            if series_changed:
                store_series(man, sha, new_series, new_index)
            cls = {k: values[k] for k in ("title", "author", "category") if k in values}
            if cls:
                ensure_classification(man, sha)
                sets = ", ".join(f"{k} = ?" for k in cls) + ", status = 'accepted'"
                man.execute(
                    f"UPDATE classification SET {sets}"
                    " WHERE path IN (SELECT path FROM files WHERE sha1 = ? AND status = 'copied')",
                    [*cls.values(), sha],
                )
            meta = {k: values[k] for k in META_FIELDS if k in values}
            if meta or "title" in values or "author" in values:
                manual_enrichment(man, sha, meta, values)
        man.commit()
    except sqlite3.Error as exc:
        man.rollback()
        raise HTTPException(500, f"Base du manifeste : {exc}") from exc
    finally:
        man.close()

    if values:
        mirror_to_library(lib, work, values)
    if series_changed:
        mirror_series(lib, work_id, new_series, new_index)
        lib.commit()
    return {"updated": sorted([*values, *(["series"] if series_changed else [])])}


def manual_enrichment(man: sqlite3.Connection, sha: str, meta: dict, values: dict) -> None:
    row = man.execute("SELECT * FROM enrichment WHERE sha1 = ?", (sha,)).fetchone()
    cols = [d[0] for d in man.execute("SELECT * FROM enrichment LIMIT 0").description]
    current = dict(zip(cols, row, strict=True)) if row else {"sha1": sha}
    current.update({k: (json.dumps(v) if k == "subjects" and v is not None else v) for k, v in meta.items()})
    if values.get("author"):
        current["authors"] = json.dumps([values["author"]])
    if values.get("title"):
        current["title"] = values["title"]
    current.update(status="accepted", source="manual", confidence=1.0)
    names = list(current)
    man.execute(
        f"INSERT OR REPLACE INTO enrichment({', '.join(names)}, fetched_at) "
        f"VALUES ({', '.join('?' * len(names))}, datetime('now'))",
        [current[n] for n in names],
    )


def mirror_to_library(lib: sqlite3.Connection, work: sqlite3.Row, values: dict) -> None:
    sets, params = [], []
    for name, v in values.items():
        sets.append(f"{name} = ?")
        params.append(json.dumps(v) if name == "subjects" and v is not None else v)
    if "author" in values:
        sets.append("author_key = ?")
        params.append(author_key(values["author"]) or None)
        refresh_work_authors(lib, work["id"], values["author"])
    if sets:
        lib.execute(f"UPDATE works SET {', '.join(sets)} WHERE id = ?", [*params, work["id"]])
    # Keep the grouping key coherent, unless another work already owns it (a rebuild will merge them).
    new_key = work_key(values.get("author", work["author"]), values.get("title", work["title"]))
    if new_key != work["key"] and not lib.execute("SELECT 1 FROM works WHERE key = ?", (new_key,)).fetchone():
        lib.execute("UPDATE works SET key = ? WHERE id = ?", (new_key, work["id"]))
    w = lib.execute(
        "SELECT title, author, category, summary, subjects, publisher FROM works WHERE id = ?", (work["id"],)
    ).fetchone()
    lib.execute(
        "UPDATE search SET title = ?, author = ?, category = ?, extra = ? WHERE rowid = ?",
        (
            w["title"],
            w["author"] or "",
            w["category"],
            " ".join(x for x in (w["summary"], w["subjects"], w["publisher"]) if x),
            work["id"],
        ),
    )
    lib.commit()


class LookupRequest(BaseModel):
    title: str | None = None
    author: str | None = None
    isbn: str | None = None
    doi: str | None = None
    arxiv_id: str | None = None
    kind: str = Field("book", pattern="^(book|article|comic|manga)$")


@router.post("/{work_id}/lookup")
def lookup_work(work_id: int, body: LookupRequest) -> dict:
    lib = library_rw()
    work = lib.execute("SELECT title, author FROM works WHERE id = ?", (work_id,)).fetchone()
    if work is None:
        raise HTTPException(404, "Oeuvre introuvable")
    info = identifiers.LocalInfo()
    files = lib.execute(
        "SELECT path FROM files WHERE work_id = ? ORDER BY CASE ext WHEN '.epub' THEN 0 WHEN '.pdf' THEN 1 ELSE 2 END",
        (work_id,),
    ).fetchall()
    if files and Path(files[0]["path"]).is_file():
        info = identifiers.extract(Path(files[0]["path"]))
    info.title = info.author = None  # the values typed in the form drive the search
    if body.isbn and (isbn := identifiers.valid_isbn(body.isbn)):
        info.isbn = identifiers.isbn13(isbn)
    if body.doi:
        info.doi = body.doi.strip()
    if body.arxiv_id:
        info.arxiv_id = body.arxiv_id.strip()
    stored = settings.load_keys()
    keys = {
        "google": stored.get("googlebooks", ""),
        "openalex": stored.get("openalex", ""),
        "comicvine": stored.get("comicvine", ""),
    }
    res = enrich.lookup(
        enrich_api.make_http(),
        info,
        body.title or work["title"],
        body.author or work["author"],
        keys,
        body.kind == "article",
        body.kind if body.kind in ("comic", "manga") else None,
    )
    return {
        "failed": res.failed,
        "ids": {"isbn": info.isbn, "doi": info.doi, "arxiv_id": info.arxiv_id},
        "candidates": [c.__dict__ for c in res.candidates],
    }
