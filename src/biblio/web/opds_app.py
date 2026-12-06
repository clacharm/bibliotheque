"""The OPDS catalogue server: nothing but the catalogue, behind a secret token in the address."""

import mimetypes
import os
import secrets
import sqlite3
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, Response

from biblio import convert, opds, opds_server
from biblio.web.classify_api import paths
from biblio.web.covers_api import cover as cover_file

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


def data_dir() -> Path:
    return Path(os.environ.get("BIBLIO_DATA", "data"))


def guard(token: str) -> str:
    """The address carries the secret: a wrong or missing token is a plain 404, as if nothing was here."""
    expected = opds_server.load(data_dir())["token"]
    if not expected or not secrets.compare_digest(token.encode(), expected.encode()):
        raise HTTPException(404)
    return f"/opds/{token}"


def library() -> sqlite3.Connection:
    lib = paths()[0]
    if not lib.exists():
        raise HTTPException(503, "Base absente")
    db = sqlite3.connect(f"file:{lib}?mode=ro", uri=True, timeout=30, check_same_thread=False)
    db.row_factory = sqlite3.Row
    return db


def atom(body: bytes, kind: str = opds.NAV) -> Response:
    return Response(body, media_type=kind, headers={"Cache-Control": "no-cache"})


@app.get("/opds/{token}/")
def home(base: str = Depends(guard)) -> Response:
    with library() as db:
        return atom(opds.root(db, base))


@app.get("/opds/{token}/shelf")
def shelf(c: str = "", page: int = Query(0, ge=0), base: str = Depends(guard)) -> Response:
    with library() as db:
        return atom(opds.shelf(db, base, c, page), opds.ACQ if c else opds.NAV)


@app.get("/opds/{token}/authors")
def authors(page: int = Query(0, ge=0), base: str = Depends(guard)) -> Response:
    with library() as db:
        return atom(opds.authors(db, base, page))


@app.get("/opds/{token}/author")
def author(k: str, page: int = Query(0, ge=0), base: str = Depends(guard)) -> Response:
    with library() as db:
        return atom(opds.author(db, base, k, page), opds.ACQ)


@app.get("/opds/{token}/series")
def series(page: int = Query(0, ge=0), base: str = Depends(guard)) -> Response:
    with library() as db:
        return atom(opds.series_list(db, base, page))


@app.get("/opds/{token}/serie")
def one_series(k: str, page: int = Query(0, ge=0), base: str = Depends(guard)) -> Response:
    with library() as db:
        return atom(opds.one_series(db, base, k, page), opds.ACQ)


@app.get("/opds/{token}/recent")
def recent(page: int = Query(0, ge=0), base: str = Depends(guard)) -> Response:
    with library() as db:
        return atom(opds.recent(db, base, page), opds.ACQ)


@app.get("/opds/{token}/search")
def search(q: str = "", page: int = Query(0, ge=0), base: str = Depends(guard)) -> Response:
    with library() as db:
        return atom(opds.search(db, base, q.strip()[:200], page), opds.ACQ)


@app.get("/opds/{token}/opensearch.xml")
def opensearch(base: str = Depends(guard)) -> Response:
    return atom(opds.opensearch(base), "application/opensearchdescription+xml")


@app.get("/opds/{token}/cover/{work_id}.jpg")
def cover(work_id: int, base: str = Depends(guard)) -> FileResponse:
    return cover_file(work_id)


@app.get("/opds/{token}/file/{file_id}/{name}")
def download(file_id: int, name: str, base: str = Depends(guard)) -> FileResponse:
    """The book itself, by its id (never by a path): the name in the address is only what the reader will show."""
    with library() as db:
        row = db.execute("SELECT path, ext, sha1 FROM files WHERE id = ?", (file_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Livre inconnu")
    path = Path(row["path"])
    if not path.is_file():
        raise HTTPException(503, "Le livre est sur le disque externe : branchez-le.")
    ext = opds.served_ext(row["ext"])
    if ext != row["ext"]:
        try:
            path = convert.prepare(path, row["sha1"], Path(name).stem, ext, data_dir())  # built once, then cached
        except convert.ConvertError as exc:
            raise HTTPException(422, str(exc)) from exc
    filename = Path(name).name or f"livre{ext}"
    return FileResponse(
        path,
        media_type=opds.MEDIA.get(ext) or mimetypes.guess_type(path.name)[0] or "application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )
