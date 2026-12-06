"""Search open scholarly sources and download open-access PDFs into the import inbox.

Only openly available PDFs are offered (arXiv, HAL, open-access links from OpenAlex).
Downloads land in `<inbox>/Articles/` so they go through the duplicate check of the import page.
"""

import ipaddress
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from biblio import settings, sources
from biblio.build_db import normalize
from biblio.sources import Candidate, Http, SourceError
from biblio.web.classify_api import library_rw
from biblio.web.import_api import inbox_dir

router = APIRouter(prefix="/api/articles")

MAX_PDF_BYTES = 150 * 1024 * 1024
SOURCES = ("arxiv", "hal", "crossref", "openalex")


def make_http() -> Http:  # overridden in tests
    return Http()


def run_source(name: str, q: str, limit: int) -> list[Candidate]:
    http = make_http()
    if name == "arxiv":
        return sources.arxiv_search(http, q, limit)
    if name == "hal":
        return sources.hal_search(http, q, limit)
    if name == "crossref":
        return sources.crossref_search(http, q, None, limit)
    if name == "openalex":
        key = settings.load_keys().get("openalex", "")
        return sources.openalex_search(http, key, q, limit) if key else []
    return []


def in_library(candidate: Candidate) -> bool:
    lib = library_rw()
    if candidate.arxiv_id and lib.execute("SELECT 1 FROM works WHERE arxiv_id = ?", (candidate.arxiv_id,)).fetchone():
        return True
    if candidate.doi and lib.execute("SELECT 1 FROM works WHERE lower(doi) = ?", (candidate.doi.lower(),)).fetchone():
        return True
    title = normalize(candidate.title)
    return (
        len(title) >= 12 and lib.execute("SELECT 1 FROM works WHERE key LIKE ?", (f"%|{title}",)).fetchone() is not None
    )


@router.get("/config")
def config() -> dict:
    return {"openalex_enabled": bool(settings.load_keys().get("openalex"))}


@router.get("/search")
def search(
    q: str = Query(min_length=2),
    sources_: str = Query(",".join(SOURCES), alias="sources"),
    limit: int = Query(8, ge=1, le=25),
) -> dict:
    chosen = [s for s in sources_.split(",") if s in SOURCES]
    if not chosen:
        raise HTTPException(422, "Aucune source valide")
    results: dict[str, list[dict]] = {}
    errors: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=len(chosen)) as pool:
        futures = {name: pool.submit(run_source, name, q, limit) for name in chosen}
    for name, fut in futures.items():
        try:
            results[name] = [
                {**c.__dict__, "in_library": in_library(c), "downloadable": bool(c.pdf_url)} for c in fut.result()
            ]
        except SourceError as exc:
            errors[name] = str(exc)
    return {"results": results, "errors": errors, "openalex_enabled": bool(settings.load_keys().get("openalex"))}


class DownloadRequest(BaseModel):
    pdf_url: str
    title: str = Field(min_length=1)
    authors: list[str] = []
    year: int | None = None


def check_url(url: str) -> None:
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if parsed.scheme != "https" or not host or host == "localhost":
        raise HTTPException(422, "Seuls les liens https sont acceptes")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return
    raise HTTPException(422, "Adresse IP directe refusee")


def safe_filename(title: str, authors: list[str], year: int | None) -> str:
    first = re.sub(r"[^\w\- ]", "", (authors[0].split()[-1] if authors else "Anonyme"))[:30]
    clean = re.sub(r"[^\w\-,'() ]", " ", title)
    clean = re.sub(r"\s+", " ", clean).strip()[:100]
    return f"{first} - {clean}" + (f" ({year})" if year else "") + ".pdf"


@router.post("/download")
def download(body: DownloadRequest) -> dict:
    check_url(body.pdf_url)
    inbox = inbox_dir()
    if not inbox.parent.is_dir():
        raise HTTPException(503, f"Disque absent : {inbox.parent}")
    try:
        resp = make_http().get(body.pdf_url)
    except SourceError as exc:
        raise HTTPException(502, str(exc)) from exc
    content = resp.content
    if resp.status_code != 200 or not content.startswith(b"%PDF"):
        raise HTTPException(422, "Le lien ne donne pas un PDF librement telechargeable")
    if len(content) > MAX_PDF_BYTES:
        raise HTTPException(413, "PDF trop volumineux")
    target_dir = inbox / "Articles"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / safe_filename(body.title, body.authors, body.year)
    if target.exists():
        target = target.with_name(f"{target.stem}__{len(content)}{target.suffix}")
    target.write_bytes(content)
    return {"saved": str(target), "size": len(content), "next": "Ouvrir la page Import pour verifier les doublons"}
