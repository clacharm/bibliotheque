"""First start of the app on a machine: no manifest.db yet. Point at the library folder, take the base from Dropbox."""

from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from biblio import backup, build_db, libpath
from biblio.web.classify_api import paths

router = APIRouter(prefix="/api/first-run")


def needed() -> bool:
    _, man, _ = paths()
    return not man.is_file()


class Setup(BaseModel):
    path: str
    backup: str | None = None  # rclone remote or local folder holding the snapshots; empty: Dropbox


@router.get("")
def state() -> dict:
    _, man, structure = paths()
    default = ""
    try:
        default = str(libpath.root(man.parent, structure))
    except (OSError, KeyError):
        pass
    return {"needed": needed(), "default_path": default, "data": str(man.parent), "backup": backup.remote_for(man.parent)}


@router.post("")
def setup(body: Setup) -> dict:
    """Remember the library folder, download the newest base snapshot from Dropbox, build the search base."""
    if not needed():
        raise HTTPException(409, "La base existe déjà")
    root = Path(body.path.strip()).expanduser()
    if not root.is_dir():
        raise HTTPException(422, f"Dossier introuvable : {root}")
    _, man, structure = paths()
    data = man.parent
    libpath.set_root(root, data)
    if body.backup and body.backup.strip():
        chosen = body.backup.strip()
        if backup.is_local(chosen) and not Path(chosen).expanduser().is_dir():
            raise HTTPException(422, f"Dossier des sauvegardes introuvable : {chosen}")
        libpath.set_local(data, **{backup.LOCAL_KEY: chosen})
    remote = backup.remote_for(data)
    try:
        names = backup.remote_names(remote)
        if not names:
            raise HTTPException(502, "Aucune sauvegarde trouvée sur Dropbox (rclone configuré ? réseau ?)")
        backup.restore(data, remote)
    except SystemExit as exc:  # restore reports its failures this way
        raise HTTPException(502, str(exc)) from exc
    backup.write_state(data, names[-1], backup.last_change(man))
    works, files = build_db.build(data, structure)
    return {"ok": True, "works": works, "files": files}
