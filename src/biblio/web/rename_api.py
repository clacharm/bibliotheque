"""Rename the book files from their metadata (`Author_Title_Series_NN.ext`), with a preview and a journal to undo.

A rename stays in the same folder (os.rename: instant, nothing is copied or deleted). The manifest (source of truth)
and library.db follow; every rename is written to the `renames` table, batch by batch, so a batch can be put back.
"""

import os
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from biblio import libpath
from biblio.filenames import target_name
from biblio.manual_zip import tagged
from biblio.web import meta_api
from biblio.web.classify_api import library_rw
from biblio.web.import_api import library_dir
from biblio.web.meta_api import write_report

router = APIRouter(prefix="/api/rename")

JOURNAL = """
CREATE TABLE IF NOT EXISTS renames (
    id INTEGER PRIMARY KEY, batch TEXT, sha1 TEXT, src TEXT NOT NULL, dst TEXT NOT NULL, at TEXT, undone_at TEXT
);
"""
SURE = 0.9  # a proposal at or above this counts as validated, like for the metadata written in the EPUB
LOCK = threading.Lock()
JOB: dict = {
    "running": False,
    "phase": "",
    "done": 0,
    "total": 0,
    "current": "",
    "error": "",
    "stop": False,
    "report": "",
}


def manifest() -> sqlite3.Connection:
    db = meta_api.manifest()
    db.executescript(JOURNAL)
    return db


def validated_sha1s(man: sqlite3.Connection) -> set[str]:
    rows = man.execute(
        "SELECT sha1 FROM enrichment WHERE status = 'accepted' OR (status = 'proposed' AND confidence >= ?)", (SURE,)
    )
    return {r[0] for r in rows}


def plan(lib: sqlite3.Connection, man: sqlite3.Connection, scope: str) -> tuple[list[dict], dict]:
    """The renames to do and what was left alone (counts by reason)."""
    ok = validated_sha1s(man) if scope == "validated" else None
    read = {r[0] for r in man.execute("SELECT sha1 FROM epub_state WHERE opf IS NOT NULL AND error IS NULL")}
    in_manifest = {r[0] for r in man.execute("SELECT dest FROM files WHERE status = 'copied'")}
    root = library_dir()
    rows = lib.execute(
        """SELECT f.id, f.sha1, f.path, f.ext, f.part, w.id AS work_id, w.title, w.author, w.series, w.series_index, w.meta_diff
           FROM files f JOIN works w ON w.id = f.work_id ORDER BY w.id, f.id"""
    ).fetchall()
    moves: list[dict] = []
    left = {"déjà bien nommés": 0, "métadonnées non validées": 0, "fichier introuvable": 0, "chapitre de manuel": 0, "EPUB non vérifié": 0, "EPUB différent de la fiche": 0, "pas un EPUB": 0,
            "absents du manifeste": 0}  # fmt: skip
    taken: set[str] = set()
    for r in rows:
        src = Path(r["path"])
        if r["part"] is not None:
            left["chapitre de manuel"] += 1
        elif scope == "matching" and r["ext"] != ".epub":
            left["pas un EPUB"] += 1
        elif scope == "matching" and r["sha1"] not in read:
            left["EPUB non vérifié"] += 1  # its metadata was never read (page Métadonnées des EPUB, step 1)
        elif scope == "matching" and r["meta_diff"]:
            left["EPUB différent de la fiche"] += 1
        elif ok is not None and r["sha1"] not in ok:
            left["métadonnées non validées"] += 1
        elif not src.is_file():
            left["fichier introuvable"] += 1
        elif libpath.relative(src, root) not in in_manifest and str(src) not in in_manifest:
            left["absents du manifeste"] += 1
        else:
            name = target_name(r["author"], r["title"], r["series"], r["series_index"], r["ext"])
            if name == src.name:
                left["déjà bien nommés"] += 1
                taken.add(str(src).lower())
                continue
            dst = src.with_name(name)
            if str(dst).lower() in taken or (dst.exists() and not dst.samefile(src)):
                dst = tagged(dst, r["sha1"][:8])
            taken.add(str(dst).lower())
            moves.append({"file_id": r["id"], "work_id": r["work_id"], "sha1": r["sha1"], "src": str(src), "dst": str(dst),
                          "title": r["title"]})  # fmt: skip
    return moves, left


def move_one(lib: sqlite3.Connection, man: sqlite3.Connection, root: Path, batch: str, m: dict) -> None:
    src, dst = Path(m["src"]), Path(m["dst"])
    if dst.exists():
        raise FileExistsError("le nom est déjà pris")
    os.rename(src, dst)
    relative_src, relative_dst = libpath.relative(src, root), libpath.relative(dst, root)
    man.execute(
        "UPDATE files SET dest = ? WHERE dest IN (?, ?) AND status = 'copied'", (relative_dst, relative_src, str(src))
    )
    if man.execute("SELECT 1 FROM sqlite_master WHERE name = 'merged'").fetchone():
        man.execute("UPDATE merged SET dest = ? WHERE dest IN (?, ?)", (relative_dst, relative_src, str(src)))
    man.execute(
        "INSERT INTO renames(batch, sha1, src, dst, at) VALUES (?, ?, ?, ?, datetime('now'))",
        (batch, m["sha1"], relative_src, relative_dst),
    )
    lib.execute("UPDATE files SET path = ? WHERE id = ?", (str(dst), m["file_id"]))
    row = lib.execute("SELECT filenames FROM search WHERE rowid = ?", (m["work_id"],)).fetchone()
    if row and row[0]:
        lib.execute(
            "UPDATE search SET filenames = ? WHERE rowid = ?", (row[0].replace(src.name, dst.name), m["work_id"])
        )
    man.commit()
    lib.commit()


def start(phase: str, work) -> None:
    with LOCK:
        if JOB["running"]:
            raise HTTPException(409, "Un renommage est déjà en cours")
        JOB.update(running=True, phase=phase, done=0, total=0, current="", error="", stop=False, report="")
    threading.Thread(target=work, daemon=True).start()


class Scope(BaseModel):
    scope: str = Field("matching", pattern="^(matching|validated|all)$")  # matching: the EPUB says what the record says


class ApplyRequest(Scope):
    limit: int | None = Field(None, ge=1)


@router.post("/preview")
def preview(body: Scope) -> dict:
    moves, left = plan(library_rw(), manifest(), body.scope)
    return {
        "to_rename": len(moves),
        "left": left,
        "sample": [{"from": Path(m["src"]).name, "to": Path(m["dst"]).name} for m in moves[:40]],
    }


@router.post("/apply")
def apply(body: ApplyRequest) -> dict:
    if not library_dir().parent.is_dir():
        raise HTTPException(503, f"Disque de la bibliothèque absent : {library_dir().parent}")

    def work() -> None:
        began = time.monotonic()
        batch = f"{datetime.now():%Y%m%d-%H%M%S}"
        lib, man = library_rw(), manifest()
        done: list[dict] = []
        errors: list[str] = []
        try:
            moves, left = plan(lib, man, body.scope)
            todo = moves[: body.limit] if body.limit else moves
            JOB["total"] = len(todo)
            for n, m in enumerate(todo, 1):
                if JOB["stop"]:
                    break
                JOB.update(done=n - 1, current=Path(m["src"]).name)
                try:
                    move_one(lib, man, library_dir(), batch, m)
                    done.append(m)
                except (OSError, sqlite3.Error) as exc:
                    lib.rollback()
                    errors.append(f"`{Path(m['src']).name}` : {exc}")
            JOB["done"] = len(done)
            head = (
                f"*{datetime.now():%d/%m/%Y %H:%M}, {len(done)} fichier(s) renommé(s) en "
                f"{(time.monotonic() - began) / 60:.1f} min. Lot `{batch}` : annulable depuis la page.*"
            )
            lines = ["# Noms des fichiers : résultat", "", head, ""]
            lines += [f"- laissés tels quels, {why} : {n}" for why, n in left.items() if n]
            lines += [
                "",
                f"## Renommés ({len(done)})",
                "",
                *[f"- `{Path(m['src']).name}` → `{Path(m['dst']).name}`" for m in done],
            ]
            if errors:
                lines += ["", f"## Erreurs ({len(errors)})", "", *[f"- {e}" for e in errors]]
            JOB["report"] = write_report("renommage", lines)
        except Exception as exc:  # noqa: BLE001 - shown on the page
            JOB["error"] = str(exc)
        finally:
            man.close()
            JOB["running"] = False

    start("apply", work)
    return {"started": True}


@router.post("/undo")
def undo() -> dict:
    """Put back the names of the last batch that was not undone."""

    def work() -> None:
        lib, man = library_rw(), manifest()
        root = library_dir()
        try:
            last = man.execute("SELECT batch FROM renames WHERE undone_at IS NULL ORDER BY id DESC LIMIT 1").fetchone()
            if last is None:
                JOB["error"] = "Aucun renommage à annuler"
                return
            rows = man.execute(
                "SELECT id, sha1, src, dst FROM renames WHERE batch = ? AND undone_at IS NULL ORDER BY id DESC",
                (last[0],),
            ).fetchall()
            JOB["total"] = len(rows)
            back, errors = 0, []
            for n, r in enumerate(rows, 1):
                if JOB["stop"]:
                    break
                JOB.update(done=n - 1, current=Path(r["dst"]).name)
                cur, old = Path(libpath.resolve(r["dst"], root)), Path(libpath.resolve(r["src"], root))
                try:
                    if old.exists() or not cur.is_file():
                        raise FileExistsError("l'ancien nom est pris ou le fichier a bougé")
                    os.rename(cur, old)
                    man.execute(
                        "UPDATE files SET dest = ? WHERE dest IN (?, ?) AND status = 'copied'",
                        (r["src"], r["dst"], str(cur)),
                    )
                    lib.execute("UPDATE files SET path = ? WHERE path = ?", (str(old), str(cur)))
                    lib.execute(
                        "UPDATE search SET filenames = replace(filenames, ?, ?) WHERE filenames LIKE ?",
                        (cur.name, old.name, f"%{cur.name}%"),
                    )
                    man.execute("UPDATE renames SET undone_at = datetime('now') WHERE id = ?", (r["id"],))
                    man.commit()
                    lib.commit()
                    back += 1
                except (OSError, sqlite3.Error) as exc:
                    lib.rollback()
                    errors.append(f"`{cur.name}` : {exc}")
            JOB["done"] = back
            JOB["report"] = write_report(
                "renommage-annule",
                [
                    "# Noms des fichiers : annulation",
                    "",
                    f"*Lot `{last[0]}` : {back} nom(s) remis, {len(errors)} erreur(s).*",
                    "",
                    *[f"- {e}" for e in errors],
                ],
            )
        except Exception as exc:  # noqa: BLE001
            JOB["error"] = str(exc)
        finally:
            man.close()
            JOB["running"] = False

    start("undo", work)
    return {"started": True}


@router.post("/cancel")
def cancel() -> dict:
    JOB["stop"] = True
    return {"stopping": JOB["running"]}


@router.get("/status")
def status() -> dict:
    man = manifest()
    try:
        last = man.execute(
            "SELECT batch, count(*) FROM renames WHERE undone_at IS NULL GROUP BY batch ORDER BY batch DESC LIMIT 1"
        ).fetchone()
    finally:
        man.close()
    return {**JOB, "last_batch": last[0] if last else None, "last_batch_count": last[1] if last else 0}


@router.get("/report")
def report() -> dict:
    path = Path(JOB["report"]) if JOB["report"] else None
    if path is None or not path.is_file():
        raise HTTPException(404, "Pas encore de rapport")
    return {"path": str(path), "markdown": path.read_text(encoding="utf-8")}
