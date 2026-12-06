"""Online reading: stream a book file, serve comic and DJVU pages one at a time, CHM books as a small web site, and
the sections of a manual kept as a `.manuel.zip` one PDF at a time."""

import mimetypes
import os
import re
import shutil
import sqlite3
import subprocess
import time
import zipfile
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from biblio import chm, djvu, manual_zip
from biblio.covers import IMAGE_SUFFIXES, natural_key
from biblio.mobi_reader import cache_path, to_epub
from biblio.web.classify_api import library_rw

router = APIRouter(prefix="/api")

MEDIA = {".pdf": "application/pdf", ".epub": "application/epub+zip", ".cbz": "application/vnd.comicbook+zip"}
IMAGE_MEDIA = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def lookup(file_id: int) -> tuple[Path, str]:
    row = library_rw().execute("SELECT path, ext FROM files WHERE id = ?", (file_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Fichier inconnu")
    path = Path(row["path"])
    if not path.is_file():
        raise HTTPException(
            503, "Le livre est sur le disque externe : branchez le disque « Extreme SSD » pour le lire."
        )
    return path, row["ext"]


@router.get("/file/{file_id}/info")
def info(file_id: int) -> dict:
    row = (
        library_rw()
        .execute(
            """SELECT f.id, f.ext, f.part, w.id AS work_id, w.title, w.author FROM files f
           JOIN works w ON w.id = f.work_id WHERE f.id = ?""",
            (file_id,),
        )
        .fetchone()
    )
    if row is None:
        raise HTTPException(404, "Fichier inconnu")
    return dict(row)


@router.get("/file/{file_id}")
def file(file_id: int) -> FileResponse:
    """The book itself, displayed inline by the browser (Range requests supported)."""
    path, ext = lookup(file_id)
    return FileResponse(
        path, media_type=MEDIA.get(ext, "application/octet-stream"), headers={"Content-Disposition": "inline"}
    )


@router.get("/file/{file_id}/epub")
def as_epub(file_id: int) -> FileResponse:
    """A MOBI/AZW3 book converted (once, then cached) to EPUB so that the browser reader can show it."""
    path, ext = lookup(file_id)
    if ext not in (".mobi", ".azw3"):
        raise HTTPException(422, "Ce fichier n'a pas besoin de conversion")
    row = (
        library_rw()
        .execute("SELECT f.sha1, w.title FROM files f JOIN works w ON w.id = f.work_id WHERE f.id = ?", (file_id,))
        .fetchone()
    )
    target = cache_path(Path(os.environ.get("BIBLIO_DATA", "data")), row["sha1"])
    try:
        to_epub(path, row["title"], target)
    except Exception as exc:  # noqa: BLE001 - protected or damaged books must give a readable message
        raise HTTPException(
            422, f"Ce livre ne peut pas être converti pour la lecture ({exc.__class__.__name__})."
        ) from exc
    return FileResponse(target, media_type=MEDIA[".epub"], headers={"Content-Disposition": "inline"})


@lru_cache(maxsize=64)
def comic_pages(path: str, mtime: float) -> tuple[str, ...]:
    """Page names in reading order; `mtime` only makes the cache notice a changed file."""
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
    elif shutil.which("bsdtar"):
        names = subprocess.run(  # noqa: S603
            ["bsdtar", "-tf", path], capture_output=True, text=True, timeout=60, check=False
        ).stdout.splitlines()
    else:
        return ()
    images = [n for n in names if n.lower().endswith(IMAGE_SUFFIXES) and "__MACOSX" not in n and "/." not in n]
    return tuple(sorted(images, key=natural_key))


def pages_of(file_id: int) -> tuple[Path, tuple[str, ...]]:
    path, ext = lookup(file_id)
    if ext not in (".cbz", ".cbr"):
        raise HTTPException(422, "Ce fichier n'est pas une BD")
    pages = comic_pages(str(path), path.stat().st_mtime)
    if not pages:
        raise HTTPException(422, "Aucune page lisible dans cette archive")
    return path, pages


@router.get("/comic/{file_id}/pages")
def pages(file_id: int) -> dict:
    _, names = pages_of(file_id)
    return {"count": len(names)}


@router.get("/comic/{file_id}/page/{n}")
def page(file_id: int, n: int) -> Response:
    path, names = pages_of(file_id)
    if not 0 <= n < len(names):
        raise HTTPException(404, "Page inexistante")
    name = names[n]
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as zf:
            data = zf.read(name)
    else:
        data = subprocess.run(  # noqa: S603
            ["bsdtar", "-xOf", str(path), name], capture_output=True, timeout=60, check=False
        ).stdout
    media = IMAGE_MEDIA.get(re.search(r"\.[A-Za-z]+$", name).group(0).lower(), "application/octet-stream")  # type: ignore[union-attr]
    return Response(data, media_type=media, headers={"Cache-Control": "private, max-age=3600"})


def sha1_of(file_id: int) -> str:
    row = library_rw().execute("SELECT sha1 FROM files WHERE id = ?", (file_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Fichier inconnu")
    return row["sha1"]


def data_dir() -> Path:
    return Path(os.environ.get("BIBLIO_DATA", "data"))


def djvu_book(file_id: int) -> tuple[Path, int]:
    path, ext = lookup(file_id)
    if ext != ".djvu":
        raise HTTPException(422, "Ce fichier n'est pas un DJVU")
    try:
        return path, djvu.page_count(str(path), path.stat().st_mtime)
    except djvu.DjvuError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/djvu/{file_id}/pages")
def djvu_pages(file_id: int) -> dict:
    return {"count": djvu_book(file_id)[1]}


@router.get("/djvu/{file_id}/page/{n}")
def djvu_page(file_id: int, n: int) -> Response:
    path, count = djvu_book(file_id)
    if not 0 <= n < count:
        raise HTTPException(404, "Page inexistante")
    try:
        data, media = djvu.render_page(path, n)
    except djvu.DjvuError as exc:
        raise HTTPException(422, str(exc)) from exc
    return Response(data, media_type=media, headers={"Cache-Control": "private, max-age=3600"})


def chm_site(file_id: int) -> Path:
    path, ext = lookup(file_id)
    if ext != ".chm":
        raise HTTPException(422, "Ce fichier n'est pas un CHM")
    try:
        return chm.extract(path, data_dir() / "cache", sha1_of(file_id))
    except chm.ChmError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/chm/{file_id}/toc")
def chm_toc(file_id: int) -> dict:
    site = chm_site(file_id)
    items = chm.contents(site)
    return {"items": items, "start": chm.start_page(site, items)}


# Pages of a book are shown in a sandboxed frame; this policy also stops them if they are opened on their own.
CHM_POLICY = (
    "sandbox; default-src 'none'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; font-src 'self' data:; "
    "script-src 'none'"
)
CHM_TEXT = {".htm": "text/html", ".html": "text/html", ".css": "text/css"}


@router.get("/chm/{file_id}/site/{rel:path}")
def chm_file(file_id: int, rel: str) -> Response:
    site = chm_site(file_id)
    full = chm.resolve(site, rel)
    if full is None:
        raise HTTPException(404, "Page introuvable dans ce livre")
    headers = {"Content-Security-Policy": CHM_POLICY, "X-Content-Type-Options": "nosniff"}
    suffix = full.suffix.lower()
    if suffix in CHM_TEXT:  # old books are mostly in Windows-1252: decode them, and say that the answer is UTF-8
        return Response(chm.decode(full.read_bytes()), media_type=CHM_TEXT[suffix], headers=headers)
    media = mimetypes.guess_type(full.name)[0] or "application/octet-stream"
    if media == "image/svg+xml":
        media = "application/octet-stream"  # an SVG can carry a script: it is downloaded, never displayed
    return FileResponse(full, media_type=media, headers=headers)


def manual_file(file_id: int) -> sqlite3.Row:
    row = library_rw().execute("SELECT id, path, ext FROM files WHERE id = ?", (file_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Fichier inconnu")
    if row["ext"] != manual_zip.EXT:
        raise HTTPException(422, "Ce fichier n'est pas un manuel en sections")
    return row


@router.get("/manual/{file_id}/sections")
def manual_sections(file_id: int) -> dict:
    """The sections in reading order, from library.db (the archive is opened only for a book built before them)."""
    db = library_rw()
    row = manual_file(file_id)
    rows = db.execute("SELECT file, label, size FROM sections WHERE file_id = ? ORDER BY pos", (file_id,)).fetchall()
    found = [dict(r) for r in rows]
    if not found:
        path, _ = lookup(row["id"])
        try:
            found = [{k: s[k] for k in ("file", "label", "size")} for s in manual_zip.sections(path)]
        except manual_zip.READ_ERRORS as exc:
            raise HTTPException(422, f"Ce manuel est illisible ({exc}).") from exc
    return {"sections": [{"index": i, **s} for i, s in enumerate(found)]}


@router.get("/manual/{file_id}/section/{n}")
def manual_section(file_id: int, n: int) -> Response:
    """One section, shown by the browser's PDF viewer."""
    manual_file(file_id)
    path, _ = lookup(file_id)
    try:
        data = manual_zip.section_bytes(path, n)
    except IndexError as exc:
        raise HTTPException(404, "Section inexistante") from exc
    except manual_zip.READ_ERRORS as exc:
        raise HTTPException(422, f"Ce manuel est illisible ({exc}).") from exc
    return Response(
        data,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="section-{n + 1}.pdf"',
            "Cache-Control": "private, max-age=3600",
        },
    )


# ---- Where the reader stopped, kept by the server ----
# Not in the browser's storage: the app's window gets a new address (port) at each start, and a rebuild of library.db
# gives files new numbers. A position is found again by the file's path, or by its fingerprint when it was moved.
# It lives in its own small base, not in manifest.db: reading a book must not count as a change to synchronize.
READING_SCHEMA = """CREATE TABLE IF NOT EXISTS positions (
    path TEXT PRIMARY KEY, sha1 TEXT, position TEXT NOT NULL, updated REAL NOT NULL)"""


def reading_db() -> sqlite3.Connection:
    db = sqlite3.connect(data_dir() / "reading.db", timeout=10)
    db.execute(READING_SCHEMA)
    return db


def file_key(file_id: int) -> tuple[str, str]:
    row = library_rw().execute("SELECT path, sha1 FROM files WHERE id = ?", (file_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Fichier inconnu")
    return row["path"], row["sha1"]


class Position(BaseModel):
    position: str = Field(min_length=1, max_length=2000)


@router.get("/reading/{file_id}")
def reading_position(file_id: int) -> dict:
    path, sha1 = file_key(file_id)
    db = reading_db()
    try:
        row = db.execute(
            "SELECT position FROM positions WHERE path = ? OR sha1 = ? ORDER BY path = ? DESC, updated DESC LIMIT 1",
            (path, sha1, path),
        ).fetchone()
    finally:
        db.close()
    return {"position": row[0] if row else None}


@router.put("/reading/{file_id}")
def save_reading_position(file_id: int, body: Position) -> dict:
    path, sha1 = file_key(file_id)
    db = reading_db()
    try:
        with db:
            db.execute(
                "INSERT INTO positions(path, sha1, position, updated) VALUES (?, ?, ?, ?) ON CONFLICT(path) DO UPDATE "
                "SET sha1 = excluded.sha1, position = excluded.position, updated = excluded.updated",
                (path, sha1, body.position, time.time()),
            )
    finally:
        db.close()
    return {"saved": True}
