"""Duplicates: identical files found in several source folders, and probable duplicates of the same book.

Decisions live in manifest.db (hidden_files, distinct_works) so that they survive library.db rebuilds, and are
mirrored into library.db so that the interface reflects them at once. Nothing is ever deleted from disk here.
"""

import hashlib
import html
import json
import re
import sqlite3
import unicodedata
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePath
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from biblio.web.classify_api import library_rw, paths

router = APIRouter(prefix="/api/duplicates")

SCHEMA = """
CREATE TABLE IF NOT EXISTS hidden_files (sha1 TEXT PRIMARY KEY, hidden_at TEXT DEFAULT (datetime('now')));
CREATE TABLE IF NOT EXISTS distinct_works (base_key TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS rework_files (sha1 TEXT PRIMARY KEY, noted_at TEXT DEFAULT (datetime('now')));
CREATE TABLE IF NOT EXISTS content_sigs (  -- what an EPUB holds apart from its metadata files, to spot identical texts
    sha1 TEXT PRIMARY KEY, sig TEXT, opf_size INTEGER, has_cover INTEGER, size INTEGER
);
CREATE TABLE IF NOT EXISTS text_sigs (  -- the words of an EPUB, however it is packaged: a bottom-k sketch of its 5-word shingles
    sha1 TEXT PRIMARY KEY, nchars INTEGER, sketch TEXT
);
"""
PAGE = 25


def manifest() -> sqlite3.Connection:
    _, man, _ = paths()
    db = sqlite3.connect(man, timeout=60)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def base_key(key: str) -> str:
    return key.split("#")[0]


@router.get("/summary")
def summary() -> dict:
    man = manifest()
    n_dup, bytes_dup = man.execute(
        "SELECT count(*), coalesce(sum(size), 0) FROM files WHERE status = 'duplicate'"
    ).fetchone()
    folders: Counter = Counter()
    for (path,) in man.execute("SELECT path FROM files WHERE status = 'duplicate'"):
        folders[str(PurePath(path).parent)] += 1
    return {
        "exact": {
            "files": n_dup,
            "bytes": bytes_dup,
            "unique": man.execute("SELECT count(DISTINCT dup_of) FROM files WHERE status = 'duplicate'").fetchone()[0],
            "folders": [{"folder": f, "files": n} for f, n in folders.most_common(15)],
        },
        "similar": {
            "decided_distinct": man.execute("SELECT count(*) FROM distinct_works").fetchone()[0],
            "hidden": man.execute("SELECT count(*) FROM hidden_files").fetchone()[0],
        },
    }


@router.get("/similar")
def similar(offset: int = 0, limit: int = PAGE, q: str = "") -> dict:
    """Works sharing the same author and title in the same format: more than one file where one would do."""
    lib, man = library_rw(), manifest()
    decided = {r[0] for r in man.execute("SELECT base_key FROM distinct_works")}
    rows = lib.execute(
        """SELECT w.id AS work_id, w.key, w.title, w.author, w.category, w.year, w.isbn,
                  f.id AS file_id, f.ext, f.size, f.path
           FROM works w JOIN files f ON f.work_id = w.id WHERE f.part IS NULL ORDER BY w.key"""
    ).fetchall()
    groups: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        bk = base_key(r["key"])
        if bk in decided:
            continue
        groups.setdefault((bk, r["ext"]), []).append(dict(r))
    needle = q.strip().lower()
    out = []
    for (bk, ext), items in groups.items():
        if len(items) < 2 or (needle and needle not in bk):
            continue
        sizes = [i["size"] for i in items]
        out.append({"base_key": bk, "ext": ext, "spread": 1 - min(sizes) / max(sizes), "items": items})
    out.sort(key=lambda g: (g["spread"], g["base_key"]))  # similar sizes first: the likeliest real duplicates
    return {"total": len(out), "groups": out[offset : offset + max(1, min(limit, 100))]}


class HideBody(BaseModel):
    file_id: int


class DistinctBody(BaseModel):
    base_key: str


class UnhideBody(BaseModel):
    sha1: str


@router.post("/hide")
def hide(body: HideBody) -> dict:
    """Remove this file from the library (the file itself stays on the disk)."""
    lib = library_rw()
    row = lib.execute("SELECT sha1, work_id FROM files WHERE id = ?", (body.file_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Fichier introuvable")
    man = manifest()
    man.execute("INSERT OR IGNORE INTO hidden_files(sha1) VALUES (?)", (row["sha1"],))
    man.commit()
    lib.execute("DELETE FROM files WHERE id = ?", (body.file_id,))
    if not lib.execute("SELECT 1 FROM files WHERE work_id = ?", (row["work_id"],)).fetchone():
        lib.execute("DELETE FROM works WHERE id = ?", (row["work_id"],))
    lib.commit()
    return {"ok": True}


@router.post("/distinct")
def distinct(body: DistinctBody) -> dict:
    man = manifest()
    man.execute("INSERT OR IGNORE INTO distinct_works(base_key) VALUES (?)", (body.base_key,))
    man.commit()
    return {"ok": True}


@router.get("/hidden")
def hidden() -> list[dict]:
    man = manifest()
    return [
        {"sha1": r["sha1"], "hidden_at": r["hidden_at"], "name": r["name"]}
        for r in man.execute(
            """SELECT h.sha1, h.hidden_at, (SELECT name FROM files f WHERE f.sha1 = h.sha1 LIMIT 1) AS name
               FROM hidden_files h ORDER BY h.hidden_at DESC"""
        )
    ]


@router.post("/unhide")
def unhide(body: UnhideBody) -> dict:
    """Allow the file back; it reappears in the library at the next rebuild (build_db)."""
    man = manifest()
    man.execute("DELETE FROM hidden_files WHERE sha1 = ?", (body.sha1,))
    man.commit()
    return {"ok": True, "note": "Le livre reviendra à la prochaine reconstruction de la bibliothèque."}


# ---- automatic resolution: same text, only the metadata differs ----

METADATA_MEMBER = re.compile(
    r"(\.opf|\.ncx|container\.xml|mimetype|metadata\.xml|\.plist|bookmarks\.txt|\.db|thumbs\.db)$|^meta-inf/|(^|/)(nav|toc)\.x?html$",
    re.IGNORECASE,
)
TRAILING_DIGIT = re.compile(r"[^\d\s]\d{1,2}$")  # "Le temps des grandes chasses1": a copy's tell-tale name


def content_signature(path: str) -> tuple[str, int, int] | None:
    """(signature of the text and images, size of the .opf, has a cover) or None when the file is no readable EPUB."""
    try:
        with zipfile.ZipFile(path) as z:
            infos = [i for i in z.infolist() if not i.filename.endswith("/")]
    except (OSError, zipfile.BadZipFile):
        return None
    body = sorted((i.filename, i.CRC) for i in infos if not METADATA_MEMBER.search(i.filename))
    sig = hashlib.sha1(repr(body).encode()).hexdigest()
    opf = sum(i.file_size for i in infos if i.filename.lower().endswith(".opf"))
    cover = int(
        any("cover" in i.filename.lower() and i.filename.lower().endswith((".jpg", ".jpeg", ".png")) for i in infos)
    )
    return sig, opf, cover


def signatures(man: sqlite3.Connection, files: list[sqlite3.Row]) -> dict[str, tuple[str, int, int]]:
    """Signature of every EPUB, from the cache of manifest.db and computed (then cached) when missing."""
    known = {
        r[0]: (r[1], r[2], r[3]) for r in man.execute("SELECT sha1, sig, opf_size, has_cover FROM content_sigs") if r[1]
    }
    fresh = []
    for f in files:
        if f["sha1"] in known or not Path(f["path"]).is_file():
            continue
        got = content_signature(f["path"])
        if got:
            known[f["sha1"]] = got
            fresh.append((f["sha1"], got[0], got[1], got[2], f["size"]))
    if fresh:
        man.executemany(
            "INSERT OR REPLACE INTO content_sigs(sha1, sig, opf_size, has_cover, size) VALUES (?, ?, ?, ?, ?)", fresh
        )
        man.commit()
    return known


def keeper_score(f: sqlite3.Row, sig: tuple) -> tuple:
    """Which of identical texts to keep: has a cover, a name without a stray digit (it becomes the file name), the fuller metadata."""
    stem = PurePath(f["path"]).stem
    return (sig[2], not TRAILING_DIGIT.search(stem), sig[1], f["size"], -f["file_id"])


TEXT_MEMBER = re.compile(r"\.(x?html?|xml)$", re.IGNORECASE)
TAG = re.compile(r"<[^>]+>")
SKETCH = 256
SHINGLE = 5
SAME_TEXT = 0.95  # at or above: the same text (packaging, a stamp page, a few stray characters apart)
CLOSE_TEXT = 0.85  # at or above: very close, to check by hand (typos fixed, a chapter added)
SAME_TEXT_LENGTH = 0.8  # texts of very different length are never the same book


def text_signature(path: str) -> tuple[int, list[int]] | None:
    """(number of letters, bottom-k sketch of the 5-word shingles) of the book's text; None when unreadable.

    Markup, images, file names and metadata do not count: two packagings of one text give the same sketch,
    a text with a stamp page or a few typos gives a very close one.
    """
    try:
        with zipfile.ZipFile(path) as z:
            names = sorted(
                i.filename
                for i in z.infolist()
                if TEXT_MEMBER.search(i.filename) and not METADATA_MEMBER.search(i.filename)
            )
            raw = " ".join(TAG.sub(" ", z.read(n).decode("utf-8", "ignore")) for n in names)
    except (OSError, zipfile.BadZipFile, KeyError, RuntimeError):
        return None
    words = re.sub(r"[^a-z0-9]+", " ", unicodedata.normalize("NFKD", html.unescape(raw)).lower()).split()
    if len(words) < SHINGLE:
        return None
    hashes = {
        int.from_bytes(hashlib.blake2b(" ".join(words[i : i + SHINGLE]).encode(), digest_size=8).digest(), "big")
        for i in range(len(words) - SHINGLE + 1)
    }
    return sum(map(len, words)), sorted(hashes)[:SKETCH]


def similarity(a: list[int], b: list[int]) -> float:
    """Estimated share of shared shingles of two bottom-k sketches."""
    union = sorted(set(a) | set(b))[:SKETCH]
    if not union:
        return 0.0
    sa, sb = set(a), set(b)
    return sum(1 for h in union if h in sa and h in sb) / len(union)


def text_signatures(
    man: sqlite3.Connection, files: list[sqlite3.Row], workers: int = 4
) -> dict[str, tuple[int, list[int]]]:
    known = {r[0]: (r[1], json.loads(r[2])) for r in man.execute("SELECT sha1, nchars, sketch FROM text_sigs") if r[2]}
    todo = [f for f in files if f["sha1"] not in known and Path(f["path"]).is_file()]
    with ThreadPoolExecutor(workers) as pool:
        for f, got in zip(todo, pool.map(lambda f: text_signature(f["path"]), todo), strict=True):
            if got:
                known[f["sha1"]] = got
                man.execute(
                    "INSERT OR REPLACE INTO text_sigs(sha1, nchars, sketch) VALUES (?, ?, ?)",
                    (f["sha1"], got[0], json.dumps(got[1])),
                )
    man.commit()
    return known


def find(parent: dict[int, int], i: int) -> int:
    while parent[i] != i:
        parent[i] = parent[parent[i]]
        i = parent[i]
    return i


def auto_plan(lib: sqlite3.Connection, man: sqlite3.Connection, only: set[str] | None = None) -> list[dict]:
    decided = {r[0] for r in man.execute("SELECT base_key FROM distinct_works")}
    rows = lib.execute(
        """SELECT w.key, w.title, w.author, f.id AS file_id, f.sha1, f.size, f.path
           FROM works w JOIN files f ON f.work_id = w.id
           WHERE f.part IS NULL AND f.ext = '.epub' AND w.key NOT LIKE 'paper|%' ORDER BY w.key"""
    ).fetchall()
    groups: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        bk = base_key(r["key"])
        if bk not in decided and (only is None or bk in only):
            groups.setdefault(bk, []).append(r)
    multi = {k: v for k, v in groups.items() if len(v) > 1}
    files_all = [f for v in multi.values() for f in v]
    sigs = signatures(man, files_all)  # cover and metadata weight, used to pick the file to keep
    texts = text_signatures(man, files_all)
    plan = []
    for bk, files in multi.items():
        files = [f for f in files if f["sha1"] in texts]
        parent = {f["file_id"]: f["file_id"] for f in files}

        sim: dict[tuple[int, int], float] = {}
        for i, f in enumerate(files):
            for g in files[i + 1 :]:
                (na, sa), (nb, sb) = texts[f["sha1"]], texts[g["sha1"]]
                s_ = similarity(sa, sb) if min(na, nb) / max(na, nb) >= SAME_TEXT_LENGTH else 0.0
                sim[(f["file_id"], g["file_id"])] = s_
                if s_ >= CLOSE_TEXT:
                    parent[find(parent, f["file_id"])] = find(parent, g["file_id"])
        clusters: dict[int, list[sqlite3.Row]] = {}
        for f in files:
            clusters.setdefault(find(parent, f["file_id"]), []).append(f)
        for same in clusters.values():
            if len(same) < 2:
                continue
            ids = {f["file_id"] for f in same}
            worst = min(v for (a_, b_), v in sim.items() if a_ in ids and b_ in ids)
            empty = (0, 0, 0)
            ranked = sorted(same, key=lambda f: keeper_score(f, sigs.get(f["sha1"], ("", *empty[1:]))), reverse=True)
            keep, copies = ranked[0], ranked[1:]
            plan.append({
                "base_key": bk, "title": keep["title"], "author": keep["author"],
                "tier": "identical" if worst >= SAME_TEXT else "close", "similarity": round(worst, 3),
                "keep": {"file_id": keep["file_id"], "path": keep["path"], "size": keep["size"]},
                "copies": [{"file_id": c["file_id"], "path": c["path"], "size": c["size"]} for c in copies],
            })  # fmt: skip
    plan.sort(key=lambda g: (g["author"] or "~").lower() + g["title"].lower())
    return plan


@router.get("/auto/preview")
def auto_preview() -> dict:
    """Groups of EPUBs that hold the same text and differ only by their metadata files, with the file proposed to keep."""
    plan = auto_plan(library_rw(), manifest())
    copies = [c for g in plan for c in g["copies"]]
    return {
        "groups": len(plan),
        "identical": sum(g["tier"] == "identical" for g in plan),
        "close": sum(g["tier"] == "close" for g in plan),
        "copies": len(copies),
        "bytes": sum(c["size"] for c in copies),
        "items": plan,
    }


class AutoApply(BaseModel):
    base_keys: list[str]


@router.post("/auto/apply")
def auto_apply(body: AutoApply) -> dict:
    """Put the copies of the chosen groups aside (hidden; they go to Doublons at the final sorting). Nothing is deleted."""
    lib, man = library_rw(), manifest()
    plan = auto_plan(lib, man, set(body.base_keys))  # recomputed here: only what is still true is applied
    done = 0
    for g in plan:
        for c in g["copies"]:
            row = lib.execute("SELECT sha1, work_id FROM files WHERE id = ?", (c["file_id"],)).fetchone()
            if row is None:
                continue
            man.execute("INSERT OR IGNORE INTO hidden_files(sha1) VALUES (?)", (row["sha1"],))
            lib.execute("DELETE FROM files WHERE id = ?", (c["file_id"],))
            if not lib.execute("SELECT 1 FROM files WHERE work_id = ?", (row["work_id"],)).fetchone():
                lib.execute("DELETE FROM works WHERE id = ?", (row["work_id"],))
                lib.execute("DELETE FROM search WHERE rowid = ?", (row["work_id"],))
            done += 1
    man.commit()
    lib.commit()
    return {"groups": len(plan), "set_aside": done}


# ---- graphical review: one candidate group at a time, my proposal first ----

MAX_PANES = 4


class ReviewRequest(BaseModel):
    exclude: list[str] = []  # groups already seen in this session: the list grows with the session, hence a POST


@router.post("/review")
def review_post(body: ReviewRequest) -> dict:
    return review(body.exclude)


@router.get("/review")
def review(exclude: Annotated[list[str] | None, Query()] = None) -> dict:
    """The next group of possible duplicates (up to 4 files, the proposed original first) with their metadata.

    `exclude`: groups skipped in this session ("base_key::ext"). The group is recomputed at every call, so the files
    already set aside never come back and a group that still has two or more files simply reappears.
    """
    lib, man = library_rw(), manifest()
    decided = {r[0] for r in man.execute("SELECT base_key FROM distinct_works")}
    skip = set(exclude or [])
    rows = lib.execute(
        """SELECT w.id AS work_id, w.key, w.title, w.author, w.year, w.publisher, w.language, w.isbn, w.series,
                  w.series_index, w.category, f.id AS file_id, f.ext, f.size, f.path, f.sha1
           FROM works w JOIN files f ON f.work_id = w.id
           WHERE f.part IS NULL AND w.key NOT LIKE 'paper|%' AND w.key NOT LIKE 'manual|%' ORDER BY w.key"""
    ).fetchall()
    groups: dict[tuple[str, str], list[sqlite3.Row]] = {}
    for r in rows:
        bk = base_key(r["key"])
        if bk not in decided and f"{bk}::{r['ext']}" not in skip:
            groups.setdefault((bk, r["ext"]), []).append(r)
    todo = [(k, v) for k, v in groups.items() if len(v) > 1]
    if not todo:
        return {"done": True, "remaining": 0}
    todo.sort(key=lambda kv: (1 - min(f["size"] for f in kv[1]) / max(f["size"] for f in kv[1]), kv[0]))
    (bk, ext), files = todo[0]
    sigs = signatures(man, files) if ext == ".epub" else {}
    texts = text_signatures(man, files) if ext == ".epub" else {}
    files = sorted(
        files,
        key=lambda f: keeper_score(f, sigs.get(f["sha1"], ("", 0, 0))) if sigs else (f["size"], -f["file_id"]),
        reverse=True,
    )
    shown = files[:MAX_PANES]
    flagged = {r[0] for r in man.execute("SELECT sha1 FROM rework_files")}
    first = texts.get(shown[0]["sha1"])
    items = []
    for f in shown:
        t = texts.get(f["sha1"])
        same = None
        if first and t and f is not shown[0] and min(first[0], t[0]) / max(first[0], t[0]) >= SAME_TEXT_LENGTH:
            same = round(similarity(first[1], t[1]), 3)
        fields = {k: f[k] for k in f.keys() if k not in ("key", "sha1")}  # noqa: SIM118 - sqlite3.Row iterates values
        items.append({**fields, "text_similarity": same, "rework": f["sha1"] in flagged})
    return {
        "done": False,
        "remaining": len(todo),
        "base_key": bk,
        "ext": ext,
        "gid": f"{bk}::{ext}",
        "more": len(files) - len(shown),
        "items": items,
    }


class Decision(BaseModel):
    action: str = Field(pattern="^(original|different)$")
    base_key: str
    keep_file_id: int | None = None  # original: the file kept
    file_ids: list[int] = []  # original: every file shown in the group (the others are set aside)


class Decisions(BaseModel):
    decisions: list[Decision]


@router.post("/apply_decisions")
def apply_decisions(body: Decisions) -> dict:
    """Apply the choices made in the review screen all at once, when the person leaves it (nothing is deleted)."""
    lib, man = library_rw(), manifest()
    set_aside = distinct_n = skipped = 0
    for d in body.decisions:
        if d.action == "different":
            man.execute("INSERT OR IGNORE INTO distinct_works(base_key) VALUES (?)", (d.base_key,))
            distinct_n += 1
            continue
        if d.keep_file_id is None or d.keep_file_id not in d.file_ids:
            skipped += 1
            continue
        for fid in d.file_ids:
            if fid == d.keep_file_id:
                continue
            row = lib.execute("SELECT sha1, work_id FROM files WHERE id = ?", (fid,)).fetchone()
            if row is None:  # already gone (set aside earlier, library rebuilt)
                continue
            man.execute("INSERT OR IGNORE INTO hidden_files(sha1) VALUES (?)", (row["sha1"],))
            lib.execute("DELETE FROM files WHERE id = ?", (fid,))
            if not lib.execute("SELECT 1 FROM files WHERE work_id = ?", (row["work_id"],)).fetchone():
                lib.execute("DELETE FROM works WHERE id = ?", (row["work_id"],))
                lib.execute("DELETE FROM search WHERE rowid = ?", (row["work_id"],))
            set_aside += 1
    man.commit()
    lib.commit()
    return {"set_aside": set_aside, "different": distinct_n, "skipped": skipped}
