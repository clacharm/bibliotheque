"""Put a cover found on the web inside an EPUB (button « Couverture » of the reader).

Nothing is written when covers are searched: the pictures are kept in memory for the preview. Choosing one records a
"cover" operation of the EPUB workshop and saves like the workshop does: a new file in `_EPUB-corriges/`, the
original kept (hidden, reversible in /doublons).
"""

import base64
import threading
import uuid
from collections import OrderedDict
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

from biblio import cover_web, identifiers, settings
from biblio.web import atelier_api
from biblio.web.classify_api import library_rw

router = APIRouter(prefix="/api/cover-web")
KEPT = 24  # pictures held for the preview, oldest dropped first
FOUND: "OrderedDict[str, bytes]" = OrderedDict()
LOCK = threading.Lock()


def make_http():  # overridden in tests
    from biblio.sources import Http

    return Http()


def remember(jpeg: bytes) -> str:
    token = uuid.uuid4().hex
    with LOCK:
        FOUND[token] = jpeg
        while len(FOUND) > KEPT:
            FOUND.popitem(last=False)
    return token


def book_facts(file_id: int) -> dict:
    row = (
        library_rw()
        .execute(
            "SELECT f.path, f.ext, w.title, w.author, w.isbn FROM files f JOIN works w ON w.id = f.work_id WHERE f.id = ?",
            (file_id,),
        )
        .fetchone()
    )
    if row is None:
        raise HTTPException(404, "Fichier inconnu")
    if row["ext"] != ".epub":
        raise HTTPException(422, "La couverture ne s'ajoute que dans un EPUB")
    isbn = identifiers.valid_isbn(row["isbn"]) if row["isbn"] else None
    if not isbn and Path(row["path"]).is_file():
        isbn = identifiers.extract(Path(row["path"])).isbn
    return {"title": row["title"], "author": row["author"], "isbn": isbn}


def offered(c: cover_web.Cover) -> dict:
    return {"token": remember(c.jpeg), "source": c.source, "width": c.width, "height": c.height, "bytes": len(c.jpeg)}


def from_picture(raw: bytes, source: str) -> dict:
    done = cover_web.as_jpeg(raw)
    if done is None:
        raise HTTPException(
            422,
            f"Image illisible, trop petite (au moins {cover_web.MIN_WIDTH}×{cover_web.MIN_HEIGHT}) ou pas une couverture",
        )
    return offered(cover_web.Cover(source, "", *done))


@router.post("/{file_id}/upload")
async def upload(file_id: int, request: Request) -> dict:
    """A picture given by the user (file dropped or chosen): offered like the ones found, to be chosen then."""
    book_facts(file_id)
    return from_picture(await request.body(), "Votre image")


class Address(BaseModel):
    url: str


@router.post("/{file_id}/fetch")
def fetch_url(file_id: int, body: Address) -> dict:
    """A picture dragged from a web page (only its address reaches us): downloaded here."""
    book_facts(file_id)
    if not body.url.startswith(("http://", "https://")):
        raise HTTPException(422, "Adresse d'image incorrecte")
    cover = cover_web.fetch(make_http(), "Adresse collée", body.url)
    if cover is None:
        raise HTTPException(422, "Cette adresse ne donne pas une image utilisable (trop petite, ou site qui la refuse)")
    return offered(cover)


@router.get("/{file_id}/search")
def search(file_id: int) -> dict:
    facts = book_facts(file_id)
    key = settings.load_keys().get("googlebooks", "")
    covers = cover_web.find(make_http(), facts["title"], facts["author"], facts["isbn"], key)
    return {
        "title": facts["title"],
        "author": facts["author"],
        "isbn": facts["isbn"],
        "covers": [offered(c) for c in covers],
    }


@router.get("/preview/{token}")
def preview(token: str) -> Response:
    with LOCK:
        jpeg = FOUND.get(token)
    if jpeg is None:
        raise HTTPException(404, "Image expirée : relancez la recherche")
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


class Choice(BaseModel):
    token: str


@router.post("/{file_id}/apply")
def apply(file_id: int, body: Choice) -> dict:
    """Put the chosen picture inside the book and save the book as a new file."""
    book_facts(file_id)
    with LOCK:
        jpeg = FOUND.get(body.token)
    if jpeg is None:
        raise HTTPException(404, "Image expirée : relancez la recherche")
    book = atelier_api.open_book(file_id)
    atelier_api.add_op(
        book, {"op": "cover", "data": base64.b64encode(jpeg).decode()}, replaces=("op",)
    )  # one cover at a time
    return atelier_api.save(file_id)
