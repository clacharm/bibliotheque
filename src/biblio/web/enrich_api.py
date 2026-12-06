"""API to run metadata enrichment and review its proposals."""

import json
import sqlite3
import threading

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from biblio import enrich, shazam
from biblio.build_db import author_key, is_unknown, normalize, refresh_work_authors
from biblio.web.classify_api import library_rw, paths

HIDDEN_FILES = "CREATE TABLE IF NOT EXISTS hidden_files (sha1 TEXT PRIMARY KEY, hidden_at TEXT DEFAULT (datetime('now')));"
router = APIRouter(prefix="/api/enrich")
ORPHAN = "sha1 NOT IN (SELECT sha1 FROM lib.files)"  # proposal whose file is no longer in the library (hash changed)

_state: dict = {"running": False, "done": 0, "total": 0, "counts": {}, "error": None, "current": None, "gen": 0}
_lock = threading.Lock()


def manifest() -> sqlite3.Connection:
    _, man, _ = paths()
    db = sqlite3.connect(man, timeout=60)
    db.row_factory = sqlite3.Row
    db.executescript(enrich.SCHEMA + HIDDEN_FILES)
    return db


def make_http():  # overridden in tests
    from biblio.sources import Http

    return Http()


class RunRequest(BaseModel):
    limit: int = Field(100, ge=1, le=5000)
    category: str = ""


def start(job) -> dict:
    """Run `job(data, progress, http, item)` in the background; only one enrichment at a time.

    `progress` and `item` raise `Cancelled` once the user cancelled (the job's generation is outdated), so a search that
    was cancelled while stuck on one book stops at its next checkpoint without touching the status of a newer search.
    """
    lib, _, _ = paths()
    data = lib.parent
    with _lock:
        if _state["running"]:
            raise HTTPException(409, "Un enrichissement est deja en cours")
        _state["gen"] += 1
        gen = _state["gen"]
        _state.update(running=True, done=0, total=0, counts={}, error=None, current=None)

    def alive() -> None:
        if gen != _state["gen"]:
            raise enrich.Cancelled

    def progress(i: int, n: int, counts: dict) -> None:
        alive()
        _state.update(done=i, total=n, counts=dict(counts))

    def item(title: str) -> None:
        alive()
        _state["current"] = title

    def work() -> None:
        try:
            job(data, progress, make_http(), item)
        except enrich.Cancelled:
            pass
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI through the status endpoint
            if gen == _state["gen"]:
                _state["error"] = str(exc)
        finally:
            if gen == _state["gen"]:
                _state.update(running=False, current=None)

    threading.Thread(target=work, daemon=True).start()
    return {"started": True}


@router.post("/cancel")
def cancel() -> dict:
    """Stop the running search (at the latest when the book it is working on is done) and free the way for a new one."""
    with _lock:
        was_running = _state["running"]
        if was_running:
            _state["gen"] += 1
            _state.update(running=False, current=None, error=None)
    return {"cancelled": was_running}


@router.post("/run")
def run(body: RunRequest) -> dict:
    return start(lambda data, progress, http, item: enrich.run_batch(data, body.limit, body.category, progress, http, on_item=item))


class SelectionRequest(BaseModel):
    work_ids: list[int] = Field(min_length=1, max_length=500)


@router.post("/selection")
def run_selection(body: SelectionRequest) -> dict:
    """Look up the metadata of the chosen books (from the book list, a series or an author page)."""
    return start(lambda data, progress, http, item: enrich.run_selection(data, body.work_ids, progress, http, on_item=item))


@router.post("/identify")
def identify_by_reading(body: SelectionRequest) -> dict:
    """Open the chosen books, take passages from their text and find which book they come from."""
    return start(
        lambda data, progress, http, item: enrich.run_selection(
            data,
            body.work_ids,
            progress,
            http,
            on_item=item,
            method=lambda h, path, f, keys: shazam.identify(h, path, keys.get("google", "")),
        )
    )


@router.get("/status")
def status() -> dict:
    db = manifest()
    counts = {r["status"]: r["n"] for r in db.execute("SELECT status, count(*) AS n FROM enrichment GROUP BY status")}
    return {**_state, "stored": counts}


@router.get("/proposals")
def proposals(
    status: str = "proposed",
    min_conf: float = Query(0.0, ge=0, le=1),
    max_conf: float = Query(1.01, ge=0, le=1.01),  # exclusive: the proposals below this confidence
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    ids: str = Query("", description="work ids separated by commas: only the proposals for these books"),
) -> dict:
    man, lib = manifest(), library_rw()
    where = "status = ? AND coalesce(confidence, 0) >= ? AND coalesce(confidence, 0) < ?"
    args: list = [status, min_conf, max_conf]
    if ids:
        wanted = [int(i) for i in ids.split(",") if i.strip().isdigit()]
        shas = [r[0] for r in lib.execute(f"SELECT sha1 FROM files WHERE work_id IN ({','.join('?' * len(wanted))})", wanted)]
        where += f" AND sha1 IN ({','.join('?' * len(shas))})" if shas else " AND 0"
        args += shas
    orphans = 0
    if status == "proposed":  # copies set aside as duplicates are not worth judging: their original is
        where += " AND sha1 NOT IN (SELECT sha1 FROM hidden_files)"
        man.execute("ATTACH DATABASE ? AS lib", (str(paths()[0]),))
        orphans = man.execute(f"SELECT count(*) FROM enrichment WHERE {where} AND {ORPHAN}", args).fetchone()[0]
        where += f" AND NOT {ORPHAN}"  # the file was replaced since the search: there is nothing to accept or browse
    total = man.execute(f"SELECT count(*) FROM enrichment WHERE {where}", args).fetchone()[0]
    rows = man.execute(
        f"SELECT * FROM enrichment WHERE {where} ORDER BY confidence DESC, sha1 LIMIT ? OFFSET ?",
        [*args, limit, offset],
    ).fetchall()
    items = []
    for r in rows:
        local = lib.execute(
            """SELECT w.id, w.title, w.author, w.category, f.ext, f.id AS file_id FROM files f JOIN works w ON w.id = f.work_id
               WHERE f.sha1 = ?""",
            (r["sha1"],),
        ).fetchone()
        item = {k: r[k] for k in r.keys()}
        for field in ("authors", "subjects", "alternatives", "ids"):
            item[field] = json.loads(r[field]) if r[field] else None
        items.append({**item, "local": dict(local) if local else None})
    return {"total": total, "items": items, "orphans": orphans}


def reattach_orphans(man: sqlite3.Connection, lib: sqlite3.Connection) -> dict:
    """Proposals whose file was replaced (new hash) follow the book that carries the same title now, when that
    book has no proposal of its own yet. Those whose book already has one are obsolete and stay out of sight."""
    live = {r[0] for r in lib.execute("SELECT sha1 FROM files")}
    by_title: dict[str, list[int]] = {}
    for w in lib.execute("SELECT id, title FROM works"):
        by_title.setdefault(normalize(w["title"]), []).append(w["id"])
    orphans = [
        r["sha1"]
        for r in man.execute(
            "SELECT sha1, title FROM enrichment WHERE status = 'proposed' AND sha1 NOT IN (SELECT sha1 FROM hidden_files)"
        )
        if r["sha1"] not in live
    ]
    done = {"reattached": 0, "obsolete": 0, "unmatched": 0}
    for sha in orphans:
        title = man.execute("SELECT title FROM enrichment WHERE sha1 = ?", (sha,)).fetchone()[0] or ""
        works = by_title.get(normalize(title), [])
        if len(works) != 1:
            done["unmatched"] += 1
            continue
        free = None
        for f in lib.execute("SELECT sha1 FROM files WHERE work_id = ? ORDER BY id", (works[0],)):
            row = man.execute("SELECT status FROM enrichment WHERE sha1 = ?", (f[0],)).fetchone()
            if row is None or row[0] == "none":
                free = f[0]
                break
        if free is None:
            done["obsolete"] += 1
            continue
        man.execute("DELETE FROM enrichment WHERE sha1 = ? AND status = 'none'", (free,))
        man.execute("UPDATE enrichment SET sha1 = ? WHERE sha1 = ?", (free, sha))
        done["reattached"] += 1
    man.commit()
    return done


@router.post("/reattach")
def reattach() -> dict:
    return reattach_orphans(manifest(), library_rw())


class Decision(BaseModel):
    sha1s: list[str] = Field(min_length=1)
    decision: str = Field(pattern="^(accepted|rejected|proposed)$")


def apply_to_library(lib: sqlite3.Connection, man: sqlite3.Connection, sha1s: list[str]) -> int:
    """Copy accepted proposals into library.db so the UI shows them without a rebuild."""
    applied = 0
    for sha in sha1s:
        e = man.execute("SELECT * FROM enrichment WHERE sha1 = ? AND status = 'accepted'", (sha,)).fetchone()
        wid = lib.execute("SELECT work_id FROM files WHERE sha1 = ?", (sha,)).fetchone()
        if e is None or wid is None:
            continue
        lib.execute(
            """UPDATE works SET isbn = coalesce(?, isbn), year = coalesce(?, year), publisher = coalesce(?, publisher),
                   language = coalesce(?, language), summary = coalesce(?, summary), subjects = coalesce(?, subjects),
                   doi = coalesce(?, doi), arxiv_id = coalesce(?, arxiv_id), url = coalesce(?, url) WHERE id = ?""",
            (e["isbn"], e["year"], e["publisher"], e["language"], e["summary"], e["subjects"],
             e["doi"], e["arxiv_id"], e["url"], wid[0]),
        )  # fmt: skip
        authors = json.loads(e["authors"] or "[]")
        current = lib.execute("SELECT author FROM works WHERE id = ?", (wid[0],)).fetchone()[0]
        if authors and is_unknown(current):  # only fills a missing author ('Inconnu(e)' counts as missing)
            lib.execute(
                "UPDATE works SET author = ?, author_key = ? WHERE id = ?",
                (authors[0], author_key(authors[0]) or None, wid[0]),
            )
            refresh_work_authors(lib, wid[0], authors[0])  # the Authors page lists people from this table
        w = lib.execute("SELECT author, summary, subjects, publisher FROM works WHERE id = ?", (wid[0],)).fetchone()
        lib.execute(
            "UPDATE search SET author = ?, extra = ? WHERE rowid = ?",
            (w[0] or "", " ".join(x for x in (w[1], w[2], w[3]) if x), wid[0]),
        )
        applied += 1
    lib.commit()
    return applied


def decide_sha1s(sha1s: list[str], decision: str) -> dict:
    man, lib = manifest(), library_rw()
    marks = ",".join("?" * len(sha1s))
    with man:
        cur = man.execute(
            f"UPDATE enrichment SET status = ? WHERE sha1 IN ({marks})"
            " AND status IN ('proposed', 'accepted', 'rejected')",
            [decision, *sha1s],
        )
    applied = apply_to_library(lib, man, sha1s) if decision == "accepted" else 0
    return {"updated": cur.rowcount, "applied": applied}


class Choice(BaseModel):
    sha1: str
    index: int = Field(ge=0)  # position in the other candidates of the proposal


@router.post("/choose")
def choose(body: Choice) -> dict:
    """Accept another candidate than the main one: it takes the place of the main proposal, which becomes an alternative."""
    man = manifest()
    row = man.execute(
        "SELECT * FROM enrichment WHERE sha1 = ? AND status IN ('proposed', 'rejected')", (body.sha1,)
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Proposition introuvable (déjà acceptée ?)")
    alternatives = json.loads(row["alternatives"] or "[]")
    if body.index >= len(alternatives):
        raise HTTPException(422, "Candidat inconnu")
    chosen = alternatives.pop(body.index)
    previous = {
        "source": row["source"], "kind": row["kind"], "title": row["title"], "authors": json.loads(row["authors"] or "[]"),
        "year": row["year"], "publisher": row["publisher"], "isbn": row["isbn"], "language": row["language"],
        "summary": row["summary"], "subjects": json.loads(row["subjects"] or "[]"), "doi": row["doi"],
        "arxiv_id": row["arxiv_id"], "url": row["url"], "confidence": row["confidence"],
    }  # fmt: skip
    with man:
        man.execute(
            """UPDATE enrichment SET source = ?, kind = ?, confidence = ?, title = ?, authors = ?, year = ?, publisher = ?,
                   isbn = ?, language = ?, summary = ?, subjects = ?, doi = ?, arxiv_id = ?, url = ?, alternatives = ?
               WHERE sha1 = ?""",
            (
                chosen.get("source"), chosen.get("kind"), chosen.get("confidence"), chosen.get("title"),
                json.dumps(chosen.get("authors") or []), chosen.get("year"), chosen.get("publisher"), chosen.get("isbn"),
                chosen.get("language"), chosen.get("summary"), json.dumps(chosen.get("subjects") or []), chosen.get("doi"),
                chosen.get("arxiv_id"), chosen.get("url"), json.dumps([previous, *alternatives]), body.sha1,
            ),
        )  # fmt: skip
    return decide_sha1s([body.sha1], "accepted")


@router.post("/decide")
def decide(body: Decision) -> dict:
    return decide_sha1s(body.sha1s, body.decision)


@router.get("/count")
def count(threshold: float = Query(0.9, ge=0, le=1)) -> dict:
    """How many proposals a threshold would accept (at or above) and leave below it, to preview the choice."""
    man = manifest()
    above = man.execute(
        "SELECT count(*) FROM enrichment WHERE status = 'proposed' AND confidence >= ?", (threshold,)
    ).fetchone()[0]
    below = man.execute(
        "SELECT count(*) FROM enrichment WHERE status = 'proposed' AND coalesce(confidence, 0) < ?", (threshold,)
    ).fetchone()[0]
    return {"above": above, "below": below}


class RejectBelow(BaseModel):
    max_conf: float = Field(ge=0, le=1)


@router.post("/reject_below")
def reject_below(body: RejectBelow) -> dict:
    man = manifest()
    shas = [
        r[0]
        for r in man.execute(
            "SELECT sha1 FROM enrichment WHERE status = 'proposed' AND coalesce(confidence, 0) < ?", (body.max_conf,)
        )
    ]
    return decide_sha1s(shas, "rejected") if shas else {"updated": 0, "applied": 0}


class AcceptAll(BaseModel):
    min_conf: float = Field(0.9, ge=0, le=1)


@router.post("/accept_all")
def accept_all(body: AcceptAll) -> dict:
    man = manifest()
    shas = [
        r[0]
        for r in man.execute(
            "SELECT sha1 FROM enrichment WHERE status = 'proposed' AND confidence >= ?", (body.min_conf,)
        )
    ]
    return decide_sha1s(shas, "accepted") if shas else {"updated": 0, "applied": 0}
