"""Free the disk: remove the source files whose copy is verified in the library, set the doubtful ones aside.

Dry run by default. `--apply` deletes (rm) a source only when it still has the recorded size, its hash is known to the
library, the library copy exists on the disk with the same size and, for a copied file, passed the copy verification.
Any other source that the manifest knows is not deleted: it is moved to A_verifier_bibliotheque/ in Dropbox next to the library, keeping its path
under the home folder, for a manual check. Every action is journaled in `source_cleanup` (manifest.db); `--undo` puts
back what was set aside or trashed (a deleted file is gone).
"""

import argparse
import os
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HOME = Path.home()
CLOUD_DRIVE = "/Library/CloudStorage/"
ICLOUD = "/Library/Mobile Documents/"
SCOPES = {
    "local": lambda p: p.startswith(str(HOME) + "/") and CLOUD_DRIVE not in p and ICLOUD not in p,
    "icloud": lambda p: ICLOUD in p,
    "gdrive": lambda p: "/Library/CloudStorage/GoogleDrive" in p,
}
TO_CHECK = Path(os.environ.get("BIBLIO_TO_CHECK") or HOME / "Library/CloudStorage/Dropbox/A_verifier_bibliotheque")
WORKERS = 32


def connect_manifest(data: Path) -> sqlite3.Connection:
    db = sqlite3.connect(data / "manifest.db")
    db.execute(
        "CREATE TABLE IF NOT EXISTS source_cleanup (path TEXT PRIMARY KEY, trash_path TEXT NOT NULL,"
        " sha1 TEXT, moved_at TEXT DEFAULT (datetime('now')), undone_at TEXT, action TEXT NOT NULL DEFAULT 'trash')"
    )
    if "action" not in {r[1] for r in db.execute("PRAGMA table_info(source_cleanup)")}:
        db.execute("ALTER TABLE source_cleanup ADD COLUMN action TEXT NOT NULL DEFAULT 'trash'")
    return db


def classify(data: Path, scopes: set[str]) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """(certain, doubtful) lists of (source path, sha1) for the sources still on the disk."""
    man = connect_manifest(data)
    lib = sqlite3.connect(f"file:{data / 'library.db'}?mode=ro", uri=True)
    library = {sha1: (path, size) for sha1, path, size in lib.execute("SELECT sha1, path, size FROM files")}
    verified = {p for (p,) in man.execute("SELECT path FROM verification WHERE ok = 1")}
    done = {p for (p,) in man.execute("SELECT path FROM source_cleanup WHERE undone_at IS NULL")}
    certain, doubtful = [], []
    rows = man.execute("SELECT path, size, sha1, status FROM files WHERE status IN ('copied', 'duplicate')")
    for path, size, sha1, status in rows:
        if path in done or not any(SCOPES[s](path) for s in scopes) or not os.path.isfile(path):
            continue
        copy, copy_size = library.get(sha1, (None, None))
        sure = (
            os.path.getsize(path) == size
            and copy is not None
            and os.path.isfile(copy)
            and os.path.getsize(copy) == size == copy_size
            and (status != "copied" or path in verified)
        )
        (certain if sure else doubtful).append((path, sha1))
    return certain, doubtful


def journal(man: sqlite3.Connection, path: str, where: Path | str, sha1: str, action: str) -> None:
    man.execute(
        "INSERT OR REPLACE INTO source_cleanup (path, trash_path, sha1, action, undone_at) VALUES (?, ?, ?, ?, NULL)",
        (path, str(where), sha1, action),
    )


def _remove(path: str) -> str | None:
    try:
        os.remove(path)
    except OSError as exc:
        return str(exc)
    return None


def _set_aside(path: str, target: Path) -> str | None:
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            raise FileExistsError(target)
        os.rename(path, target)  # same volume: instant
    except OSError as exc:
        return str(exc)
    return None


def apply(data: Path, scopes: set[str], limit: int | None) -> dict[str, int]:
    """iCloud answers each file one at a time, slowly: threads hide that latency (the journal stays in this thread)."""
    man = connect_manifest(data)
    certain, doubtful = classify(data, scopes)
    counts = {"supprimés": 0, "à vérifier": 0, "erreurs": 0}
    jobs = [("deleted", p, h, None) for p, h in certain[:limit]]
    jobs += [("to_check", p, h, TO_CHECK / Path(p).relative_to(HOME)) for p, h in doubtful[:limit]]
    with ThreadPoolExecutor(WORKERS) as pool:
        futures = {
            pool.submit(_remove, p) if action == "deleted" else pool.submit(_set_aside, p, target): (
                action,
                p,
                h,
                target,
            )
            for action, p, h, target in jobs
        }
        for n, future in enumerate(as_completed(futures)):
            action, path, sha1, target = futures[future]
            if (error := future.result()) is not None:
                counts["erreurs"] += 1
                print(f"ERREUR {path}: {error}", file=sys.stderr)
                continue
            journal(man, path, target or "", sha1, action)
            counts["supprimés" if action == "deleted" else "à vérifier"] += 1
            if n % 500 == 499:
                man.commit()
    man.commit()
    return counts


def undo(data: Path) -> tuple[int, int]:
    man = connect_manifest(data)
    back = errors = 0
    pending = man.execute(
        "SELECT path, trash_path FROM source_cleanup WHERE undone_at IS NULL AND action != 'deleted'"
    ).fetchall()
    for path, moved in pending:
        try:
            if os.path.exists(path):
                raise FileExistsError(path)
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            os.rename(moved, path)
        except OSError as exc:
            errors += 1
            print(f"ERREUR {moved}: {exc}", file=sys.stderr)
            continue
        man.execute("UPDATE source_cleanup SET undone_at = datetime('now') WHERE path = ?", (path,))
        back += 1
    man.commit()
    return back, errors


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", nargs="+", choices=sorted(SCOPES), default=["local", "icloud"])
    parser.add_argument("--apply", action="store_true", help="delete the certain ones, set the doubtful ones aside")
    parser.add_argument("--limit", type=int, help="with --apply: only the first N of each kind (trial run)")
    parser.add_argument("--undo", action="store_true", help="put back what was trashed or set aside")
    args = parser.parse_args()
    data = Path(os.environ.get("BIBLIO_DATA", "data"))
    if args.undo:
        back, errors = undo(data)
        print(f"remis en place : {back}, erreurs : {errors}")
    elif args.apply:
        print(apply(data, set(args.scope), args.limit))
    else:
        certain, doubtful = classify(data, set(args.scope))
        size = sum(os.path.getsize(p) for p, _ in certain) / 1e9
        print(f"Simulation : {len(certain)} à supprimer ({size:.1f} Go), {len(doubtful)} à mettre de côté à vérifier.")


if __name__ == "__main__":
    main()
