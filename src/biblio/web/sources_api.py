"""Web sources: list the books linked from a page you give, then download the ones you pick into the inbox.

Only https links on the same site as the page are followed, nothing is crawled beyond that single page, and files land
in the inbox (Nouveautes/Web/<site>/) where the Import page checks for duplicates before anything enters the library.
"""

import re
import sqlite3
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from biblio.manual_zip import ext_of
from biblio.sources import Http, SourceError
from biblio.web.articles_api import check_url
from biblio.web.classify_api import library_rw, paths
from biblio.web.import_api import inbox_dir

router = APIRouter(prefix="/api/sources")

BOOK_EXTENSIONS = (".pdf", ".epub", ".mobi", ".azw3", ".djvu", ".cbz", ".cbr", ".chm", ".manuel.zip")
MAX_PAGE_BYTES = 3_000_000
MAX_FILE_BYTES = 400_000_000
MAX_PER_CALL = 50
PAUSE_BETWEEN_FILES = 1.0
MAGIC = {
    ".pdf": (b"%PDF",),
    ".epub": (b"PK",),
    ".cbz": (b"PK",),
    ".manuel.zip": (b"PK",),
    ".chm": (b"ITSF",),
    ".djvu": (b"AT&TFORM",),
}  # others are not checked: formats without a signature
SCHEMA = """
CREATE TABLE IF NOT EXISTS web_sources (
    url TEXT PRIMARY KEY, label TEXT, added_at TEXT DEFAULT (datetime('now')), last_scan TEXT, found INTEGER
);
"""


def make_http() -> Http:  # overridden in tests
    return Http()


def manifest() -> sqlite3.Connection:
    _, man, _ = paths()
    db = sqlite3.connect(man, timeout=60)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


class LinkFinder(HTMLParser):
    def __init__(self, base: str) -> None:
        super().__init__()
        self.base, self.found = base, {}

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        href = dict(attrs).get("href")
        if not href:
            return
        url = urljoin(self.base, href.split("#")[0])
        path = urlparse(url).path.lower()
        if path.endswith(BOOK_EXTENSIONS):
            self.found.setdefault(url, None)


def file_name(url: str) -> str:
    return unquote(Path(urlparse(url).path).name)


def same_site(url: str, page_url: str) -> bool:
    return (urlparse(url).hostname or "") == (urlparse(page_url).hostname or "")


class ScanBody(BaseModel):
    url: str = Field(min_length=8)
    label: str | None = None


class DownloadBody(BaseModel):
    page_url: str
    urls: list[str] = Field(min_length=1)


@router.get("")
def saved() -> list[dict]:
    return [dict(r) for r in manifest().execute("SELECT * FROM web_sources ORDER BY added_at DESC")]


@router.delete("")
def forget(url: str) -> dict:
    man = manifest()
    man.execute("DELETE FROM web_sources WHERE url = ?", (url,))
    man.commit()
    return {"ok": True}


@router.post("/scan")
def scan(body: ScanBody) -> dict:
    check_url(body.url)
    try:
        resp = make_http().get(body.url)
    except SourceError as exc:
        raise HTTPException(502, str(exc)) from exc
    if resp.status_code != 200:
        raise HTTPException(502, f"Le site répond HTTP {resp.status_code}")
    if len(resp.content) > MAX_PAGE_BYTES:
        raise HTTPException(413, "Page trop volumineuse")
    finder = LinkFinder(str(resp.url))
    finder.feed(resp.text)
    known_names = {Path(r[0]).name.lower() for r in library_rw().execute("SELECT path FROM files")}
    books = [
        {
            "url": u,
            "name": file_name(u),
            "ext": ext_of(file_name(u)),
            "same_site": same_site(u, body.url),
            "in_library": file_name(u).lower() in known_names,
        }
        for u in finder.found
    ]
    man = manifest()
    man.execute(
        """INSERT INTO web_sources(url, label, last_scan, found) VALUES (?, ?, datetime('now'), ?)
           ON CONFLICT(url) DO UPDATE SET last_scan = excluded.last_scan, found = excluded.found,
             label = coalesce(excluded.label, label)""",
        (body.url, body.label, len(books)),
    )
    man.commit()
    return {"page": str(resp.url), "books": books}


def safe_name(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "-", name).strip(" .")[:150] or "livre"


@router.post("/download")
def download(body: DownloadBody) -> dict:
    check_url(body.page_url)
    if len(body.urls) > MAX_PER_CALL:
        raise HTTPException(422, f"{MAX_PER_CALL} livres au plus par téléchargement")
    inbox = inbox_dir()
    if not inbox.parent.is_dir():
        raise HTTPException(503, f"Disque absent : {inbox.parent}")
    target_dir = inbox / "Web" / safe_name(urlparse(body.page_url).hostname or "site")
    target_dir.mkdir(parents=True, exist_ok=True)
    http = make_http()
    results = []
    for i, url in enumerate(body.urls):
        check_url(url)
        ext = ext_of(file_name(url))
        if ext not in BOOK_EXTENSIONS or not same_site(url, body.page_url):
            results.append({"url": url, "error": "Lien refusé (autre site ou format inconnu)"})
            continue
        if i:
            time.sleep(PAUSE_BETWEEN_FILES)
        results.append(fetch(http, url, ext, target_dir))
    return {
        "folder": str(target_dir),
        "results": results,
        "next": "Ouvrir la page Import pour vérifier les doublons",
    }


def fetch(http: Http, url: str, ext: str, folder: Path) -> dict:
    target = folder / safe_name(file_name(url))
    if target.exists():
        return {"url": url, "error": "Déjà téléchargé", "saved": str(target)}
    part = target.with_suffix(target.suffix + ".part")
    try:
        with http.client.stream("GET", url) as resp:
            if resp.status_code != 200 or not same_site(str(resp.url), url):
                return {
                    "url": url,
                    "error": f"Téléchargement refusé (HTTP {resp.status_code})",
                }
            total, first = 0, b""
            with part.open("wb") as out:
                for chunk in resp.iter_bytes(1 << 20):
                    first = first or chunk[:8]
                    total += len(chunk)
                    if total > MAX_FILE_BYTES:
                        part.unlink(missing_ok=True)
                        return {"url": url, "error": "Fichier trop volumineux"}
                    out.write(chunk)
        if ext in MAGIC and not first.startswith(MAGIC[ext]):
            part.unlink(missing_ok=True)
            return {"url": url, "error": "Le lien ne donne pas un livre de ce format"}
        part.rename(target)
    except Exception as exc:  # noqa: BLE001 - one broken link must not stop the others
        part.unlink(missing_ok=True)
        return {"url": url, "error": f"Échec : {exc.__class__.__name__}"}
    return {"url": url, "saved": str(target), "size": target.stat().st_size}
