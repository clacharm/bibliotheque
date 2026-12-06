"""Series and authors: lists with a few covers each, and the detail pages (volumes in order, gaps shown)."""

import sqlite3
from collections import Counter

from fastapi import APIRouter, HTTPException, Query

from biblio.web.classify_api import library_rw

router = APIRouter(prefix="/api")
COVERS = 3


def books(db: sqlite3.Connection, where: str, params: list, order: str = "") -> list[dict]:
    """Works with their files, as the book grid expects them."""
    rows = db.execute(
        f"""SELECT w.id, w.title, w.author, w.author_key, w.category, w.year, w.series, w.series_index, w.series_key,
                   w.paper, w.wish, w.rework, w.meta_diff
            FROM works w WHERE {where} {order}""",
        params,
    ).fetchall()
    out = []
    for r in rows:
        files = db.execute("SELECT id, ext, size, sha1 FROM files WHERE work_id = ? ORDER BY ext, id", (r["id"],))
        out.append({**dict(r), "files": [dict(f) for f in files]})
    return out


def one_per_book(works: list[dict]) -> list[dict]:
    """Several files of the same book (same volume and title, e.g. two EPUB editions) show as one card."""
    seen: dict[tuple, dict] = {}
    for w in works:
        first = seen.setdefault((w["series_index"], w["title"].lower()), w)
        if first is not w:
            first["copies"] = first.get("copies", 1) + 1
            first["files"] += w["files"]
    return list(seen.values())


def by_volume(work: dict) -> tuple:
    return (work["series_index"] is None, work["series_index"] or 0, work["title"].lower())


OF_AUTHOR = "w.id IN (SELECT work_id FROM work_authors WHERE author_key = ?)"  # co-authors count too


def display_name(db: sqlite3.Connection, author_key: str) -> str:
    """The most frequent spelling of one person among the works they signed."""
    names = Counter(r[0] for r in db.execute("SELECT name FROM work_authors WHERE author_key = ?", (author_key,)))
    return names.most_common(1)[0][0] if names else author_key


@router.get("/series")
def list_series(
    q: str = "",
    min_books: int = Query(2, ge=1),
    sort: str = Query("name", pattern="^(name|count)$"),
    limit: int = Query(40, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict:
    db = library_rw()
    like = f"%{q.strip()}%"
    rows = db.execute(
        """SELECT series_key, min(series) AS series, min(author) AS author, author_key, min(category) AS category,
                  count(DISTINCT coalesce(series_index, -1) || '|' || lower(title)) AS n
           FROM works WHERE series_key IS NOT NULL AND (series LIKE ? OR author LIKE ?)
           GROUP BY series_key HAVING n >= ?""",
        (like, like, min_books),
    ).fetchall()
    ordered = sorted(
        rows, key=(lambda r: (-r["n"], r["series"].lower())) if sort == "count" else (lambda r: r["series"].lower())
    )
    items = []
    for r in ordered[offset : offset + limit]:
        covers = one_per_book(sorted(books(db, "w.series_key = ?", [r["series_key"]]), key=by_volume))
        items.append({**dict(r), "covers": covers[:COVERS]})
    return {"total": len(ordered), "items": items}


@router.get("/series/detail")
def series_detail(key: str) -> dict:
    db = library_rw()
    works = books(db, "w.series_key = ?", [key])
    if not works:
        raise HTTPException(404, "Série introuvable")
    works = one_per_book(sorted(works, key=by_volume))
    numbers = sorted({w["series_index"] for w in works if w["series_index"] is not None})
    missing = [n for n in range(1, int(numbers[-1] if numbers else 0) + 1) if n not in numbers]
    first = works[0]
    return {
        "key": key,
        "series": first["series"],
        "author": display_name(db, first["author_key"]) if first["author_key"] else first["author"],
        "author_key": first["author_key"],
        "category": first["category"],
        "works": works,
        "missing": missing,
    }


@router.get("/authors")
def list_authors(
    q: str = "",
    sort: str = Query("count", pattern="^(name|count)$"),
    limit: int = Query(40, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict:
    db = library_rw()
    like = f"%{q.strip()}%"
    # one row per person (books signed alone) and one per set of co-authors (books signed together)
    rows = db.execute(
        """SELECT a.work_id, a.author_key, a.name, w.title, w.series_key, w.category,
                  (SELECT count(*) FROM work_authors x WHERE x.work_id = a.work_id) AS np
           FROM work_authors a JOIN works w ON w.id = a.work_id"""
    ).fetchall()
    spellings: dict[str, Counter] = {}
    people: dict[str, dict] = {}
    teams: dict[str, dict] = {}
    team_of_work: dict[int, list[tuple[str, str]]] = {}
    for r in rows:
        spellings.setdefault(r["author_key"], Counter())[r["name"]] += 1
        if r["np"] > 1:
            team_of_work.setdefault(r["work_id"], []).append((r["author_key"], r["name"]))
        p = people.setdefault(
            r["author_key"], {"solo": set(), "all": set(), "series": set(), "category": r["category"], "ids": []}
        )
        p["all"].add(r["title"].lower())
        p["ids"].append((r["work_id"], r["np"]))
        if r["np"] == 1:
            p["solo"].add(r["title"].lower())
            if r["series_key"]:
                p["series"].add(r["series_key"])
    for wid, members in team_of_work.items():
        key = ";".join(sorted(k for k, _ in members))
        t = teams.setdefault(key, {"ids": [], "titles": set(), "series": set(), "members": members, "category": None})
        t["ids"].append(wid)
    for r in rows:
        if r["np"] > 1:
            key = ";".join(sorted(k for k, _ in team_of_work[r["work_id"]]))
            teams[key]["titles"].add(r["title"].lower())
            teams[key]["category"] = teams[key]["category"] or r["category"]
            if r["series_key"]:
                teams[key]["series"].add(r["series_key"])
    listing = []
    for k, p in people.items():
        name = spellings[k].most_common(1)[0][0]
        if q.strip() and q.strip().lower() not in name.lower():
            continue
        listing.append({"author_key": k, "author": name, "n": len(p["solo"]), "series": len(p["series"]),
                        "category": p["category"], "shared": len(p["all"]) - len(p["solo"]), "group": False})  # fmt: skip
    for key, t in teams.items():
        names = " & ".join(spellings[k].most_common(1)[0][0] for k, _ in dict(t["members"]).items())
        if q.strip() and q.strip().lower() not in names.lower():
            continue
        listing.append({"author_key": key, "author": names, "n": len(t["titles"]), "series": len(t["series"]),
                        "category": t["category"], "shared": 0, "group": True, "ids": t["ids"]})  # fmt: skip
    listing = [a for a in listing if a["n"] or a["shared"]]
    listing.sort(key=(lambda a: a["author"].lower()) if sort == "name" else (lambda a: (-a["n"], a["author"].lower())))
    items = []
    for a in listing[offset : offset + limit]:
        order = "ORDER BY w.series_key IS NULL, w.series_key, w.series_index"
        if a["group"]:
            ids = a.pop("ids")
            covers = books(db, f"w.id IN ({','.join('?' * len(ids))})", ids, order)
        else:
            solo = [i for i, np in people[a["author_key"]]["ids"] if np == 1]
            pool = solo or [i for i, _ in people[a["author_key"]]["ids"]]
            covers = books(db, f"w.id IN ({','.join('?' * len(pool))})", pool, order)
        items.append({**a, "covers": covers[:COVERS]})
    return {"total": len(listing), "items": items}


@router.get("/authors/detail")
def author_detail(key: str) -> dict:
    db = library_rw()
    works = one_per_book(books(db, OF_AUTHOR, [key]))
    if not works:
        raise HTTPException(404, "Auteur introuvable")
    series: dict[str, list[dict]] = {}
    alone = []
    for w in works:
        (series.setdefault(w["series_key"], []) if w["series_key"] else alone).append(w)
    groups = []
    for skey, items in series.items():
        items.sort(key=by_volume)
        groups.append({"key": skey, "series": items[0]["series"], "works": items})
    groups.sort(key=lambda g: g["series"].lower())
    alone.sort(key=lambda w: w["title"].lower())
    return {
        "key": key,
        "author": display_name(db, key),
        "count": len(works),
        "series": groups,
        "alone": alone,
    }
