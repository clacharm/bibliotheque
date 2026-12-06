"""Read and set the API keys (values are never sent back to the page, only a short hint)."""

import sqlite3
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from biblio import build_db, libpath, readonly, settings
from biblio.web.classify_api import paths

router = APIRouter(prefix="/api/settings")


@router.get("")
def read() -> dict:
    keys = settings.load_keys()
    return {
        "path": str(settings.secrets_path().resolve()),
        "keys": {
            name: {"set": name in keys, "hint": settings.masked(keys[name]) if name in keys else None, "get_url": url}
            for name, (_env, url) in settings.KEYS.items()
        },
    }


SAMPLE = 400


def library_state() -> dict:
    """The library folder of this machine, and how many of a sample of books are found in it."""
    lib, man, structure = paths()
    root, origin = libpath.source(man.parent, structure)
    found = total = 0
    if lib.exists():
        db = sqlite3.connect(lib)
        rows = db.execute("SELECT path FROM files ORDER BY random() LIMIT ?", (SAMPLE,)).fetchall()
        total, found = len(rows), sum(Path(r[0]).is_file() for r in rows)
        db.close()
    return {"path": str(root), "origin": origin, "exists": root.is_dir(), "sample": total, "found": found}


class LibraryPath(BaseModel):
    path: str


@router.get("/library")
def read_library() -> dict:
    return library_state()


@router.put("/library")
def write_library(body: LibraryPath) -> dict:
    """Point this machine at another copy of the library (SSD, Dropbox folder...) and rebuild library.db for it."""
    root = Path(body.path.strip()).expanduser()
    if not body.path.strip() or not root.is_absolute():
        raise HTTPException(422, "Indiquer le chemin complet du dossier (ex. /Users/.../Dropbox/Bibliotheque_Cedric)")
    if not root.is_dir():
        raise HTTPException(422, f"Dossier introuvable : {root}")
    _, man, structure = paths()
    libpath.set_root(root, man.parent)
    build_db.build(man.parent, structure)
    return library_state()


class Mode(BaseModel):
    read_only: bool


@router.put("/read-only")
def write_read_only(body: Mode) -> dict:
    """Read-only mode of this machine (family members who only read the shared library)."""
    _, man, _ = paths()
    readonly.set_enabled(body.read_only, man.parent)
    return {"read_only": readonly.enabled(man.parent)}


class KeyValue(BaseModel):
    value: str | None = None


@router.put("/{name}")
def write(name: str, body: KeyValue) -> dict:
    if name not in settings.KEYS:
        raise HTTPException(404, "Clé inconnue")
    settings.save_key(name, body.value)
    return {"name": name, "set": bool(body.value and body.value.strip())}
