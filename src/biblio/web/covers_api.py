"""Serve cover thumbnails for works (generated lazily, cached on disk)."""

import threading
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from biblio.covers import cached_cover
from biblio.web.classify_api import library_rw, paths

router = APIRouter(prefix="/api/cover")
_slots = threading.Semaphore(3)  # at most three thumbnails rendered at once while a grid loads


@router.get("/{work_id}")
def cover(work_id: int) -> FileResponse:
    lib = library_rw()
    files = lib.execute(
        "SELECT sha1, path, ext FROM files WHERE work_id = ?"
        " ORDER BY CASE ext WHEN '.epub' THEN 0 WHEN '.pdf' THEN 1 ELSE 2 END, part_order",
        (work_id,),
    ).fetchall()
    cache = paths()[0].parent / "covers"
    with _slots:
        for f in files:
            found = cached_cover(cache, f["sha1"], Path(f["path"]), f["ext"])
            if found:
                return FileResponse(found, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=3600"})
    raise HTTPException(404, "Pas de couverture")
