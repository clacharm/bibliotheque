"""Bulk edit: change author, series, category or title of many books at once.

A selection (filters, optionally narrowed to ticked works) gets one set of changes. Author, title and category go into
`classification` (status 'accepted', as the Classer page does); the series, which is parsed from titles otherwise, goes
into `series_overrides` so that it survives library.db rebuilds. Everything is mirrored into library.db at once.
Nothing on disk is touched: files keep their names until the final sorting.
"""

import re
import sqlite3
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from biblio import bulk_regex, enrich, paper
from biblio.build_db import is_unknown
from biblio.web.classify_api import ensure_classification, library_rw, paths, valid_category
from biblio.web.works_api import SERIES_SCHEMA, manual_enrichment, mirror_series, mirror_to_library, store_series

router = APIRouter(prefix="/api/bulk")

SCHEMA = SERIES_SCHEMA
MAX_PREVIEW = 60
# what the reader can open
READABLE_EXTS = (".pdf", ".epub", ".mobi", ".azw3", ".cbz", ".cbr", ".djvu", ".chm", ".manuel.zip")
LEADING_NUMBER = re.compile(r"^\W*(?:T(?:ome)?\s*)?(\d{1,4})\b\W*(.*)$", re.IGNORECASE | re.DOTALL)


class Selection(BaseModel):
    author_key: str | None = None
    author: str | None = None  # contains
    series_key: str | None = None
    title: str | None = None  # contains
    category: str | None = None  # this shelf and below
    series: str | None = None  # series name contains
    title_not: str | None = None  # title does not contain
    ext: str | None = None  # has a file of this format, e.g. epub
    no_series: bool = False
    no_author: bool = False
    possession: str | None = None  # papier | souhaite | papier-seul
    work_ids: list[int] = []  # when given, only these (among the filtered ones)


class Changes(BaseModel):
    author: str | None = None
    category: str | None = None
    series: str | None = None
    paper: bool | None = None  # also on paper (digital books); False takes the flag off
    paper_location: str | None = None
    series_from_author: bool = False  # the current "author" of each work is really its series
    clear_series: bool = False
    index_from_title: bool = False  # "Perry Rhodan 160 - Title": 160 becomes the volume number
    strip_series_from_title: bool = False  # ... and the title becomes "Title"
    title_find: str | None = None
    title_replace: str = ""
    regex_pattern: str | None = None  # named groups fill the fields: (?P<author>...), (?P<title>...), (?P<tome>\d+)...
    regex_source: str = Field("title", pattern="^(title|filename)$")  # what the pattern is applied to
    regex_ignore_case: bool = True
    regex_underscores: bool = True  # read _ as a space (file names)
    regex_only_empty: bool = False  # fill only the fields that are still empty


class BulkRequest(BaseModel):
    selection: Selection
    changes: Changes
    dry_run: bool = True
    limit: int = Field(5000, ge=1, le=20000)


def manifest() -> sqlite3.Connection:
    _, man, _ = paths()
    db = sqlite3.connect(man, timeout=60)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def select_works(lib: sqlite3.Connection, sel: Selection, limit: int) -> list[sqlite3.Row]:
    where, params = ["1"], []
    if sel.author_key:  # any person of the author string, co-authors included
        where.append("id IN (SELECT work_id FROM work_authors WHERE author_key = ?)")
        params.append(sel.author_key)
    if sel.author:
        where.append("author LIKE ?")
        params.append(f"%{sel.author.strip()}%")
    if sel.series_key:
        where.append("series_key = ?")
        params.append(sel.series_key)
    if sel.title:
        where.append("title LIKE ?")
        params.append(f"%{sel.title.strip()}%")
    if sel.category:
        where.append("(category = ? OR category LIKE ?)")
        params += [sel.category, sel.category.rstrip("/") + "/%"]
    if sel.series:
        where.append("series LIKE ?")
        params.append(f"%{sel.series.strip()}%")
    if sel.title_not:
        where.append("title NOT LIKE ?")
        params.append(f"%{sel.title_not.strip()}%")
    if sel.ext:
        where.append("id IN (SELECT work_id FROM files WHERE ext = ?)")
        params.append("." + sel.ext.strip().lstrip(".").lower())
    if sel.possession:
        where.append(
            {
                "papier": "paper = 1",
                "souhaite": "wish = 1",
                "papier-seul": "paper = 1 AND NOT EXISTS (SELECT 1 FROM files f WHERE f.work_id = works.id)",
            }.get(sel.possession, "1")
        )
    if sel.no_series:
        where.append("series IS NULL")
    if sel.no_author:
        where.append("author IS NULL")
    if sel.work_ids:
        where.append(f"id IN ({','.join('?' * len(sel.work_ids))})")
        params += sel.work_ids
    if len(where) == 1:
        raise HTTPException(422, "Indiquer au moins un critère de sélection")
    return lib.execute(
        f"""SELECT id, key, title, author, category, series, series_index, series_key, year, publisher, isbn, language
            FROM works WHERE {" AND ".join(where)} ORDER BY author_key, series_key, series_index, title LIMIT ?""",
        [*params, limit],
    ).fetchall()


def volume_of(title: str, name: str | None) -> tuple[int | None, str]:
    """Volume number and remaining title of 'Name 160 - Title', 'Name-141 Title' or '160 - Title'."""
    text = title.strip()
    if name:
        m = re.match(rf"^\W*{re.escape(name)}\b\W*", text, re.IGNORECASE)
        if m:
            text = text[m.end() :]
    m = LEADING_NUMBER.match(text)
    if not m:
        return None, title
    return int(m[1]), (m[2].strip() or title)


UNSET_CATEGORIES = ("_A-classer", "Romans/_Genre-a-definir")


def regex_fill(work: sqlite3.Row, ch: Changes, rx, file_name: str | None) -> tuple[dict, bool | None]:
    """The fields the pattern fills for this work, and whether it matched (None: no pattern)."""
    if rx is None:
        return {}, None
    text = bulk_regex.source_text(ch.regex_source, work["title"], file_name, ch.regex_underscores)
    m = bulk_regex.apply(rx, text)
    if m is None:
        return {}, False
    fields = dict(m.fields)
    if "category" in fields and not valid_category(str(fields["category"])):
        del fields["category"]
    if ch.regex_only_empty:
        empty = {
            "title": False, "author": is_unknown(work["author"]), "series": not work["series"],
            "series_index": work["series_index"] is None, "category": work["category"] in UNSET_CATEGORIES,
            "year": not work["year"], "publisher": not work["publisher"], "isbn": not work["isbn"],
            "language": not work["language"],
        }  # fmt: skip
        fields = {k: v for k, v in fields.items() if empty.get(k)}
    return fields, True


def plan_one(work: sqlite3.Row, ch: Changes, rx=None, file_name: str | None = None) -> dict:
    """What this work becomes: title, author, category, series, series_index (None entries: unchanged)."""
    new = {"title": work["title"], "author": work["author"], "category": work["category"]}
    new_series, new_index, series_set = work["series"], work["series_index"], False
    filled, matched = regex_fill(work, ch, rx, file_name)
    meta = {k: filled[k] for k in ("year", "publisher", "isbn", "language") if k in filled}
    for k in ("title", "author", "category"):
        if k in filled:
            new[k] = filled[k]
    if "series" in filled:
        new_series, series_set = filled["series"], True
    if "series_index" in filled:
        new_index, series_set = filled["series_index"], True
    name = ch.series.strip() if ch.series and ch.series.strip() else None
    if ch.series_from_author:
        name = (work["author"] or "").strip() or name
    if name:
        new_series, series_set = name, True
        if ch.index_from_title:
            idx, rest = volume_of(work["title"], name)
            if idx is not None:
                new_index = idx
                if ch.strip_series_from_title:
                    new["title"] = rest
            elif new_index is None:
                new_index = None
    if ch.clear_series:
        new_series, new_index, series_set = None, None, True
    if ch.author is not None and ch.author.strip():
        new["author"] = ch.author.strip()
    elif ch.series_from_author:
        new["author"] = None  # the former "author" was the series; the real one is unknown for now
    if ch.category:
        new["category"] = ch.category
    if ch.title_find:
        new["title"] = new["title"].replace(ch.title_find, ch.title_replace).strip() or work["title"]
    return {**new, "series": new_series, "series_index": new_index, "series_set": series_set, "meta": meta, "matched": matched}


def file_names(lib: sqlite3.Connection, ids: list[int]) -> dict[int, str]:
    """The name (without extension) of the file of each work: epub first, then pdf, then the others."""
    names: dict[int, str] = {}
    if not ids:
        return names
    marks = ",".join("?" * len(ids))
    for f in lib.execute(
        f"""SELECT work_id, path FROM files WHERE work_id IN ({marks})
            ORDER BY CASE ext WHEN '.epub' THEN 0 WHEN '.pdf' THEN 1 ELSE 2 END, part_order, id""",
        ids,
    ):
        names.setdefault(f["work_id"], Path(f["path"]).stem)
    return names


@router.post("/select")
def select(sel: Selection) -> dict:
    """The works matching the filters, for the ticking list of the page."""
    lib = library_rw()
    rows = select_works(lib, sel, 2000)
    items = [dict(r) for r in rows]
    readable = {}  # the file to browse for each work: epub first, then pdf, then the other readable formats
    if items:
        marks = ",".join("?" * len(items))
        for f in lib.execute(
            f"""SELECT work_id, id, ext FROM files WHERE work_id IN ({marks})
                ORDER BY CASE ext WHEN '.epub' THEN 0 WHEN '.pdf' THEN 1 ELSE 2 END, part_order, id""",
            [w["id"] for w in items],
        ):
            if f["ext"] in READABLE_EXTS:
                readable.setdefault(f["work_id"], (f["id"], f["ext"]))
    names = file_names(lib, [w["id"] for w in items])
    for w in items:
        w["file_id"], w["ext"] = readable.get(w["id"], (None, None))
        w["file_name"] = names.get(w["id"], "")
    return {"matched": len(rows), "items": items}


def compiled(ch: Changes):
    if not ch.regex_pattern or not ch.regex_pattern.strip():
        return None
    try:
        return bulk_regex.compile_pattern(ch.regex_pattern, ch.regex_ignore_case)
    except bulk_regex.PatternError as exc:
        raise HTTPException(422, str(exc)) from exc


class RegexTest(BaseModel):
    selection: Selection
    pattern: str
    source: str = Field("title", pattern="^(title|filename)$")
    ignore_case: bool = True
    underscores: bool = True


@router.post("/regex-test")
def regex_test(body: RegexTest) -> dict:
    """Try a pattern on the selected books while it is typed: which match, what each group captures, in French if wrong."""
    try:
        rx = bulk_regex.compile_pattern(body.pattern, body.ignore_case)
    except bulk_regex.PatternError as exc:
        return {"error": str(exc)}
    lib = library_rw()
    works = select_works(lib, body.selection, 2000)
    names = file_names(lib, [w["id"] for w in works]) if body.source == "filename" else {}
    ok, ko = [], []
    for w in works:
        text = bulk_regex.source_text(body.source, w["title"], names.get(w["id"]), body.underscores)
        m = bulk_regex.apply(rx, text)
        if m:
            ok.append({"text": text, "span": m.span, "groups": [
                {"name": name, "field": bulk_regex.field_of(name), "text": value,
                 "value": m.fields.get(bulk_regex.field_of(name) or "")}
                for name, value in m.raw.items()
            ]})  # fmt: skip
        else:
            ko.append({"text": text})
    return {
        "total": len(works), "matched": len(ok), "samples": ok[:5], "unmatched": ko[:5],
        "unknown_groups": bulk_regex.unknown_groups(rx),
    }  # fmt: skip


@router.get("/regex-help")
def regex_help() -> dict:
    return {
        "templates": [{"label": label, "pattern": pattern, "example": example} for label, pattern, example in bulk_regex.TEMPLATES],
        "fields": sorted(set(bulk_regex.ALIASES.values())),
        "names": sorted(bulk_regex.ALIASES),
    }


@router.post("/apply")
def apply(body: BulkRequest) -> dict:
    ch = body.changes
    if ch.category and not valid_category(ch.category):
        raise HTTPException(422, "Categorie invalide")
    if ch.series_from_author and ch.author is None:
        raise HTTPException(422, "Indiquer le vrai auteur (ou le laisser vide avec « auteur inconnu »)")
    if not any(
        [
            ch.author is not None,
            ch.category,
            ch.series,
            ch.series_from_author,
            ch.clear_series,
            ch.title_find,
            ch.paper is not None,
            ch.regex_pattern,
        ]
    ):
        raise HTTPException(422, "Aucune modification demandée")
    rx = compiled(ch)
    lib = library_rw()
    works = select_works(lib, body.selection, body.limit)
    names = file_names(lib, [w["id"] for w in works]) if rx is not None and ch.regex_source == "filename" else {}
    plans = [(w, plan_one(w, ch, rx, names.get(w["id"]))) for w in works]
    preview = [
        {
            "id": w["id"],
            "file_name": names.get(w["id"]),
            "matched": p["matched"],
            "before": {"title": w["title"], "author": w["author"], "series": w["series"], "n": w["series_index"],
                       "year": w["year"], "publisher": w["publisher"], "isbn": w["isbn"], "language": w["language"]},
            "after": {"title": p["title"], "author": p["author"], "series": p["series"], "n": p["series_index"],
                      "year": p["meta"].get("year", w["year"]), "publisher": p["meta"].get("publisher", w["publisher"]),
                      "isbn": p["meta"].get("isbn", w["isbn"]), "language": p["meta"].get("language", w["language"])},
        }
        for w, p in plans[:MAX_PREVIEW]
    ]  # fmt: skip
    missing = sum(1 for _, p in plans if p["series_set"] and p["series"] and p["series_index"] is None)
    result = {"matched": len(works), "preview": preview, "without_volume": missing, "applied": False}
    if rx is not None:
        result["regex"] = {
            "matched": sum(1 for _, p in plans if p["matched"]),
            "unmatched": sum(1 for _, p in plans if p["matched"] is False),
            "unmatched_examples": [
                names.get(w["id"]) or w["title"] for w, p in plans if p["matched"] is False
            ][:5],
        }
    if body.dry_run or not works:
        return result

    man = manifest()
    man.executescript(enrich.SCHEMA + paper.SCHEMA)
    try:
        man.execute("BEGIN IMMEDIATE")
        for w, p in plans:
            shas = [r[0] for r in lib.execute("SELECT sha1 FROM files WHERE work_id = ?", (w["id"],))]
            if paper.is_paper_key(w["key"]):  # no file: the fields live in paper_books
                fields = {k: p[k] for k in ("title", "author", "category") if p[k] != w[k]} | p["meta"]
                if p["series_set"]:
                    fields |= {"series": p["series"], "series_index": p["series_index"]}
                if ch.paper_location is not None:
                    fields["paper_location"] = ch.paper_location.strip() or None
                paper.update_book(man, paper.paper_id(w["key"]), fields)
            elif ch.paper is not None:
                paper.set_flag(man, shas, ch.paper, (ch.paper_location or "").strip() or None)
            cls = {k: p[k] for k in ("title", "author", "category") if p[k] != w[k]}
            if ch.author is not None and not ch.author.strip() and ch.series_from_author:
                cls["author"] = None
            for sha in shas:
                if cls:
                    ensure_classification(man, sha)
                    sets = ", ".join(f"{k} = ?" for k in cls) + ", status = 'accepted'"
                    man.execute(
                        f"UPDATE classification SET {sets}"
                        " WHERE path IN (SELECT path FROM files WHERE sha1 = ? AND status = 'copied')",
                        [*cls.values(), sha],
                    )
                    if p["author"] and ("author" in cls or "title" in cls):
                        manual_enrichment(
                            man, sha, {}, {k: v for k, v in cls.items() if k in ("author", "title") and v}
                        )
                if p["series_set"]:
                    store_series(man, sha, p["series"], p["series_index"])
                if p["meta"] and not paper.is_paper_key(w["key"]):
                    manual_enrichment(man, sha, p["meta"], {})
        man.commit()
    except sqlite3.Error as exc:
        man.rollback()
        raise HTTPException(500, f"Base du manifeste : {exc}") from exc
    finally:
        man.close()

    for w, p in plans:
        values = {k: p[k] for k in ("title", "author", "category") if p[k] != w[k]} | p["meta"]
        if values:
            mirror_to_library(lib, w, values)
        if p["series_set"]:
            mirror_series(lib, w["id"], p["series"], p["series_index"])
        if ch.paper is not None and not paper.is_paper_key(w["key"]):
            lib.execute(
                "UPDATE works SET paper = ?, paper_location = ? WHERE id = ?",
                (int(ch.paper), (ch.paper_location or "").strip() or None if ch.paper else None, w["id"]),
            )
    lib.commit()
    return {**result, "applied": True}


@router.get("/series-overrides")
def overrides() -> dict:
    man = manifest()
    rows = man.execute("SELECT series, count(*) AS n FROM series_overrides GROUP BY series ORDER BY n DESC").fetchall()
    return {"items": [dict(r) for r in rows]}
