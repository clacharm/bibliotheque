"""Shelves for the home page: one tile per top-level category with counts, top sub-shelves and a few covers.

Covers are generated lazily and cached; the first call starts a background warm-up so the tiles
fill in within seconds, and later calls only read the cache.
"""

import threading
from pathlib import Path

from fastapi import APIRouter

from biblio.covers import cached_cover
from biblio.manual_zip import ext_of
from biblio.web.classify_api import library_rw, paths
from biblio.web.covers_api import _slots

router = APIRouter(prefix="/api/shelves")

COVERS_PER_SHELF = 3
CANDIDATES = 60
_warm_lock = threading.Lock()
_warming = {"running": False, "done": False}


def candidates(db, shelf: str) -> list[tuple[str, str, int]]:
    """(sha1, path, work id) of files likely to have a cover, epubs first."""
    rows = db.execute(
        """SELECT f.sha1, f.path, f.ext, w.id FROM works w JOIN files f ON f.work_id = w.id
           WHERE (w.category = ? OR w.category LIKE ?) AND f.ext IN ('.epub', '.pdf', '.cbz', '.cbr', '.manuel.zip') AND f.part IS NULL
           GROUP BY w.id ORDER BY CASE f.ext WHEN '.epub' THEN 0 WHEN '.cbz' THEN 1 ELSE 2 END, w.id LIMIT ?""",
        (shelf, shelf + "/%", CANDIDATES),
    ).fetchall()
    return [(r["sha1"], r["path"], r["id"]) for r in rows]


def cached(cache: Path, sha1: str) -> bool:
    return (cache / sha1[:2] / f"{sha1}.jpg").exists()


def warm(shelves: list[str]) -> None:
    db = library_rw()
    cache = paths()[0].parent / "covers"
    try:
        for shelf in shelves:
            found = sum(cached(cache, sha) for sha, _p, _i in candidates(db, shelf))
            for sha, path, _wid in candidates(db, shelf):
                if found >= COVERS_PER_SHELF:
                    break
                if cached(cache, sha):
                    continue
                ext = ext_of(path)
                with _slots:
                    found += cached_cover(cache, sha, Path(path), ext) is not None
    finally:
        _warming.update(running=False, done=True)


@router.get("")
def shelves() -> dict:
    db = library_rw()
    cache = paths()[0].parent / "covers"
    by_shelf: dict[str, dict] = {}
    for r in db.execute("SELECT category, count(*) AS n FROM works GROUP BY category"):
        top = r["category"].split("/")[0]
        s = by_shelf.setdefault(top, {"name": top, "n": 0, "subs": []})
        s["n"] += r["n"]
        if "/" in r["category"]:
            s["subs"].append({"category": r["category"], "n": r["n"]})
    out = []
    for s in sorted(by_shelf.values(), key=lambda x: -x["n"]):
        s["subs"] = sorted(s["subs"], key=lambda x: -x["n"])[:3]
        s["covers"] = [{"id": wid, "k": sha[:12]} for sha, _p, wid in candidates(db, s["name"]) if cached(cache, sha)][
            :COVERS_PER_SHELF
        ]
        out.append(s)
    with _warm_lock:
        start = not _warming["running"] and not _warming["done"]
        if start:
            _warming["running"] = True
    if start:
        threading.Thread(target=warm, args=([s["name"] for s in out],), daemon=True).start()
    return {"shelves": out, "warming": _warming["running"]}
