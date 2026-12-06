"""Routes of the AI helpers. Every one that calls the AI has a twin `.../estimate` that only announces the cost,
and refuses to run without the ceiling (`max_usd`) the user saw and confirmed."""

import json
import sqlite3
import threading
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from biblio import ai, ai_batch, ai_duplicates, ai_judge, ai_pages, enrich, libpath, settings
from biblio.web import merge_api, reader_api, works_api
from biblio.web.classify_api import library_rw, paths, targets

router = APIRouter(prefix="/api/ai")

TOLERANCE = 1.15  # the real estimate may drift a little from the one displayed (page text changed, rounding)


def api_key() -> str:
    key = settings.load_keys().get("anthropic", "")
    if not key:
        raise HTTPException(412, "Aucune clé Anthropic : ajoutez-la dans Réglages, rubrique clés d'API.")
    return key


def guard(cost: ai.Cost, max_usd: float) -> None:
    """Refuse to spend more than the user was shown."""
    if cost.usd > max_usd * TOLERANCE + 1e-6:
        raise HTTPException(409, f"Le coût a changé : {cost.usd:.4f} $ au lieu de {max_usd:.4f} $. Relancez l'estimation.")


def record(feature: str, cost: ai.Cost) -> None:
    _, man, _ = paths()
    ai.log_usage(man, feature, cost)


def failure(exc: ai.AIError) -> HTTPException:
    return HTTPException(502, str(exc))


@router.get("/status")
def status() -> dict:
    _, man, _ = paths()
    return {"key_set": bool(settings.load_keys().get("anthropic")), "model": ai.MODEL, **ai.spent(man)}


class PageRequest(BaseModel):
    file_id: int
    pages: list[int] = Field(default=[1, 2], max_length=ai_pages.MAX_PAGES)


class PageRun(PageRequest):
    max_usd: float = Field(gt=0)


def planned(body: PageRequest) -> tuple:
    path, _ = reader_api.lookup(body.file_id)
    try:
        return path, ai_pages.plan(path, body.pages)
    except ai.AIError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/page/estimate")
def page_estimate(body: PageRequest) -> dict:
    _, pages = planned(body)
    return {
        "cost": ai_pages.cost_of(pages).as_dict(),
        "pages": [{"number": p.number, "kind": p.kind} for p in pages],
        "key_set": bool(settings.load_keys().get("anthropic")),
    }


@router.post("/page")
def page_read(body: PageRun) -> dict:
    key = api_key()
    path, pages = planned(body)
    guard(ai_pages.cost_of(pages), body.max_usd)
    try:
        fields, cost = ai_pages.read(key, path, pages)
    except ai.AIError as exc:
        raise failure(exc) from exc
    record("page", cost)
    return {"fields": fields, "cost": cost.as_dict()}


# ---- batches: titles and authors, series, categories -------------------------------------------------------------
_job: dict = {"running": False, "feature": None, "done": 0, "total": 0, "cost": {}, "error": None, "result": None, "cancel": False}
_lock = threading.Lock()


class BatchRequest(BaseModel):
    work_ids: list[int] = Field(default=[], max_length=2000)
    scope: str | None = None  # unknown_authors | unsorted | no_series: every book of the library lacking that
    limit: int = Field(300, ge=1, le=2000)


class BatchRun(BatchRequest):
    max_usd: float = Field(gt=0)


def manifest_db() -> sqlite3.Connection:
    _, man, _ = paths()
    db = sqlite3.connect(man, timeout=60)
    db.row_factory = sqlite3.Row
    db.executescript(ai_batch.SCHEMA + enrich.SCHEMA)
    return db


def titlepage_prepared(body: BatchRequest) -> tuple:
    """Title pages: only for chosen books (each file is opened to know whether its pages are text or scans)."""
    if not body.work_ids:
        raise HTTPException(422, "Choisissez des livres : la lecture des pages de titre se fait sur une sélection.")
    ids = list(dict.fromkeys(body.work_ids))[: ai_pages.TITLEPAGE_MAX_BOOKS]
    _, man_path, _ = paths()
    man = manifest_db()
    try:
        books = ai_batch.pick(library_rw(), man, "titlepage", ids, None, len(ids))
    finally:
        man.close()
    ready, skipped = ai_pages.plan_books(books)
    if not ready:
        raise HTTPException(422, "Aucun de ces livres ne peut être lu par l'IA (PDF et EPUB présents sur le disque).")
    return ready, skipped, ai_pages.cost_of_books(ready), man_path


def prepared(feature: str, body: BatchRequest) -> tuple:
    if feature not in ai_batch.FEATURES:
        raise HTTPException(404, "Fonction inconnue")
    if not body.work_ids and body.scope not in ("unknown_authors", "unsorted", "no_series"):
        raise HTTPException(422, "Choisissez des livres, ou une partie de la bibliothèque.")
    _, man_path, structure = paths()
    man = manifest_db()
    try:
        books = ai_batch.pick(library_rw(), man, feature, body.work_ids or None, body.scope, body.limit)
    finally:
        man.close()
    if not books:
        raise HTTPException(422, "Aucun livre à envoyer (déjà traités, ou rien ne manque).")
    root = libpath.root(man_path.parent, structure)
    categories = targets() if feature == "classify" else []
    spec = ai_batch.FEATURES[feature]
    return spec, books, root, categories, ai_batch.estimate_run(spec, books, root, categories)


@router.post("/batch/{feature}/estimate")
def batch_estimate(feature: str, body: BatchRequest) -> dict:
    if feature == "titlepage":
        ready, skipped, cost, _ = titlepage_prepared(body)
        return {
            "books": len(ready), "requests": len(ready), "cost": cost.as_dict(), "skipped": skipped,
            "key_set": bool(settings.load_keys().get("anthropic")),
        }  # fmt: skip
    _, books, _, _, cost = prepared(feature, body)
    return {
        "books": len(books),
        "requests": len(ai_batch.batches(books)),
        "cost": cost.as_dict(),
        "key_set": bool(settings.load_keys().get("anthropic")),
    }


@router.post("/batch/{feature}")
def batch_run(feature: str, body: BatchRun) -> dict:
    key = api_key()
    if feature == "titlepage":
        ready, skipped, cost, man_path = titlepage_prepared(body)
        guard(cost, body.max_usd)
        return start_job(feature, len(ready), len(ready), lambda progress: ai_pages.run_books(key, man_path, ready, body.max_usd, progress, stop_requested), skipped)
    spec, books, root, categories, cost = prepared(feature, body)
    guard(cost, body.max_usd)
    _, man_path, _ = paths()
    return start_job(
        feature, len(ai_batch.batches(books)), len(books),
        lambda progress: ai_batch.run(key, man_path, spec, books, root, categories, body.max_usd, progress, stop_requested), [],
    )  # fmt: skip


def start_job(feature: str, total: int, n_books: int, work_fn, skipped: list[str]) -> dict:
    with _lock:
        if _job["running"]:
            raise HTTPException(409, "Un traitement de l'IA est déjà en cours.")
        _job.update(running=True, feature=feature, done=0, total=total, cost={}, error=None, result=None, cancel=False)

    def progress(done: int, total: int, spent: ai.Cost) -> None:
        _job.update(done=done, total=total, cost=spent.as_dict())

    def work() -> None:
        try:
            result = work_fn(progress)
            result["skipped"] = skipped
            _job["result"] = result
        except Exception as exc:  # noqa: BLE001 - shown to the user through the job status
            _job["error"] = str(exc)
        finally:
            _job["running"] = False

    threading.Thread(target=work, daemon=True).start()
    return {"started": True, "books": n_books}


def stop_requested() -> bool:
    return bool(_job["cancel"])


@router.post("/cancel")
def cancel() -> dict:
    """Ask the running batch to stop before its next request (what is already stored is kept)."""
    with _lock:
        running = _job["running"]
        if running:
            _job["cancel"] = True
    return {"cancelling": running}


@router.get("/job")
def job() -> dict:
    return dict(_job)


@router.get("/suggestions")
def suggestions(
    feature: str = "names",
    status: str = Query("proposed", pattern="^(proposed|accepted|rejected)$"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict:
    man, lib = manifest_db(), library_rw()
    try:
        total = man.execute(
            "SELECT count(*) FROM ai_suggestions WHERE feature = ? AND status = ?", (feature, status)
        ).fetchone()[0]
        rows = man.execute(
            "SELECT sha1, payload FROM ai_suggestions WHERE feature = ? AND status = ? ORDER BY created_at, sha1 LIMIT ? OFFSET ?",
            (feature, status, limit, offset),
        ).fetchall()
        counts = {
            r[0]: r[1]
            for r in man.execute("SELECT feature, count(*) FROM ai_suggestions WHERE status = 'proposed' GROUP BY feature")
        }
    finally:
        man.close()
    items = []
    for r in rows:
        work = lib.execute(
            """SELECT w.id, w.title, w.author, w.category, w.series, w.series_index, w.year, w.publisher, w.isbn, w.language FROM files f
               JOIN works w ON w.id = f.work_id WHERE f.sha1 = ?""",
            (r["sha1"],),
        ).fetchone()
        if work:  # a book removed from the library since is not shown
            items.append({"sha1": r["sha1"], "work": dict(work), **json.loads(r["payload"])})
    return {"total": total, "items": items, "pending": counts}


class Decision(BaseModel):
    sha1: str
    feature: str
    fields: dict = {}  # what to apply (only for accept)


class Decisions(BaseModel):
    items: list[Decision] = Field(min_length=1, max_length=200)


APPLICABLE = {"title", "author", "category", "series", "series_index", "year", "publisher", "isbn", "language"}


def mark(man: sqlite3.Connection, d: Decision, status: str) -> None:
    man.execute("UPDATE ai_suggestions SET status = ? WHERE sha1 = ? AND feature = ?", (status, d.sha1, d.feature))


@router.post("/suggestions/accept")
def accept(body: Decisions) -> dict:
    lib = library_rw()
    applied, errors, done, dropped = 0, [], [], []
    for d in body.items:  # edit the books first: each edit opens its own transaction on the manifest
        fields = {k: v for k, v in d.fields.items() if k in APPLICABLE}
        row = lib.execute("SELECT work_id FROM files WHERE sha1 = ?", (d.sha1,)).fetchone()
        if row is None or not fields:
            dropped.append(d)
            continue
        try:
            works_api.edit_work(row["work_id"], works_api.WorkEdit(**fields))
            applied += 1
            done.append(d)
        except HTTPException as exc:
            errors.append(f"{d.sha1[:8]} : {exc.detail}")
    man = manifest_db()
    try:
        for d in done:
            mark(man, d, "accepted")
        for d in dropped:
            mark(man, d, "rejected")
        man.commit()
    finally:
        man.close()
    return {"applied": applied, "errors": errors}


@router.post("/suggestions/reject")
def reject(body: Decisions) -> dict:
    man = manifest_db()
    try:
        for d in body.items:
            mark(man, d, "rejected")
        man.commit()
    finally:
        man.close()
    return {"rejected": len(body.items)}


# ---- judging catalogue proposals ------------------------------------------------------------------------------
class JudgeRequest(BaseModel):
    sha1s: list[str] = Field(min_length=1, max_length=100)


class JudgeRun(JudgeRequest):
    max_usd: float = Field(gt=0)


def to_judge(body: JudgeRequest) -> list[dict]:
    man = manifest_db()
    try:
        items = ai_judge.collect(library_rw(), man, body.sha1s)
    finally:
        man.close()
    if not items:
        raise HTTPException(422, "Aucune proposition à faire juger.")
    return items


@router.post("/judge/estimate")
def judge_estimate(body: JudgeRequest) -> dict:
    items = to_judge(body)
    return {
        "items": len(items),
        "requests": len(ai_judge.batches(items)),
        "cost": ai_judge.estimate_run(items).as_dict(),
        "key_set": bool(settings.load_keys().get("anthropic")),
    }


@router.post("/judge")
def judge_run(body: JudgeRun) -> dict:
    key = api_key()
    items = to_judge(body)
    guard(ai_judge.estimate_run(items), body.max_usd)
    _, man_path, _ = paths()
    try:
        result = ai_judge.judge(key, man_path, items)
    except ai.AIError as exc:
        raise failure(exc) from exc
    return {"verdicts": result["verdicts"], "cost": result["cost"].as_dict()}


# ---- advice on duplicates -------------------------------------------------------------------------------------
class DuplicatesRequest(BaseModel):
    work_ids: list[int] = Field(min_length=2, max_length=ai_duplicates.MAX_WORKS)
    read: bool = False  # also give the AI a quick reading of each EPUB and PDF (pages, chapters, start and end)


class DuplicatesRun(DuplicatesRequest):
    max_usd: float = Field(gt=0)


def books_to_compare(body: DuplicatesRequest) -> list[dict]:
    works = merge_api.load(library_rw(), list(dict.fromkeys(body.work_ids)))
    if len(works) < 2:
        raise HTTPException(404, "Livres introuvables (la bibliothèque a peut-être été reconstruite).")
    return works


@router.post("/duplicates/estimate")
def duplicates_estimate(body: DuplicatesRequest) -> dict:
    works = books_to_compare(body)
    profiles = ai_duplicates.read_files(works) if body.read else None
    return {
        "works": len(works),
        "cost": ai_duplicates.estimate_run(works, profiles).as_dict(),
        "key_set": bool(settings.load_keys().get("anthropic")),
    }


@router.post("/duplicates")
def duplicates_advice(body: DuplicatesRun) -> dict:
    key = api_key()
    works = books_to_compare(body)
    profiles = ai_duplicates.read_files(works) if body.read else None
    guard(ai_duplicates.estimate_run(works, profiles), body.max_usd)
    _, man_path, _ = paths()
    try:
        advice, cost = ai_duplicates.advise(key, man_path, works, profiles)
    except ai.AIError as exc:
        raise failure(exc) from exc
    table = [
        {"file_id": f["id"], "name": Path(f["path"]).name, "ext": f["ext"], "size": f["size"], **brief(profiles[f["id"]])}
        for w in works
        for f in w["files"]
        if profiles and f["id"] in profiles
    ]
    return {"advice": advice, "cost": cost.as_dict(), "profiles": table}


def brief(p: dict) -> dict:
    """The figures of a reading, for the comparison table of the page."""
    keys = ("pages", "pages_exact", "words", "sections", "chapter_count", "images", "error")
    return {k: p[k] for k in keys if k in p}
