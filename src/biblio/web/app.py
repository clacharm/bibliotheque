"""Local search API + web UI for the library (bound to 127.0.0.1 only)."""

import os
import re
import sqlite3
import subprocess
import sys
import threading
import unicodedata
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from biblio import backup, build_db, meta_sync, opds_server, readonly
from biblio.web.ai_api import router as ai_router
from biblio.web.articles_api import router as articles_router
from biblio.web.atelier_api import router as atelier_router
from biblio.web.audit_api import router as audit_router
from biblio.web.authors_api import router as authors_router
from biblio.web.backup_api import router as backup_router
from biblio.web.bulk_api import router as bulk_router
from biblio.web.classify_api import router as classify_router
from biblio.web.compare_api import router as compare_router
from biblio.web.cover_web_api import router as cover_web_router
from biblio.web.covers_api import router as covers_router
from biblio.web.devices_api import router as devices_router
from biblio.web.discover_api import router as discover_router
from biblio.web.duplicates_api import router as duplicates_router
from biblio.web.editor_api import router as editor_router
from biblio.web.enrich_api import router as enrich_router
from biblio.web.firstrun_api import needed as first_run_needed
from biblio.web.firstrun_api import router as firstrun_router
from biblio.web.import_api import router as import_router
from biblio.web.import_auto_api import router as import_auto_router
from biblio.web.merge_api import router as merge_router
from biblio.web.meta_api import router as meta_router
from biblio.web.opds_settings_api import resume as resume_opds
from biblio.web.opds_settings_api import router as opds_router
from biblio.web.paper_api import router as paper_router
from biblio.web.reader_api import router as reader_router
from biblio.web.rename_api import router as rename_router
from biblio.web.reports_api import router as reports_router
from biblio.web.review_api import router as review_router
from biblio.web.series_api import router as series_router
from biblio.web.settings_api import router as settings_router
from biblio.web.shelves_api import router as shelves_router
from biblio.web.sources_api import router as sources_router
from biblio.web.translation_api import router as translation_router
from biblio.web.update_api import router as update_router
from biblio.web.works_api import router as works_router

DB_PATH = Path(os.environ.get("BIBLIO_DB", "data/library.db"))
STATIC = Path(__file__).parent / "static"


def ensure_flag_column(data: Path) -> None:
    """A library.db made before the « différent » flag existed gets its column (a rebuild creates it too)."""
    lib = data / "library.db"
    if lib.is_file():
        db = sqlite3.connect(lib, timeout=30)
        try:
            meta_sync.ensure_library(db)
            try:
                build_db.backfill_work_authors(db)
            except sqlite3.Error:  # a base opened read-only (reader mode) is left as it is
                pass
        finally:
            db.close()


@asynccontextmanager
async def lifespan(_: FastAPI):
    """The server opens at once on its own manifest.db; the network work happens in the background.

    A thread takes a newer base from another machine (when this one has no unsynced work: the page then offers a
    reload), makes a snapshot of ours and sends it when there is a network, else it waits for the next start."""
    data, remote = DB_PATH.parent, backup.remote_for(DB_PATH.parent)
    if (data / "manifest.db").is_file() and os.environ.get("BIBLIO_BACKUP", "1") != "0":

        def sync() -> None:
            backup.sync_from_remote(data, remote, build_db.build)
            if not readonly.enabled(data):  # a reader never sends its copy of the base back
                backup.run(data, remote)

        threading.Thread(target=sync, daemon=True).start()
    ensure_flag_column(data)
    resume_opds()
    yield
    opds_server.runner.stop()


app = FastAPI(title="Bibliotheque Cedric", docs_url="/api/docs", openapi_url="/api/openapi.json", lifespan=lifespan)


@app.middleware("http")
async def revalidate_pages(request, call_next):
    """Pages and scripts are checked against the server at each visit (ETag), so an update shows up at once."""
    response = await call_next(request)
    path = request.url.path
    if not path.startswith(("/api/", "/static/vendor/")) and response.headers.get("content-type", "").startswith(
        ("text/html", "text/css", "text/javascript", "application/javascript")
    ):
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.middleware("http")
async def keep_read_only(request, call_next):
    """In read-only mode nothing that changes the library gets through (see biblio.readonly)."""
    if readonly.refuses(request.method, request.url.path) and readonly.enabled(DB_PATH.parent):
        return JSONResponse({"detail": readonly.MESSAGE}, status_code=403)
    return await call_next(request)


@app.get("/api/mode")
def mode() -> dict:
    return {"read_only": readonly.enabled(DB_PATH.parent)}


app.include_router(classify_router)
app.include_router(backup_router)
app.include_router(firstrun_router)


@app.get("/api/version")
def version() -> dict:
    """The application version, shown in the sidebar and the window title."""
    from biblio import __version__

    return {"version": __version__}
app.include_router(enrich_router)
app.include_router(articles_router)
app.include_router(works_router)
app.include_router(settings_router)
app.include_router(shelves_router)
app.include_router(reader_router)
app.include_router(editor_router)
app.include_router(atelier_router)
app.include_router(devices_router)
app.include_router(opds_router)
app.include_router(covers_router)
app.include_router(cover_web_router)
app.include_router(import_router)
app.include_router(import_auto_router)
app.include_router(meta_router)
app.include_router(rename_router)
app.include_router(review_router)
app.include_router(audit_router)
app.include_router(compare_router)
app.include_router(reports_router)
app.include_router(duplicates_router)
app.include_router(sources_router)
app.include_router(bulk_router)
app.include_router(merge_router)
app.include_router(paper_router)
app.include_router(discover_router)
app.include_router(series_router)
app.include_router(authors_router)
app.include_router(ai_router)
app.include_router(translation_router)
app.include_router(update_router)


def connect() -> sqlite3.Connection:
    if not DB_PATH.exists():
        raise HTTPException(503, f"Base absente : {DB_PATH} (lancer build_db.py)")
    db = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def fts_query(q: str) -> str:
    """Turn free text into a safe prefix-matching FTS5 query."""
    terms = re.findall(r"\w+", unicodedata.normalize("NFC", q), flags=re.UNICODE)  # "e" + accent is not a letter
    return " ".join(f'"{t}"*' for t in terms)


def work_files(db: sqlite3.Connection, work_id: int) -> list[dict]:
    rows = db.execute(
        "SELECT id, ext, size, path, part, sha1 FROM files WHERE work_id = ? ORDER BY ext, part_order, id", (work_id,)
    )
    return [dict(r) for r in rows]


@app.get("/api/stats")
def stats() -> dict:
    db = connect()
    return {
        "works": db.execute("SELECT count(*) FROM works").fetchone()[0],
        "files": db.execute("SELECT count(*) FROM files").fetchone()[0],
        "bytes": db.execute("SELECT coalesce(sum(size), 0) FROM files").fetchone()[0],
        "formats": {r["ext"]: r["n"] for r in db.execute("SELECT ext, count(*) n FROM files GROUP BY ext")},
    }


@app.get("/api/categories")
def categories() -> list[dict]:
    db = connect()
    rows = db.execute("SELECT category, count(*) AS n FROM works GROUP BY category ORDER BY category")
    return [dict(r) for r in rows]


SELECT_ALL_MAX = 5000


@app.get("/api/search")
def search(
    q: str = "",
    category: str = "",
    ext: str = "",
    keyword: str = "",
    possession: str = Query("", pattern="^(|papier|numerique|souhaite|papier-seul|retravailler)$"),
    sort: str = Query("", pattern="^(|title|author|year)$"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    ids_only: bool = False,  # every matching id (at most SELECT_ALL_MAX), to select all the results of a search
) -> dict:
    db = connect()
    where, params = [], []
    base = "FROM works w"
    if fts_query(q):
        base += " JOIN search s ON s.rowid = w.id"
        where.append("search MATCH ?")
        params.append(fts_query(q))
    if category:
        where.append("(w.category = ? OR w.category LIKE ?)")
        params += [category, category + "/%"]
    if ext:
        where.append("EXISTS (SELECT 1 FROM files f WHERE f.work_id = w.id AND f.ext = ?)")
        params.append(ext if ext.startswith(".") else "." + ext)
    if possession:
        where.append(
            {
                "papier": "w.paper = 1",
                "numerique": "EXISTS (SELECT 1 FROM files f WHERE f.work_id = w.id)",
                "souhaite": "w.wish = 1",
                "retravailler": "w.rework = 1",
                "papier-seul": "w.paper = 1 AND NOT EXISTS (SELECT 1 FROM files f WHERE f.work_id = w.id)",
            }[possession]
        )
    if keyword.strip():
        where.append("w.subjects LIKE ?")
        params.append(f"%{keyword.strip()}%")
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    by_title = " ORDER BY w.title COLLATE NOCASE"
    order = {
        "title": by_title,
        "author": " ORDER BY w.author IS NULL, w.author COLLATE NOCASE, w.title COLLATE NOCASE",
        "year": " ORDER BY w.year IS NULL, w.year DESC, w.title COLLATE NOCASE",
    }.get(sort) or (" ORDER BY rank" if fts_query(q) else by_title)

    total = db.execute(f"SELECT count(*) {base}{clause}", params).fetchone()[0]
    if ids_only:
        found = db.execute(f"SELECT w.id {base}{clause}{order} LIMIT ?", [*params, SELECT_ALL_MAX]).fetchall()
        return {"total": total, "ids": [r["id"] for r in found], "capped": total > SELECT_ALL_MAX}
    rows = db.execute(
        f"SELECT w.id, w.title, w.author, w.category, w.year, w.paper, w.wish, w.rework, w.meta_diff {base}{clause}{order} LIMIT ? OFFSET ?",
        [*params, limit, offset],
    ).fetchall()
    items = [{**dict(r), "files": work_files(db, r["id"])} for r in rows]
    return {"total": total, "items": items}


@app.get("/api/works/{work_id}")
def work(work_id: int) -> dict:
    db = connect()
    row = db.execute(
        "SELECT id, title, author, category, isbn, year, publisher, language,"
        " summary, subjects, doi, arxiv_id, url, series, series_index, series_key, paper, paper_location, wish, rework, key FROM works WHERE id = ?",
        (work_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Oeuvre introuvable")
    files = work_files(db, work_id)
    for f in files:
        sha = db.execute("SELECT sha1 FROM files WHERE id = ?", (f["id"],)).fetchone()[0]
        f["origins"] = [r[0] for r in db.execute("SELECT path FROM origins WHERE sha1 = ?", (sha,))]
    return {**dict(row), "files": files}


@app.post("/api/open/{file_id}")
def open_file(file_id: int) -> dict:
    """Open a book with the macOS default reader (local use only)."""
    db = connect()
    row = db.execute("SELECT path FROM files WHERE id = ?", (file_id,)).fetchone()
    if row is None or not Path(row["path"]).is_file():
        raise HTTPException(404, "Fichier introuvable (disque externe branche ?)")
    subprocess.run(["open", row["path"]], check=False)  # noqa: S603, S607
    return {"opened": row["path"]}


@app.post("/api/reveal/{file_id}")
def reveal_file(file_id: int) -> dict:
    """Show where a file is kept: the file selected in the Finder (the folder elsewhere). Local use only."""
    db = connect()
    row = db.execute("SELECT path FROM files WHERE id = ?", (file_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Fichier inconnu")
    path = Path(row["path"])
    if path.exists():
        target, select = path, True
    elif path.parent.is_dir():  # the file itself is gone or not synchronised yet: show its folder
        target, select = path.parent, False
    else:
        raise HTTPException(404, "Dossier introuvable (disque externe branché ? dossier Dropbox synchronisé ?)")
    if sys.platform == "darwin":
        cmd = ["open", "-R", str(target)] if select else ["open", str(target)]
    elif sys.platform.startswith("win"):
        cmd = ["explorer", f"/select,{target}"] if select else ["explorer", str(target)]
    else:
        cmd = ["xdg-open", str(target.parent if select else target)]
    subprocess.run(cmd, check=False)
    return {"revealed": str(target), "file": select}


@app.post("/api/open-url")
def open_url(url: str = Query(...)) -> dict:
    """Open a web page in the default browser (the desktop window cannot open `target=_blank` links itself)."""
    if not url.startswith(("https://", "http://")):
        raise HTTPException(422, "Adresse web attendue (http ou https)")
    webbrowser.open(url)
    return {"opened": url}


@app.get("/")
def home() -> FileResponse:
    return FileResponse(STATIC / ("demarrage.html" if first_run_needed() else "accueil.html"))


@app.get("/demarrage")
def first_run_page() -> FileResponse:
    return FileResponse(STATIC / "demarrage.html")


@app.get("/lire")
def reader_page() -> FileResponse:
    return FileResponse(STATIC / "lire.html")


@app.get("/atelier")
def atelier_page() -> FileResponse:
    return FileResponse(STATIC / "atelier.html")


@app.get("/editer")
def editor_page() -> FileResponse:
    return FileResponse(STATIC / "editer.html")


@app.get("/livres")
def books() -> FileResponse:
    return FileResponse(STATIC / "index.html")


@app.get("/import")
def import_page() -> FileResponse:
    return FileResponse(STATIC / "import.html")


@app.get("/enrichissement")
def enrichissement_page() -> FileResponse:
    return FileResponse(STATIC / "enrichissement.html")


@app.get("/articles")
def articles_page() -> FileResponse:
    return FileResponse(STATIC / "articles.html")


@app.get("/reglages")
def reglages_page() -> FileResponse:
    return FileResponse(STATIC / "reglages.html")


@app.get("/series")
def series_page() -> FileResponse:
    return FileResponse(STATIC / "series.html")


@app.get("/serie")
def serie_page() -> FileResponse:
    return FileResponse(STATIC / "serie.html")


@app.get("/auteurs")
def authors_page() -> FileResponse:
    return FileResponse(STATIC / "auteurs.html")


@app.get("/auteur")
def author_page() -> FileResponse:
    return FileResponse(STATIC / "auteur.html")


@app.get("/sources")
def sources_page() -> FileResponse:
    return FileResponse(STATIC / "sources.html")


@app.get("/chercher")
def discover_page() -> FileResponse:
    return FileResponse(STATIC / "chercher.html")


@app.get("/web")
def web_search_page() -> FileResponse:
    return FileResponse(STATIC / "web.html")


@app.get("/formats")
def page_formats() -> FileResponse:
    return FileResponse(STATIC / "formats.html")


@app.get("/renommage")
def page_rename() -> FileResponse:
    return FileResponse(STATIC / "renommage.html")


@app.get("/metadonnees")
def page_metadata() -> FileResponse:
    return FileResponse(STATIC / "metadonnees.html")


@app.get("/ia")
def ai_page() -> FileResponse:
    return FileResponse(STATIC / "ia.html")


@app.get("/traduction")
def translation_page() -> FileResponse:
    return FileResponse(STATIC / "traduction.html")


@app.get("/tri")
def review_page() -> FileResponse:
    return FileResponse(STATIC / "tri.html")


@app.get("/fusion")
def merge_page() -> FileResponse:
    return FileResponse(STATIC / "fusion.html")


@app.get("/envoyer")
def send_page() -> FileResponse:
    return FileResponse(STATIC / "envoyer.html")


@app.get("/lot")
def bulk_page() -> FileResponse:
    return FileResponse(STATIC / "lot.html")


@app.get("/doublons")
def duplicates_page() -> FileResponse:
    return FileResponse(STATIC / "doublons.html")


@app.get("/classement")
def classement() -> FileResponse:
    return FileResponse(STATIC / "classement.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
