"""Look for books on a disk or a USB key: scan a folder you choose, then copy the ones you pick into the inbox.

The scan only reads. Files that are already in the library (same content fingerprint) are flagged. The copy never
moves or deletes anything on the disk it comes from; copies land in <inbox>/<disk or folder name>/..., where the
Import page checks duplicates and classifies before anything enters the library.
"""

import os
import shutil
import sqlite3
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from biblio.manual_zip import ext_of
from biblio.web.classify_api import paths
from biblio.web.import_api import BOOK_EXTENSIONS, inbox_dir, sha1_of

router = APIRouter(prefix="/api/discover")

MAX_FILES = 20000
SKIP_DIRS = {
    ".Trash",
    ".Trashes",
    ".Spotlight-V100",
    ".fseventsd",
    "System Volume Information",
    "$RECYCLE.BIN",
    "node_modules",
    ".git",
}
SKIP_UNDER = ("/System", "/Library", "/usr", "/bin", "/sbin", "/etc", "/private/etc", "/private/var/db")


class ScanBody(BaseModel):
    directory: str = Field(min_length=1)
    extensions: list[str] = []  # ".pdf" or "pdf"; empty: all the book formats
    min_size: int = Field(0, ge=0)


class CopyBody(BaseModel):
    directory: str
    paths: list[str] = Field(min_length=1)


def manifest() -> sqlite3.Connection:
    _, man, _ = paths()
    db = sqlite3.connect(f"file:{man}?mode=ro", uri=True, timeout=60)
    db.row_factory = sqlite3.Row
    return db


def clean_exts(exts: list[str]) -> set[str]:
    wanted = {("." + e.strip().lower().lstrip(".")) for e in exts if e.strip()}
    return wanted or set(BOOK_EXTENSIONS)


def check_directory(raw: str) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute() or not path.is_dir():
        raise HTTPException(404, f"Dossier introuvable : {raw} (disque ou clé non branché ?)")
    resolved = path.resolve()
    if resolved.as_posix().startswith(SKIP_UNDER):
        raise HTTPException(422, "Dossier système : choisissez un disque, une clé ou un dossier personnel")
    return resolved


def hidden_volume(name: str) -> bool:
    """System volumes and snapshots that are never a place to look for books."""
    return (
        name.startswith(".")
        or name in {"Recovery", "Preboot", "VM", "Update", "Hardware", "xarts", "iSCPreboot"}
        or (len(name) == 36 and name.count("-") == 4)
        or name.startswith("dmg.")
    )


@router.get("/volumes")
def volumes() -> dict:
    """Mounted disks and keys, and the usual personal folders, to pick the folder to scan."""
    out = []
    vol = Path("/Volumes")
    if vol.is_dir():
        out += [
            {"path": str(p), "label": p.name}
            for p in sorted(vol.iterdir())
            if p.is_dir() and not p.is_symlink() and not hidden_volume(p.name)
        ]
    home = Path.home()
    out += [{"path": str(home / n), "label": n} for n in ("Downloads", "Documents", "Desktop") if (home / n).is_dir()]
    return {"items": out}


@router.post("/scan")
def scan(body: ScanBody) -> dict:
    root = check_directory(body.directory)
    wanted = clean_exts(body.extensions)
    found: list[Path] = []
    truncated = False
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for name in filenames:
            if name.startswith(".") or ext_of(name) not in wanted:
                continue
            found.append(Path(dirpath) / name)
            if len(found) >= MAX_FILES:
                truncated = True
                break
        if truncated:
            break

    man = manifest()
    try:
        known_sizes = {r[0] for r in man.execute("SELECT DISTINCT size FROM files WHERE sha1 IS NOT NULL")}
        known_sha = {r[0] for r in man.execute("SELECT DISTINCT sha1 FROM files WHERE sha1 IS NOT NULL")}
    finally:
        man.close()
    items = []
    for p in found:
        try:
            size = p.stat().st_size
        except OSError:
            continue
        if size < body.min_size:
            continue
        in_library = False
        if size in known_sizes:  # fingerprint only the files that could be copies of a known one
            try:
                in_library = sha1_of(p) in known_sha
            except OSError:
                pass
        items.append(
            {
                "path": str(p),
                "rel": str(p.relative_to(root)),
                "name": p.name,
                "ext": ext_of(p),
                "size": size,
                "in_library": in_library,
            }
        )
    items.sort(key=lambda i: (i["in_library"], i["rel"].lower()))
    by_ext: dict[str, int] = {}
    for i in items:
        by_ext[i["ext"]] = by_ext.get(i["ext"], 0) + 1
    return {
        "directory": str(root),
        "total": len(items),
        "new": sum(not i["in_library"] for i in items),
        "by_ext": by_ext,
        "truncated": truncated,
        "items": items,
    }


@router.post("/copy")
def copy(body: CopyBody) -> dict:
    root = check_directory(body.directory)
    inbox = inbox_dir()
    if not inbox.parent.is_dir():
        raise HTTPException(503, f"Disque absent : {inbox.parent}")
    target_root = inbox / "Trouves" / (root.name or "disque")
    results = []
    for raw in body.paths:
        src = Path(raw)
        try:
            resolved = src.resolve()
        except OSError:
            results.append({"path": raw, "error": "Chemin illisible"})
            continue
        if root not in resolved.parents or ext_of(resolved) not in BOOK_EXTENSIONS or not resolved.is_file():
            results.append({"path": raw, "error": "Fichier refusé (hors du dossier scanné ou format inconnu)"})
            continue
        dst = target_root / resolved.relative_to(root)
        if dst.exists():
            results.append({"path": raw, "error": "Déjà copié", "saved": str(dst)})
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        part = dst.with_suffix(dst.suffix + ".part")
        try:
            shutil.copy2(resolved, part)
            part.rename(dst)
        except OSError as exc:
            part.unlink(missing_ok=True)
            results.append({"path": raw, "error": f"Échec : {exc.__class__.__name__}"})
            continue
        results.append({"path": raw, "saved": str(dst)})
    return {"folder": str(target_root), "results": results, "copied": sum("error" not in r for r in results)}
