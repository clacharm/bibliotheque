"""Verify the copy: every file the manifest says was copied exists at its destination with the recorded SHA1.

Read-only. Results go to the `verification` table of manifest.db (resumable: files already verified with the same size
are skipped) and a summary is printed. Also checks that every file recorded as a duplicate has its twin in the
library, so that deleting a duplicate's source loses nothing.
"""

import argparse
import hashlib
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from biblio import libpath

SCHEMA = """
CREATE TABLE IF NOT EXISTS verification (
    path TEXT PRIMARY KEY,         -- original path (key of files)
    ok INTEGER NOT NULL, detail TEXT, size INTEGER, checked_at TEXT DEFAULT (datetime('now'))
);
"""
CHUNK = 4 * 1024 * 1024


def check(dest: str, size: int, sha1: str) -> tuple[bool, str]:
    p = Path(dest)
    if not p.is_file():
        return False, "absent"
    actual = p.stat().st_size
    if actual != size:
        return False, f"taille {actual} au lieu de {size}"
    digest = hashlib.sha1()  # noqa: S324 - content fingerprint, not security
    with p.open("rb") as fh:
        while chunk := fh.read(CHUNK):
            digest.update(chunk)
    return (digest.hexdigest() == sha1), ("" if digest.hexdigest() == sha1 else "empreinte différente")


def run(data: Path, workers: int = 3, limit: int | None = None) -> dict:
    db = sqlite3.connect(data / "manifest.db", timeout=120)
    db.executescript(SCHEMA)
    res = libpath.resolver(data)
    rows = db.execute(
        """SELECT f.path, f.dest, f.size, f.sha1 FROM files f
           LEFT JOIN verification v ON v.path = f.path AND v.ok = 1 AND v.size = f.size
           WHERE f.status = 'copied' AND f.sha1 IS NOT NULL AND v.path IS NULL ORDER BY f.path"""
    ).fetchall()
    if limit:
        rows = rows[:limit]
    start, done, bad = time.monotonic(), 0, 0
    with ThreadPoolExecutor(workers) as pool:
        for (path, _, size, _), (ok, detail) in zip(
            rows, pool.map(lambda r: check(res(r[1]), r[2], r[3]), rows), strict=True
        ):
            db.execute(
                "INSERT OR REPLACE INTO verification(path, ok, detail, size) VALUES (?, ?, ?, ?)",
                (path, int(ok), detail, size),
            )
            done, bad = done + 1, bad + (not ok)
            if done % 200 == 0:
                db.commit()
                print(
                    f"[{done}/{len(rows)}] {bad} problème(s) {(time.monotonic() - start) / done:.2f}s/fichier",
                    flush=True,
                )
    db.commit()
    return summary(db)


def summary(db: sqlite3.Connection) -> dict:
    copied = db.execute("SELECT count(*) FROM files WHERE status = 'copied'").fetchone()[0]
    ok = db.execute(
        "SELECT count(*) FROM verification v JOIN files f ON f.path = v.path WHERE v.ok = 1 AND f.status = 'copied'"
    ).fetchone()[0]
    bad = [
        tuple(r)
        for r in db.execute(
            "SELECT v.path, v.detail FROM verification v JOIN files f ON f.path = v.path WHERE v.ok = 0 AND f.status = 'copied' LIMIT 20"
        )
    ]
    orphans = db.execute(
        """SELECT count(*) FROM files d WHERE d.status = 'duplicate'
           AND NOT EXISTS (SELECT 1 FROM files c WHERE c.sha1 = d.sha1 AND c.status = 'copied')"""
    ).fetchone()[0]
    return {
        "copied": copied,
        "verified_ok": ok,
        "problems": copied - ok,
        "examples": bad,
        "duplicates_without_twin": orphans,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    result = run(args.data, args.workers, args.limit)
    print(result)
    return 0 if not result["problems"] and not result["duplicates_without_twin"] else 1


if __name__ == "__main__":
    sys.exit(main())
