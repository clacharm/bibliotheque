"""Merge books that are the same work: compare their metadata field by field, keep one value for each, keep some files.

The chosen values are written like any manual edit (manifest.db first, then mirrored into library.db), the files that
are not kept are hidden (hidden_files: reversible, nothing is deleted), and the kept files end up under one work.
"""

import sqlite3

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from biblio import enrich, paper
from biblio.series import number as volume_number
from biblio.web.classify_api import ensure_classification, library_rw, paths, valid_category
from biblio.web.duplicates_api import SCHEMA as DUPLICATES_SCHEMA
from biblio.web.works_api import (
    SERIES_SCHEMA,
    blank_to_none,
    manual_enrichment,
    mirror_series,
    mirror_to_library,
    store_series,
)

router = APIRouter(prefix="/api/merge")

FIELDS = (
    "title", "author", "series", "series_index", "category", "year", "publisher", "language", "isbn", "summary",
    "subjects", "doi", "arxiv_id",
)  # fmt: skip
META = ("year", "publisher", "isbn", "language", "summary", "subjects", "doi", "arxiv_id")


def load(lib: sqlite3.Connection, ids: list[int]) -> list[dict]:
    out = []
    for wid in ids:
        row = lib.execute(
            f"SELECT id, key, paper, paper_location, {', '.join(FIELDS)} FROM works WHERE id = ?", (wid,)
        ).fetchone()
        if row is None:
            continue
        files = lib.execute(
            "SELECT id, sha1, ext, size, path, part FROM files WHERE work_id = ? ORDER BY ext, part_order, id", (wid,)
        )
        out.append({**dict(row), "files": [dict(f) for f in files]})
    return out


@router.get("/candidates")
def candidates(ids: str) -> dict:
    wanted = [int(i) for i in ids.split(",") if i.strip().isdigit()]
    if len(set(wanted)) < 2:
        raise HTTPException(422, "Choisissez au moins deux livres")
    works = load(library_rw(), list(dict.fromkeys(wanted)))
    if len(works) < 2:
        raise HTTPException(404, "Livres introuvables (la bibliothèque a peut-être été reconstruite)")
    return {"works": works, "fields": FIELDS}


class MergeBody(BaseModel):
    work_ids: list[int] = Field(min_length=2)
    values: dict[str, str | int | None]  # the value kept for each field (None or "" : leave empty)
    keep_files: list[int] = Field(min_length=1)  # file ids to keep; the other files of these works are hidden


@router.post("/apply")
def apply(body: MergeBody) -> dict:
    lib = library_rw()
    works = load(lib, list(dict.fromkeys(body.work_ids)))
    if len(works) < 2:
        raise HTTPException(404, "Livres introuvables")
    all_files = {f["id"]: f for w in works for f in w["files"]}
    keep = [i for i in dict.fromkeys(body.keep_files) if i in all_files]
    if not keep:
        raise HTTPException(422, "Gardez au moins un fichier")
    unknown = set(body.values) - set(FIELDS)
    if unknown:
        raise HTTPException(422, f"Champs inconnus : {sorted(unknown)}")

    values: dict = {}
    for k, v in body.values.items():
        if k in ("title", "author", "category", "series") or k in META:
            v = blank_to_none(str(v)) if v is not None else None
        if k in ("year", "series_index"):
            try:
                v = (volume_number(v) if k == "series_index" else int(v)) if v not in (None, "") else None
                if v is None and k == "series_index" and body.values[k] not in (None, ""):
                    raise ValueError(k)
            except (TypeError, ValueError) as exc:
                raise HTTPException(422, f"{k} : nombre attendu") from exc
        if k == "subjects":
            v = [x.strip() for x in str(v or "").split(",") if x.strip()] or None
        values[k] = v
    if "title" in values and not values["title"]:
        raise HTTPException(422, "Le titre ne peut pas être vide")
    if values.get("category") and not valid_category(values["category"]):
        raise HTTPException(422, "Catégorie invalide")

    kept_shas = {all_files[i]["sha1"] for i in keep}
    every_sha = {f["sha1"] for f in all_files.values()}
    _, manifest, _ = paths()
    man = sqlite3.connect(manifest, timeout=60)
    man.executescript(enrich.SCHEMA + SERIES_SCHEMA + DUPLICATES_SCHEMA + paper.SCHEMA)
    try:
        man.execute("BEGIN IMMEDIATE")
        for sha in every_sha:
            cls = {k: values[k] for k in ("title", "author", "category") if k in values}
            if cls:
                ensure_classification(man, sha)
                sets = ", ".join(f"{k} = ?" for k in cls) + ", status = 'accepted'"
                man.execute(
                    f"UPDATE classification SET {sets}"
                    " WHERE path IN (SELECT path FROM files WHERE sha1 = ? AND status = 'copied')",
                    [*cls.values(), sha],
                )
            meta = {k: values[k] for k in META if k in values}
            if sha in kept_shas and (meta or "title" in values or "author" in values):
                manual_enrichment(man, sha, meta, values)
            if "series" in values or "series_index" in values:
                store_series(
                    man, sha, values.get("series"), values.get("series_index") if values.get("series") else None
                )
        for sha in every_sha - kept_shas:
            man.execute("INSERT OR IGNORE INTO hidden_files(sha1) VALUES (?)", (sha,))
        on_paper = [w for w in works if w["paper"] or paper.is_paper_key(w["key"])]
        if on_paper:  # the paper copy follows the merged book
            where = next((w["paper_location"] for w in on_paper if w["paper_location"]), None)
            paper.set_flag(man, sorted(kept_shas), True, where)
        for w in works:
            if paper.is_paper_key(w["key"]):
                man.execute("DELETE FROM paper_books WHERE id = ?", (paper.paper_id(w["key"]),))
        man.commit()
    except sqlite3.Error as exc:
        man.rollback()
        raise HTTPException(500, f"Base du manifeste : {exc}") from exc
    finally:
        man.close()

    # library.db: the kept files go to the first work that keeps one, the rest of the works disappear
    target = next(w for w in works if any(f["id"] in keep for f in w["files"]))
    hidden_ids = [i for i in all_files if i not in keep]
    lib.executemany("DELETE FROM files WHERE id = ?", [(i,) for i in hidden_ids])
    lib.executemany("UPDATE files SET work_id = ? WHERE id = ?", [(target["id"], i) for i in keep])
    for w in works:
        if w["id"] != target["id"]:
            lib.execute("DELETE FROM works WHERE id = ?", (w["id"],))
            lib.execute("DELETE FROM search WHERE rowid = ?", (w["id"],))
    lib.commit()
    row = lib.execute("SELECT id, key, title, author, category FROM works WHERE id = ?", (target["id"],)).fetchone()
    mirror_values = {k: v for k, v in values.items() if k not in ("series", "series_index")}
    if mirror_values:
        mirror_to_library(lib, row, mirror_values)
    if any(w["paper"] or paper.is_paper_key(w["key"]) for w in works):
        where = next((w["paper_location"] for w in works if w["paper_location"]), None)
        lib.execute("UPDATE works SET paper = 1, paper_location = ? WHERE id = ?", (where, target["id"]))
        lib.commit()
    if "series" in values or "series_index" in values:
        mirror_series(lib, target["id"], values.get("series"), values.get("series_index"))
        lib.commit()
    return {"work_id": target["id"], "hidden_files": len(hidden_ids), "merged_works": len(works)}
