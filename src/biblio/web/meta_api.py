"""Metadata inside the EPUB files: compare with the library, write the validated metadata into the books.

A book's metadata counts as validated when it was accepted (by hand, or a proposal accepted: the page can accept
every proposal at 90 % and above first). Writing changes the OPF of the EPUB in place, after keeping a copy of the
original only when the metadata is not certain (below 90 %), and leaves the file's identity in the library untouched (see meta_sync).
"""

import json
import shutil
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from biblio import epub_meta, meta_sync
from biblio.epub_meta import MetaError
from biblio.web import enrich_api
from biblio.web.classify_api import library_rw, paths
from biblio.web.works_api import manual_enrichment

router = APIRouter(prefix="/api/meta")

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
FIELD_LABELS = {
    "title": "titre", "author": "auteur", "year": "année", "publisher": "éditeur", "language": "langue", "isbn": "ISBN",
    "series": "série", "series_index": "tome", "summary": "résumé", "subjects": "sujets",
}  # fmt: skip


def manifest() -> sqlite3.Connection:
    man = enrich_api.manifest()
    man.executescript(meta_sync.SCHEMA)
    return man


def backup_dir() -> Path:
    _, man, _ = paths()
    return man.parent / "epub-originaux"


def validated_shas(man: sqlite3.Connection) -> set[str]:
    return {r[0] for r in man.execute("SELECT sha1 FROM enrichment WHERE status = 'accepted'")}


CERTAIN = 0.9  # at or above this (or checked by hand) the metadata is trusted: no copy of the original is kept


def needs_backup(man: sqlite3.Connection, sha1: str) -> bool:
    """A copy of the original is kept only when the metadata is not certain (accepted below 90 %, not typed or checked by hand)."""
    row = man.execute("SELECT status, source, confidence FROM enrichment WHERE sha1 = ?", (sha1,)).fetchone()
    return not (
        row and row["status"] == "accepted" and (row["source"] == "manual" or (row["confidence"] or 0) >= CERTAIN)
    )


def work_base(lib: sqlite3.Connection, work_id: int) -> dict:
    row = lib.execute(f"SELECT {meta_sync.BASE_COLUMNS} FROM works w WHERE w.id = ?", (work_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Livre introuvable")
    return meta_sync.base_of(row)


def writable_values(base: dict) -> dict:
    return {k: v for k, v in base.items() if v not in (None, "", [])}


def write_one(src: Path, sha1: str, values: dict, keep_original: bool) -> list[str]:
    """Rewrite the OPF of one book in place. [] when it already says the same; MetaError when it cannot be done safely."""
    if not src.is_file():
        raise MetaError("fichier introuvable (disque ou Dropbox pas prêt ?)")
    tmp = src.with_name(f".{src.name}.meta-partial")
    try:
        changed = epub_meta.write_meta(src, tmp, values)
        if not changed:
            return []
        if keep_original:
            saved = backup_dir() / f"{sha1}.epub"
            if not saved.exists():
                saved.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, saved)
        tmp.replace(src)
    except OSError as exc:
        raise MetaError(str(exc)) from exc
    finally:
        tmp.unlink(missing_ok=True)
    return changed


def after_write(lib: sqlite3.Connection, man: sqlite3.Connection, file_id: int, sha1: str, path: Path) -> None:
    lib.execute("UPDATE files SET size = ? WHERE id = ?", (path.stat().st_size, file_id))
    meta_sync.read_into_cache(man, sha1, path, written=True)


# ------------------------------------------------------------------------------------------------ one book
def epub_file(lib: sqlite3.Connection, file_id: int) -> sqlite3.Row:
    row = lib.execute("SELECT id, work_id, sha1, path, ext FROM files WHERE id = ?", (file_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Fichier inconnu")
    if row["ext"] != ".epub":
        raise HTTPException(422, "Seuls les EPUB portent des métadonnées écrites")
    return row


@router.get("/file/{file_id}")
def compare_file(file_id: int) -> dict:
    """What the library and the EPUB say, field by field, with the differences."""
    lib, man = library_rw(), manifest()
    meta_sync.ensure_library(lib)
    row = epub_file(lib, file_id)
    base = work_base(lib, row["work_id"])
    path = Path(row["path"])
    if not path.is_file():
        raise HTTPException(503, "Le livre est sur un disque ou un dossier Dropbox pas disponible")
    epub = meta_sync.read_into_cache(man, row["sha1"], path)
    if epub is None:
        err = man.execute("SELECT error FROM epub_state WHERE sha1 = ?", (row["sha1"],)).fetchone()
        raise HTTPException(422, (err and err[0]) or "EPUB illisible")
    differs = epub_meta.differences(base, epub)
    lib.execute("UPDATE works SET meta_diff = ? WHERE id = ?", (int(bool(differs)), row["work_id"]))
    lib.commit()
    state = man.execute("SELECT written_at FROM epub_state WHERE sha1 = ?", (row["sha1"],)).fetchone()
    return {
        "file_id": file_id, "base": base, "epub": epub, "differences": differs, "labels": FIELD_LABELS,
        "validated": row["sha1"] in validated_shas(man), "written_at": state[0] if state else None,
    }  # fmt: skip


@router.post("/file/{file_id}/write")
def write_file(file_id: int) -> dict:
    """Write the library's record of the book into its EPUB (the book's own page: « Écrire dans l'EPUB »)."""
    lib, man = library_rw(), manifest()
    row = epub_file(lib, file_id)
    base = work_base(lib, row["work_id"])
    path = Path(row["path"])
    try:
        changed = write_one(path, row["sha1"], writable_values(base), needs_backup(man, row["sha1"]))
    except MetaError as exc:
        raise HTTPException(422, str(exc)) from exc
    if changed:
        after_write(lib, man, file_id, row["sha1"], path)
    meta_sync.refresh_flags(lib, man, [row["work_id"]])
    return {"changed": [FIELD_LABELS.get(c, c) for c in changed]}


@router.post("/work/{work_id}/validate")
def validate(work_id: int) -> dict:
    """Accept the book's current metadata as correct (by hand) and write it into its EPUB files."""
    lib, man = library_rw(), manifest()
    meta_sync.ensure_library(lib)
    base = work_base(lib, work_id)
    files = lib.execute("SELECT id, sha1, path, ext FROM files WHERE work_id = ? ORDER BY id", (work_id,)).fetchall()
    if not files:
        raise HTTPException(422, "Ce livre n'a pas de fichier")
    row = lib.execute("SELECT doi, arxiv_id, url FROM works WHERE id = ?", (work_id,)).fetchone()
    meta = {k: base[k] for k in ("isbn", "year", "publisher", "language", "summary") if base[k] not in (None, "")}
    meta |= {"subjects": base["subjects"]} if base["subjects"] else {}
    meta |= {k: row[k] for k in ("doi", "arxiv_id", "url") if row[k]}
    with man:
        for f in files:
            manual_enrichment(man, f["sha1"], meta, {"author": base["author"], "title": base["title"]})
    written, problems = [], []
    for f in files:
        if f["ext"] != ".epub":
            continue
        try:
            changed = write_one(
                Path(f["path"]), f["sha1"], writable_values(base), keep_original=False
            )  # checked by hand just now
            if changed:
                after_write(lib, man, f["id"], f["sha1"], Path(f["path"]))
            written.append(len(changed))
        except MetaError as exc:
            problems.append(f"{Path(f['path']).name} : {exc}")
    meta_sync.refresh_flags(lib, man, [work_id])
    return {"validated": True, "epubs": len(written), "changed": sum(written), "problems": problems}


# ------------------------------------------------------------------------------------------------ the whole library
def start(phase: str, work) -> None:
    with LOCK:
        if JOB["running"]:
            raise HTTPException(409, "Une opération sur les métadonnées est déjà en cours")
        JOB.update(running=True, phase=phase, done=0, total=0, current="", error="", stop=False, report="")
    threading.Thread(target=work, daemon=True).start()


def write_report(kind: str, lines: list[str]) -> str:
    folder = backup_dir().parent / "rapports-metadonnees"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"metadonnees-{datetime.now():%Y%m%d-%H%M%S}-{kind}.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return str(path)


class CheckRequest(BaseModel):
    recheck: bool = False  # read again the books already read
    limit: int | None = Field(None, ge=1)  # read at most this many books, then stop (the next run goes on)


@router.post("/check")
def check_all(body: CheckRequest) -> dict:
    """Read the metadata of every EPUB (those not read yet, or changed since) and flag the books that differ."""

    def work() -> None:
        began = time.monotonic()
        try:
            lib, man = library_rw(), manifest()
            meta_sync.ensure_library(lib)
            rows = lib.execute("SELECT id, sha1, path FROM files WHERE ext = '.epub' ORDER BY id").fetchall()
            known = {
                r[0]: (r[1], r[2]) for r in man.execute("SELECT sha1, checked_size, checked_mtime FROM epub_state")
            }
            JOB["total"] = len(rows)
            unreadable = reads = 0
            for n, r in enumerate(rows, 1):
                if JOB["stop"]:
                    break
                JOB.update(done=n - 1, current=Path(r["path"]).name)
                path = Path(r["path"])
                key = meta_sync.stat_key(path)
                if key is None:
                    continue
                if not body.recheck and known.get(r["sha1"]) == key:
                    continue
                if body.limit and reads >= body.limit:
                    break
                reads += 1
                if meta_sync.read_into_cache(man, r["sha1"], path) is None:
                    unreadable += 1
            flagged = meta_sync.refresh_flags(lib, man)
            JOB["done"] = JOB["total"] if not JOB["stop"] else JOB["done"]
            JOB["report"] = write_report(
                "verification",
                ["# Métadonnées des EPUB : vérification", "",
                 f"*{datetime.now():%d/%m/%Y %H:%M}, {len(rows)} EPUB examinés en {(time.monotonic() - began) / 60:.1f} min.*", "",
                 f"- Livres dont les métadonnées de l'EPUB **diffèrent** de la bibliothèque : **{flagged}**",
                 f"- EPUB illisibles : {unreadable}", "",
                 "Le badge « différent » est affiché sur ces livres ; ouvrez la fiche pour voir champ par champ ce qui diffère."],
            )  # fmt: skip
        except Exception as exc:  # noqa: BLE001 - shown on the page
            JOB["error"] = str(exc)
        finally:
            JOB["running"] = False

    start("check", work)
    return {"started": True}


class WriteRequest(BaseModel):
    accept_from: float | None = Field(0.9, ge=0.5, le=1)  # proposals at or above this are accepted first (None: not)
    keep_originals: bool = True
    work_ids: list[int] | None = None  # None: every validated book
    limit: int | None = Field(None, ge=1)  # open at most this many books (those known to be up to date do not count)


@router.post("/write")
def write_all(body: WriteRequest) -> dict:
    """Accept the sure proposals, then write the validated metadata into the EPUB files that do not say the same."""

    def work() -> None:
        began = time.monotonic()
        try:
            lib, man = library_rw(), manifest()
            meta_sync.ensure_library(lib)
            accepted = 0
            if body.accept_from:
                shas = [
                    r[0]
                    for r in man.execute(
                        "SELECT sha1 FROM enrichment WHERE status = 'proposed' AND confidence >= ?", (body.accept_from,)
                    )
                ]
                if shas:
                    accepted = enrich_api.decide_sha1s(shas, "accepted")["updated"]
            validated = validated_shas(man)
            query = (
                "SELECT f.id, f.work_id, f.sha1, f.path FROM files f WHERE f.ext = '.epub'"
                + (f" AND f.work_id IN ({','.join('?' * len(body.work_ids))})" if body.work_ids else "")
                + " ORDER BY f.id"
            )
            rows = [r for r in lib.execute(query, body.work_ids or []).fetchall() if r["sha1"] in validated]
            JOB["total"] = len(rows)
            written: list[tuple[str, list[str]]] = []
            states = {
                r[0]: (json.loads(r[1]), r[2], r[3])
                for r in man.execute(
                    "SELECT sha1, opf, checked_size, checked_mtime FROM epub_state WHERE opf IS NOT NULL"
                )
            }
            opened = same = 0
            problems: list[str] = []
            for n, r in enumerate(rows, 1):
                if JOB["stop"]:
                    break
                path = Path(r["path"])
                JOB.update(done=n - 1, current=path.name)
                base = work_base(lib, r["work_id"])
                cached = states.get(r["sha1"])
                if (
                    cached
                    and (cached[1], cached[2]) == meta_sync.stat_key(path)
                    and not epub_meta.differences(base, cached[0])
                ):
                    same += 1  # read before and already saying the same: the book is not opened again
                    continue
                if body.limit and opened >= body.limit:
                    break
                opened += 1
                try:
                    changed = write_one(
                        path, r["sha1"], writable_values(work_base(lib, r["work_id"])), body.keep_originals
                    )
                    if changed:
                        after_write(lib, man, r["id"], r["sha1"], path)
                        written.append((path.name, changed))
                    else:
                        same += 1
                except (MetaError, HTTPException) as exc:
                    problems.append(f"`{path.name}` : {getattr(exc, 'detail', exc)}")
            lib.commit()
            meta_sync.refresh_flags(lib, man)
            JOB["done"] = len(written) + same + len(problems)
            lines = ["# Métadonnées des EPUB : écriture", "",
                     f"*{datetime.now():%d/%m/%Y %H:%M}, {len(rows)} EPUB de livres validés, en {(time.monotonic() - began) / 60:.1f} min.*", "",
                     f"- Propositions acceptées avant l'écriture (confiance de {int((body.accept_from or 0) * 100)} % et plus) : **{accepted}**",
                     f"- EPUB réécrits : **{len(written)}**", f"- EPUB qui disaient déjà la même chose : {same}", f"- Erreurs : {len(problems)}",
                     "- Un original est gardé dans `epub-originaux/` (dossier des données) seulement pour les livres dont la certitude est inférieure à 90 % et qui n'ont pas été validés à la main." if body.keep_originals else "- Aucun original gardé.", ""]  # fmt: skip
            if problems:
                lines += ["## Erreurs", "", *[f"- {p}" for p in problems], ""]
            if written:
                lines += [
                    "## Réécrits",
                    "",
                    *[
                        f"- `{name}` : {', '.join(FIELD_LABELS.get(c, c) for c in fields)}"
                        for name, fields in written[:2000]
                    ],
                    "",
                ]
            JOB["report"] = write_report("ecriture", lines)
        except Exception as exc:  # noqa: BLE001
            JOB["error"] = str(exc)
        finally:
            JOB["running"] = False

    start("write", work)
    return {"started": True}


@router.post("/cancel")
def cancel() -> dict:
    JOB["stop"] = True
    return {"stopping": JOB["running"]}


@router.get("/status")
def status() -> dict:
    lib, man = library_rw(), manifest()
    meta_sync.ensure_library(lib)
    return {
        **JOB,
        "epubs": lib.execute("SELECT count(*) FROM files WHERE ext = '.epub'").fetchone()[0],
        "flagged": lib.execute("SELECT count(*) FROM works WHERE meta_diff = 1").fetchone()[0],
        "read": man.execute("SELECT count(*) FROM epub_state WHERE opf IS NOT NULL").fetchone()[0],
        "written": man.execute("SELECT count(*) FROM epub_state WHERE written_at IS NOT NULL").fetchone()[0],
        "validated": len(validated_shas(man)),
        "sure_proposals": man.execute(
            "SELECT count(*) FROM enrichment WHERE status = 'proposed' AND confidence >= 0.9"
        ).fetchone()[0],
    }


@router.get("/report")
def report() -> dict:
    path = Path(JOB["report"]) if JOB["report"] else None
    if path is None or not path.is_file():
        raise HTTPException(404, "Pas encore de rapport")
    return {"path": str(path), "markdown": path.read_text(encoding="utf-8")}
