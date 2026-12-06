"""The Markdown reports the import and the metadata pages write: list them, show one, open it in a text editor or the Finder.

Only files of the two report folders can be reached (a path outside them is refused).
"""

import subprocess
import sys
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from biblio.web.import_api import inbox_dir, processed_dir
from biblio.web.meta_api import backup_dir

router = APIRouter(prefix="/api/reports")


def report_dirs() -> dict[str, Path]:
    return {
        "import": processed_dir(inbox_dir(), "rapports"),
        "metadonnees": backup_dir().parent / "rapports-metadonnees",
    }


def checked(path: str) -> Path:
    """The report file behind a path from the page, or an error when it is not one of ours."""
    target = Path(path).resolve()
    if (
        target.suffix.lower() == ".md"
        and target.is_file()
        and any(d.resolve() in target.parents for d in report_dirs().values())
    ):
        return target
    raise HTTPException(404, "Rapport introuvable")


@router.get("")
def list_reports() -> dict:
    found = []
    for kind, folder in report_dirs().items():
        if folder.is_dir():
            for f in folder.glob("*.md"):
                found.append({"kind": kind, "name": f.name, "path": str(f), "at": f.stat().st_mtime})
    found.sort(key=lambda r: -r["at"])
    for r in found:
        r["label"] = (
            f"{datetime.fromtimestamp(r.pop('at')):%d/%m/%Y %H:%M} · {r['name'].removeprefix('import-').removeprefix('metadonnees-').removesuffix('.md')}"
        )
    return {"reports": found[:60]}


@router.get("/read")
def read_report(path: str = Query(...)) -> dict:
    target = checked(path)
    return {"path": str(target), "markdown": target.read_text(encoding="utf-8")}


class OpenReport(BaseModel):
    path: str
    reveal: bool = False  # show it in the Finder instead of opening it


@router.post("/open")
def open_report(body: OpenReport) -> dict:
    target = checked(body.path)
    if sys.platform == "darwin":
        cmd = ["open", "-R", str(target)] if body.reveal else ["open", "-t", str(target)]  # -t: the default text editor
    elif sys.platform.startswith("win"):
        cmd = ["explorer", f"/select,{target}"] if body.reveal else ["notepad", str(target)]
    else:
        cmd = ["xdg-open", str(target.parent if body.reveal else target)]
    subprocess.run(cmd, check=False)
    return {"opened": str(target)}
