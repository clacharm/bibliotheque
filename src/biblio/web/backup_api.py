"""State of the manifest.db sync between machines, and the two ways out of a conflict."""

from pathlib import Path

from fastapi import APIRouter, HTTPException

from biblio import backup, build_db
from biblio.web.classify_api import paths

router = APIRouter(prefix="/api/backup")


def remote() -> str:
    _, man, _ = paths()
    return backup.remote_for(Path(man).parent)


@router.get("/status")
def status() -> dict:
    return backup.STATUS


@router.post("/take-remote")
def take_remote() -> dict:
    """Replace this machine's database by the other machine's snapshot (ours is kept in data/backup/)."""
    if backup.STATUS.get("status") != "conflict":
        raise HTTPException(409, "Pas de conflit à résoudre")
    _, man, _ = paths()
    data = Path(man).parent
    backup.restore(data, remote(), force=True)
    backup.write_state(data, backup.STATUS["remote"], backup.last_change(data / "manifest.db"))
    build_db.build(data)
    backup.STATUS["status"] = "restored"
    return {"ok": True, "message": "Base de l'autre machine reprise. Relancer le serveur."}


@router.post("/keep-mine")
def keep_mine() -> dict:
    """Keep this machine's database: it becomes the newest one on the remote at the next snapshot."""
    if backup.STATUS.get("status") != "conflict":
        raise HTTPException(409, "Pas de conflit à résoudre")
    _, man, _ = paths()
    data = Path(man).parent
    backup.write_state(data, backup.STATUS["remote"], backup.last_change(data / "manifest.db"))
    backup.STATUS["status"] = "current"
    backup.run(data, remote())
    return {"ok": True}
