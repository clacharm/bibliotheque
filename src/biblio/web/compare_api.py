"""Compare two EPUB files of the library from the inside (structure and raw text), without any AI."""

from pathlib import Path

from fastapi import APIRouter, HTTPException

from biblio import cleanliness, textdiff
from biblio.web.classify_api import library_rw

router = APIRouter(prefix="/api/compare")
MAX_BYTES = 300_000_000


def epub_path(file_id: int) -> Path:
    row = library_rw().execute("SELECT path, ext FROM files WHERE id = ?", (file_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Fichier inconnu (la bibliothèque a peut-être été reconstruite)")
    if row["ext"] != ".epub":
        raise HTTPException(422, "La comparaison du texte ne lit que les EPUB")
    path = Path(row["path"])
    if not path.is_file():
        raise HTTPException(503, "Le livre est sur un disque ou un dossier Dropbox pas disponible")
    if path.stat().st_size > MAX_BYTES:
        raise HTTPException(422, "Fichier trop gros pour la comparaison")
    return path


@router.get("")
def compare(a: int, b: int) -> dict:
    if a == b:
        raise HTTPException(422, "Choisissez deux fichiers différents")
    pa, pb = epub_path(a), epub_path(b)
    try:
        result = textdiff.compare(pa, pb)
    except Exception as exc:
        raise HTTPException(422, f"EPUB illisible : {exc.__class__.__name__} {exc}") from exc
    result["a"]["name"], result["b"]["name"] = pa.name, pb.name
    result["a"]["file_id"], result["b"]["file_id"] = a, b
    return result


@router.get("/clean")
def clean_score(file: int) -> dict:
    """Cleanliness score of one EPUB (see biblio.cleanliness); read-only."""
    return cleanliness.analyse_safe(epub_path(file))
