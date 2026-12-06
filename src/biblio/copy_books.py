"""Step 3 - stream-copy the filtered inventory to the external drive.

Each file is read once (which downloads cloud-only files on demand), written to
the destination while its SHA1 is computed. Duplicates (same SHA1) are not
copied again; they are recorded in the manifest. The run is resumable: state
lives in data/manifest.db. Sources are NEVER modified or deleted.
"""

import argparse
import csv
import hashlib
import os
import sqlite3
import subprocess
import sys
import time
import zlib
from pathlib import Path

from biblio.manual_zip import tagged

CHUNK = 4 * 1024 * 1024
DEFAULT_DEST = Path("/Volumes/Extreme SSD/Livres_la_totales")

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    ext TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha1 TEXT,
    dest TEXT,
    status TEXT NOT NULL DEFAULT 'pending',  -- pending | copied | duplicate | error
    dup_of TEXT,
    error TEXT,
    done_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_files_sha1 ON files(sha1);
"""


def load_pending(db: sqlite3.Connection, inventory: Path) -> None:
    with inventory.open(newline="", encoding="utf-8") as fh:
        rows = [(r["path"], r["name"], r["ext"], int(r["size"])) for r in csv.DictReader(fh)]
    db.executemany("INSERT OR IGNORE INTO files(path, name, ext, size) VALUES (?, ?, ?, ?)", rows)
    # A path that left the inventory (the filter was tightened) must not be copied any more.
    keep = {r[0] for r in rows}
    stale = [(p,) for (p,) in db.execute("SELECT path FROM files WHERE status = 'pending'") if p not in keep]
    db.executemany("DELETE FROM files WHERE path = ?", stale)
    db.commit()


def unique_dest(dest_dir: Path, name: str, sha1: str) -> Path:
    target = dest_dir / name
    if target.exists():
        target = tagged(target, sha1[:8])
    return target


def copy_one(src: str, dest_dir: Path, tmp: Path) -> tuple[str, int]:
    digest = hashlib.sha1()  # noqa: S324 - content fingerprint, not security
    total = 0
    with open(src, "rb") as fin, tmp.open("wb") as fout:
        while chunk := fin.read(CHUNK):
            digest.update(chunk)
            fout.write(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def provider(path: str) -> str:
    if "/GoogleDrive-" in path:
        return "gdrive"
    if "/Mobile Documents/" in path:
        return "icloud"
    return "local"


def evict_icloud(path: str) -> None:
    """Free local space for iCloud files once copied (no-op for other providers)."""
    if "/Mobile Documents/" in path or "/com~apple~CloudDocs/" in path:
        subprocess.run(["brctl", "evict", path], capture_output=True, check=False, timeout=60)


def process(db: sqlite3.Connection, row: tuple, dest_dir: Path) -> str:
    path, name, size = row
    tmp = dest_dir / f".partial-{os.getpid()}"
    try:
        sha1, total = copy_one(path, dest_dir, tmp)
        if total != size:
            # File changed or inventory is stale: trust what was actually read.
            size = total
        # Lock so two parallel streams cannot both claim the same SHA1 as new.
        db.execute("BEGIN IMMEDIATE")
        known = db.execute(
            "SELECT path FROM files WHERE sha1 = ? AND status = 'copied' AND path != ?", (sha1, path)
        ).fetchone()  # never the row itself: two streams on one file must not mark it a duplicate of itself
        if known:
            tmp.unlink()
            db.execute(
                "UPDATE files SET sha1=?, size=?, status='duplicate', dup_of=?, done_at=datetime('now') WHERE path=?",
                (sha1, size, known[0], path),
            )
            status = "duplicate"
        else:
            target = unique_dest(dest_dir, name, sha1)
            tmp.rename(target)
            db.execute(
                "UPDATE files SET sha1=?, size=?, dest=?, status='copied', done_at=datetime('now') WHERE path=?",
                (sha1, size, str(target), path),
            )
            status = "copied"
        evict_icloud(path)
    except Exception as exc:  # noqa: BLE001 - one bad file must not stop the run
        tmp.unlink(missing_ok=True)
        if db.in_transaction:
            db.rollback()
        db.execute("UPDATE files SET status='error', error=? WHERE path=?", (str(exc)[:300], path))
        status = "error"
    db.commit()
    return status


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=Path, default=DEFAULT_DEST)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--limit", type=int, help="trial run: process N files spread across the inventory")
    parser.add_argument("--provider", choices=["gdrive", "icloud", "local", "all"], default="all")
    parser.add_argument("--shard", default="0/1", help="i/n: stable hash partition of paths, for parallel streams")
    parser.add_argument("--ext", help="only these extensions, e.g. .cbz,.cbr (leaves other streams' files alone)")
    parser.add_argument("--retry-errors", action="store_true")
    args = parser.parse_args()

    if not args.dest.parent.is_dir():
        print(f"Destination drive not mounted: {args.dest.parent}", file=sys.stderr)
        return 1
    args.dest.mkdir(exist_ok=True)

    db = sqlite3.connect(args.data / "manifest.db", timeout=120)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    load_pending(db, args.data / "inventory_filtered.csv")
    if args.retry_errors:
        db.execute("UPDATE files SET status='pending', error=NULL WHERE status='error'")
        db.commit()

    todo = db.execute("SELECT path, name, size FROM files WHERE status='pending' ORDER BY path").fetchall()
    if args.provider != "all":
        todo = [r for r in todo if provider(r[0]) == args.provider]
    if args.ext:
        wanted = tuple(e.strip().lower() for e in args.ext.split(","))
        todo = [r for r in todo if r[0].lower().endswith(wanted)]
    idx, total_shards = (int(x) for x in args.shard.split("/"))
    todo = [r for r in todo if zlib.crc32(r[0].encode()) % total_shards == idx]  # stable partition
    if args.limit and len(todo) > args.limit:
        todo = todo[:: len(todo) // args.limit][: args.limit]

    counts = {"copied": 0, "duplicate": 0, "error": 0}
    start = time.monotonic()
    for i, row in enumerate(todo, 1):
        counts[process(db, row, args.dest)] += 1
        if i % 25 == 0 or i == len(todo):
            elapsed = time.monotonic() - start
            print(f"[{i}/{len(todo)}] {counts} {elapsed / i:.1f}s/file", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
