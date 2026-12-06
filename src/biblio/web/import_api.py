"""Import of new books from an inbox folder, with duplicate detection.

scan   -> hash + read metadata of every book in the inbox, compare with library.db,
          return a verdict and a suggested category per file (stateless).
commit -> copy the chosen files into the library, register them in manifest.db
          (source of truth) and library.db, then send the inbox original (now a verified copy) to the Mac's trash.
`<inbox>_traites/` keeps the written reports only (and the zip archives that were unfolded).
"""

import hashlib
import json
import os
import shutil
import sqlite3
import tomllib
from collections import Counter
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from biblio import libpath, manual_zip
from biblio.build_db import author_key, normalize, refresh_work_authors, title_from_filename, work_key
from biblio.classify import Classifier, clean_author, epub_metadata
from biblio.copy_books import copy_one
from biblio.web.classify_api import UNDEFINED_GENRE, UNSORTED, library_rw, paths, valid_category

router = APIRouter(prefix="/api/import")

BOOK_EXTENSIONS = {".pdf", ".epub", ".mobi", ".azw3", ".djvu", ".cbz", ".cbr", ".chm", manual_zip.EXT}
PARKING = "_importes"
CHUNK = 4 * 1024 * 1024


def structure_cfg() -> dict:
    _, _, structure = paths()
    return tomllib.loads(structure.read_text(encoding="utf-8"))


INBOX_NAME = "A_importer"
LEGACY_INBOX = "/Volumes/Extreme SSD/Nouveautes"


def inbox_dir() -> Path:
    """The folder where new books are dropped: BIBLIO_INBOX, else `inbox` of data/local.toml, else an `A_importer`
    folder next to the library folder (in Dropbox: the folder the browser tool saves into), else the old SSD folder."""
    if os.environ.get("BIBLIO_INBOX"):
        return Path(os.environ["BIBLIO_INBOX"])
    _, man, _ = paths()
    if local := libpath.read_local(man.parent).get("inbox"):
        return Path(local)
    beside = library_dir().parent / INBOX_NAME
    return beside if beside.is_dir() else Path(LEGACY_INBOX)


def library_dir() -> Path:
    _, man, structure = paths()
    return libpath.root(man.parent, structure)


def sha1_of(path: Path) -> str:
    digest = hashlib.sha1()  # noqa: S324 - content fingerprint, not security
    with path.open("rb") as fh:
        while chunk := fh.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def inbox_books(inbox: Path) -> list[Path]:
    return [
        p
        for p in sorted(inbox.rglob("*"))
        if p.is_file()
        and manual_zip.ext_of(p) in BOOK_EXTENSIONS
        and PARKING not in p.relative_to(inbox).parts
        and not p.name.startswith(".")
    ]


def local_metadata(path: Path, ext: str) -> tuple[str | None, str | None]:
    """(author, title) that the file itself gives: an EPUB's OPF, a manual's manifest.json."""
    if ext == ".epub":
        return epub_metadata(str(path))
    if ext == manual_zip.EXT:
        try:
            return None, manual_zip.read_meta(path)["title"] or None
        except manual_zip.READ_ERRORS:
            return None, None
    return None, None


def remember_manual(manifest: Path, sha1: str, path: Path) -> None:
    """Keep a manual's manifest.json in manifest.db: library.db is then rebuilt without opening the archive."""
    man = sqlite3.connect(manifest, timeout=60)
    try:
        manual_zip.cached_meta(man, sha1, path)
    finally:
        man.close()


def suggest_category(lib: sqlite3.Connection, cfg: dict, path: Path, ext: str, akey: str, matches: list[dict]) -> str:
    if matches:
        return matches[0]["category"]
    if akey:
        row = lib.execute(
            """SELECT category FROM works WHERE author_key = ? AND category NOT IN (?, ?, 'Romans/Autres')
               GROUP BY category ORDER BY count(*) DESC LIMIT 1""",
            (akey, UNDEFINED_GENRE, UNSORTED),
        ).fetchone()
        if row:
            return row[0]
    return Classifier(cfg).classify(str(path), path.name, ext)[0]


def find_matches(lib: sqlite3.Connection, author: str | None, title: str) -> list[dict]:
    """Works with the same normalised author+title, else the same title only."""
    sql = """SELECT w.id, w.title, w.author, w.category, group_concat(f.ext) AS exts
             FROM works w JOIN files f ON f.work_id = w.id WHERE {} GROUP BY w.id LIMIT 5"""
    rows = lib.execute(sql.format("w.key = ?"), (work_key(author, title),)).fetchall()
    kind = "same"
    ntitle = normalize(title)
    if not rows and len(ntitle) >= 4:
        rows = lib.execute(sql.format("w.key LIKE ?"), (f"%|{ntitle}",)).fetchall()
        kind = "title_only"
    return [{**dict(r), "kind": kind, "exts": (r["exts"] or "").split(",")} for r in rows]


@router.get("/config")
def config() -> dict:
    inbox = inbox_dir()
    return {
        "inbox": str(inbox),
        "inbox_exists": inbox.is_dir(),
        "library": str(library_dir()),
        "library_exists": library_dir().parent.is_dir(),
    }


@router.post("/scan")
def scan() -> dict:
    inbox = inbox_dir()
    if not inbox.is_dir():
        raise HTTPException(404, f"Dossier introuvable : {inbox} (disque externe branche ?)")
    lib, cfg, seen = library_rw(), structure_cfg(), set()
    items = []
    for path in inbox_books(inbox):
        ext = manual_zip.ext_of(path)
        sha = sha1_of(path)
        author, title = local_metadata(path, ext)
        title = title or title_from_filename(path.name)
        author = clean_author(author) if author else None

        exact = lib.execute(
            "SELECT f.path, w.title FROM files f JOIN works w ON w.id = f.work_id WHERE f.sha1 = ?", (sha,)
        ).fetchone()
        matches = [] if exact else find_matches(lib, author, title)
        if exact or sha in seen:
            verdict = "exact"
        elif matches and ext in matches[0]["exts"]:
            verdict = "possible"
        elif matches:
            verdict = "new_format"
        else:
            verdict = "new"
        seen.add(sha)

        items.append(
            {
                "path": str(path),
                "name": path.name,
                "ext": ext,
                "size": path.stat().st_size,
                "sha1": sha,
                "title": title,
                "author": author,
                "verdict": verdict,
                "existing": {"path": exact[0], "title": exact[1]} if exact else None,
                "matches": matches,
                "category": suggest_category(lib, cfg, path, ext, author_key(author), matches),
            }
        )
    return {"inbox": str(inbox), "counts": dict(Counter(i["verdict"] for i in items)), "items": items}


class ImportItem(BaseModel):
    path: str
    sha1: str
    category: str = Field(min_length=1)
    title: str = Field(min_length=1)
    author: str | None = None
    attach_to: int | None = None  # id of an existing work this file is another format/edition of


class ImportRequest(BaseModel):
    items: list[ImportItem]


def destination(root: Path, category: str, author: str | None, name: str, sha1: str) -> Path:
    folder = root / category
    if author and category.startswith("Romans"):
        folder /= clean_author(author)
    target = folder / name
    if target.exists():
        target = manual_zip.tagged(target, sha1[:8])
    return target


def processed_dir(inbox: Path, kind: str) -> Path:
    """Where what has been dealt with goes, next to the inbox (never inside it): `<inbox>_traites/<kind>`."""
    return inbox.parent / f"{inbox.name}_traites" / kind


DISCARDED = ("importes", "poubelle", "audio")  # what has been dealt with and is not kept: the trash, not a folder


def mac_trash() -> Path:
    return Path(os.environ.get("BIBLIO_TRASH") or Path.home() / ".Trash")


def to_trash(src: Path) -> Path:
    target = mac_trash() / src.name
    if target.exists():
        target = manual_zip.tagged(target, str(src.stat().st_mtime_ns))
    shutil.move(str(src), str(target))
    return target


def park(inbox: Path, src: Path, kind: str = "importes") -> Path:
    """Take a processed file out of the inbox: to the Mac's trash for what is not kept (imported originals, bin,
    audiobooks), else (or when the trash is out of reach) into `<inbox>_traites/<kind>/` with its sub-path."""
    if kind in DISCARDED:
        try:
            return to_trash(src)
        except OSError:
            pass
    target = processed_dir(inbox, kind) / src.relative_to(inbox)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target = manual_zip.tagged(target, str(src.stat().st_mtime_ns))
    shutil.move(str(src), str(target))
    return target


def prune_empty(inbox: Path) -> int:
    """Remove the sub-folders left empty once their books have gone (a folder holding only .DS_Store counts as empty)."""
    removed = 0
    for folder in sorted((p for p in inbox.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
        try:
            if all(c.name == ".DS_Store" for c in folder.iterdir()):
                (folder / ".DS_Store").unlink(missing_ok=True)
                folder.rmdir()
                removed += 1
        except OSError:
            continue
    return removed


REVIEW_SUFFIX = "_a_verifier"
REASONS = "raisons.json"
KEPT_ORIGINALS = "_originaux"  # the review tools copy a file here before they change it


def review_dir(inbox: Path) -> Path:
    """Where the books to check wait, next to the inbox (never inside it): `<inbox>_a_verifier`."""
    return inbox.parent / f"{inbox.name}{REVIEW_SUFFIX}"


def read_reasons(inbox: Path) -> dict:
    try:
        return json.loads((review_dir(inbox) / REASONS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_reasons(inbox: Path, reasons: dict) -> None:
    folder = review_dir(inbox)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / REASONS).write_text(json.dumps(reasons, ensure_ascii=False, indent=1), encoding="utf-8")


def shelve(inbox: Path, src: Path, reason: str) -> Path:
    """Move a book to check out of the inbox into the review folder (same sub-path), and remember why."""
    target = review_dir(inbox) / src.relative_to(inbox)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target = manual_zip.tagged(target, str(src.stat().st_mtime_ns))
    shutil.move(str(src), str(target))
    reasons = read_reasons(inbox)
    reasons[str(target.relative_to(review_dir(inbox)))] = reason
    write_reasons(inbox, reasons)
    return target


def register(
    lib: sqlite3.Connection, item: ImportItem, category: str, ext: str, size: int, dest: Path, work_id: int | None
) -> int:
    """Attach the file to its work in library.db (creating the work if needed)."""
    if work_id is None:
        row = lib.execute("SELECT id FROM works WHERE key = ?", (work_key(item.author, item.title),)).fetchone()
        work_id = row[0] if row else None
    key = work_key(item.author, item.title)
    if work_id is not None:
        lib.execute("UPDATE search SET filenames = filenames || ' ' || ? WHERE rowid = ?", (dest.name, work_id))
    else:
        work_id = lib.execute(
            "INSERT INTO works(key, title, author, author_key, category) VALUES (?, ?, ?, ?, ?)",
            (key, item.title, item.author, author_key(item.author) or None, category),
        ).lastrowid
        refresh_work_authors(lib, work_id, item.author)  # the author's page lists books from this table
        lib.execute(
            "INSERT INTO search(rowid, title, author, category, filenames) VALUES (?, ?, ?, ?, ?)",
            (work_id, item.title, item.author or "", category, dest.name),
        )
    lib.execute(
        "INSERT INTO files(work_id, sha1, ext, size, path) VALUES (?, ?, ?, ?, ?)",
        (work_id, item.sha1, ext, size, str(dest)),
    )
    lib.execute("INSERT INTO origins(sha1, path) VALUES (?, ?)", (item.sha1, item.path))
    return work_id


@router.post("/commit")
def commit(body: ImportRequest) -> dict:
    inbox, root = inbox_dir(), library_dir()
    if not root.parent.is_dir():
        raise HTTPException(503, f"Disque de la bibliotheque absent : {root.parent}")
    lib = library_rw()
    _, manifest, _ = paths()
    results = []
    for item in body.items:
        src = Path(item.path)
        res = {"path": item.path, "status": "error", "detail": ""}
        results.append(res)
        try:
            if not valid_category(item.category):
                raise ValueError("categorie invalide")
            if not src.is_file() or inbox.resolve() not in src.resolve().parents:
                raise ValueError("fichier hors du dossier Nouveautes ou introuvable")
            ext = manual_zip.ext_of(src)
            if item.attach_to is not None:
                row = lib.execute("SELECT id, category FROM works WHERE id = ?", (item.attach_to,)).fetchone()
                if row is None:
                    raise ValueError("oeuvre a rattacher introuvable")
            else:
                row = lib.execute(
                    "SELECT id, category FROM works WHERE key = ?", (work_key(item.author, item.title),)
                ).fetchone()
            work_id = row[0] if row else None
            category = row[1] if row else item.category  # extra formats sit next to the existing ones

            tmp_dir = root / category
            tmp_dir.mkdir(parents=True, exist_ok=True)
            tmp = tmp_dir / ".partial-import"
            sha, size = copy_one(str(src), tmp_dir, tmp)
            if sha != item.sha1:
                tmp.unlink(missing_ok=True)
                raise ValueError("le fichier a change depuis l'analyse")
            if lib.execute("SELECT 1 FROM files WHERE sha1 = ?", (sha,)).fetchone():
                tmp.unlink(missing_ok=True)
                res.update(status="skipped", detail="deja present (SHA1 identique)")
                continue

            dest = destination(root, category, item.author, src.name, sha)
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp.rename(dest)

            man = sqlite3.connect(manifest, timeout=60)
            try:
                man.execute(
                    """INSERT OR REPLACE INTO files(path, name, ext, size, sha1, dest, status, done_at)
                       VALUES (?, ?, ?, ?, ?, ?, 'copied', datetime('now'))""",
                    (item.path, src.name, ext, size, sha, libpath.relative(dest, root)),
                )
                man.execute(
                    """INSERT OR REPLACE INTO classification(path, category, author, title, source, status)
                       VALUES (?, ?, ?, ?, 'import', 'accepted')""",
                    (item.path, category, item.author, item.title),
                )
                man.commit()
            finally:
                man.close()

            if ext == manual_zip.EXT:
                remember_manual(manifest, sha, dest)
            work_id = register(lib, item, category, ext, size, dest, work_id)
            lib.commit()
            park(inbox, src)
            res.update(status="imported", detail=str(dest), work_id=work_id, category=category)
        except (ValueError, OSError, sqlite3.Error) as exc:
            lib.rollback()
            res["detail"] = str(exc)
    return {"counts": dict(Counter(r["status"] for r in results)), "results": results}
