"""Look for a newer release on GitHub and install it from the application (Réglages → Mise à jour)."""

import os

from fastapi import APIRouter, HTTPException

from biblio import __version__, updater

router = APIRouter(prefix="/api/update")

CONFIG = updater.UpdaterConfig(repo="clacharm/bibliotheque", app_name="Bibliotheque", current_version=__version__)


@router.get("/check")
def check_update() -> dict:
    return updater.check(CONFIG).to_dict()


@router.post("/install")
def install_update() -> dict:
    kind, app_pid, app_exe = updater.current_kind()
    status = updater.check(CONFIG, kind=kind)
    if status.error:
        raise HTTPException(status_code=502, detail=status.error)
    if not status.newer:
        raise HTTPException(status_code=409, detail="Bibliothèque est déjà à jour")
    if not status.can_install or not status.asset:
        raise HTTPException(status_code=409, detail=status.reason or "installation impossible ici")
    asset = updater.Asset(name=status.asset, url=status.asset_url or "", size=0)
    try:
        plan = updater.install(
            CONFIG,
            asset,
            kind=kind,
            app_exe=app_exe,
            app_pid=app_pid,
            own_pid=os.getpid(),
            cache_dir=updater.cache_dir(CONFIG.app_name),
        )
    except updater.UpdateError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {"version": status.latest, "package": plan.package, "restarting": plan.restarting, "message": plan.message}
