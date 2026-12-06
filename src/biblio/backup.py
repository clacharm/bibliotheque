"""Backup of manifest.db, the only database that holds the user's work (library.db is rebuilt from it).

Each run takes a consistent snapshot with SQLite's backup API (safe while the server writes), compresses it into
data/backup/auto/, prunes old ones, and sends the snapshots the remote does not have yet. Offline, nothing is lost:
snapshots wait in the folder and the next run with a network sends all of them (rclone copy only sends what is missing).
"""

import argparse
import gzip
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

DEFAULT_REMOTE = "dropbox:Bibliotheque_Cedric_data/manifest"
LOCAL_KEY = "backup_remote"  # data/local.toml: this machine's copy of the snapshots (a Dropbox clone on disk, ...)
PREFIX, SUFFIX = "manifest-", ".db.gz"
HOST = re.sub(r"[^A-Za-z0-9]+", "", socket.gethostname().split(".")[0])[:20] or "machine"
NAME = re.compile(r"^manifest-(\d{8}-\d{6})(?:-(.+))?\.db\.gz$")
STATUS: dict = {"status": "unknown"}  # result of the last check, read by the web page
KEEP_RECENT, KEEP_DAYS = 10, 14  # the latest N snapshots, plus the newest of each of the last K days


def rclone(*args: str, timeout: int = 900) -> subprocess.CompletedProcess:
    return subprocess.run(["rclone", *args], capture_output=True, text=True, timeout=timeout, check=False)


def snapshots(folder: Path) -> list[Path]:
    return sorted(folder.glob(f"{PREFIX}*{SUFFIX}"))


def last_change(db: Path) -> float:
    """Newest modification among the database and its WAL (a write may sit only in the WAL)."""
    return max(p.stat().st_mtime for p in (db, db.with_name(db.name + "-wal")) if p.exists())


def snapshot(data: Path, folder: Path | None = None) -> Path | None:
    """A compressed copy of manifest.db; None when nothing changed since the latest snapshot."""
    db = data / "manifest.db"
    folder = folder or data / "backup" / "auto"
    folder.mkdir(parents=True, exist_ok=True)
    existing = snapshots(folder)
    if existing and existing[-1].stat().st_mtime >= last_change(db):
        return None
    target = folder / f"{PREFIX}{datetime.now():%Y%m%d-%H%M%S}-{HOST}{SUFFIX}"
    tmp = target.with_suffix(".tmp")
    plain = tmp.with_suffix(".db")
    src, dst = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=60), sqlite3.connect(plain)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    with plain.open("rb") as f_in, gzip.open(tmp, "wb", compresslevel=6) as f_out:
        shutil.copyfileobj(f_in, f_out)
    plain.unlink()
    tmp.rename(target)
    return target


def prune(folder: Path) -> list[Path]:
    """Keep the latest KEEP_RECENT snapshots and the newest one of each of the last KEEP_DAYS days."""
    files = snapshots(folder)
    keep = set(files[-KEEP_RECENT:])
    per_day: dict[str, Path] = {}
    for f in files:  # sorted: the last one of a day wins
        per_day[f.name[len(PREFIX) : len(PREFIX) + 8]] = f
    keep |= {per_day[d] for d in sorted(per_day)[-KEEP_DAYS:]}
    gone = [f for f in files if f not in keep]
    for f in gone:
        f.unlink()
    return gone


def is_local(remote: str) -> bool:
    """A folder on this machine (a local clone of Dropbox, a USB disk) instead of an rclone remote."""
    return remote.startswith(("/", "~", ".")) or ":" not in remote


def remote_for(data: Path) -> str:
    """The snapshot location of this machine: BIBLIO_BACKUP_REMOTE, else `backup_remote` of data/local.toml,
    else the Dropbox remote. A local folder is expanded (`~`)."""
    from biblio import libpath  # late: libpath is light but imports nothing of ours

    value = os.environ.get("BIBLIO_BACKUP_REMOTE") or libpath.read_local(data).get(LOCAL_KEY) or DEFAULT_REMOTE
    return str(Path(value).expanduser()) if is_local(value) else value


def online(remote: str) -> bool:
    """True when the remote answers within a few seconds (no network or no rclone: False); a local folder: exists."""
    if is_local(remote):
        return Path(remote).expanduser().is_dir()
    try:
        return rclone("lsd", remote.split(":")[0] + ":", "--max-depth", "0", "--timeout", "8s", "--contimeout", "4s", "--retries", "1",
                      timeout=12).returncode == 0  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return False


def push(folder: Path, remote: str) -> bool:
    try:
        return rclone("copy", str(folder), remote, "--include", f"{PREFIX}*{SUFFIX}").returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def restore(data: Path, remote: str = DEFAULT_REMOTE, force: bool = False) -> Path:
    """Download the newest snapshot of the remote as data/manifest.db; the current one is set aside, never lost."""
    listing = rclone("lsf", remote, "--include", f"{PREFIX}*{SUFFIX}")
    names = sorted(listing.stdout.split())
    if listing.returncode or not names:
        raise SystemExit("Aucun instantané sur le distant (réseau ou rclone ?)")
    target = data / "manifest.db"
    if target.exists() and not force:
        raise SystemExit(f"{target} existe déjà : relancer avec --force (l'ancien est mis de côté)")
    folder = data / "backup" / "restore"
    folder.mkdir(parents=True, exist_ok=True)
    if rclone("copyto", f"{remote}/{names[-1]}", str(folder / names[-1])).returncode:
        raise SystemExit("Téléchargement impossible")
    fresh = data / "manifest.db.restoring"
    with gzip.open(folder / names[-1], "rb") as f_in, fresh.open("wb") as f_out:  # unpacked apart, then swapped in
        shutil.copyfileobj(f_in, f_out)
    if target.exists():
        shutil.copy2(target, data / "backup" / f"manifest-before-restore-{datetime.now():%Y%m%d-%H%M%S}.db")
        for extra in ("-wal", "-shm"):
            Path(str(target) + extra).unlink(missing_ok=True)
    fresh.replace(target)
    return target


def read_state(data: Path) -> dict:
    try:
        return json.loads((data / "backup" / "sync-state.json").read_text())
    except (OSError, ValueError):
        return {}


def write_state(data: Path, synced: str, db_changed_at: float) -> None:
    """Remember the newest snapshot this machine has in common with the remote, and the state of its own file then."""
    path = data / "backup" / "sync-state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"synced": synced, "synced_at": db_changed_at}))


def remote_names(remote: str) -> list[str] | None:
    """Snapshot names on the remote, oldest first; None when it cannot be reached."""
    if not online(remote):
        return None
    try:
        listing = rclone("lsf", remote, "--include", f"{PREFIX}*{SUFFIX}")
    except (OSError, subprocess.TimeoutExpired):
        return None
    return sorted(n for n in listing.stdout.split() if NAME.match(n)) if listing.returncode == 0 else None


def check(data: Path, remote: str) -> dict:
    """How this machine's manifest.db stands against the remote.

    current: nothing newer from another machine · newer: another machine saved a newer one and this one has not changed
    since the last sync (safe to take it) · conflict: both changed (nothing is overwritten) · offline · none
    """
    names = remote_names(remote)
    if names is None:
        return {"status": "offline"}
    if not names:
        return {"status": "none"}
    latest, state = names[-1], read_state(data)
    stamp, host = NAME.match(latest).groups()
    synced = NAME.match(state.get("synced", ""))
    if host in (None, HOST) or (synced and stamp <= synced.group(1)):
        return {"status": "current", "remote": latest}
    edited = (data / "manifest.db").exists() and last_change(data / "manifest.db") > state.get("synced_at", 0) + 1
    return {"status": "conflict" if edited or not state else "newer", "remote": latest, "host": host}


def sync_from_remote(data: Path, remote: str, rebuild) -> dict:
    """Take a newer snapshot of another machine when this one has no unsynced work of its own.

    Meant for a background thread: the server is already serving from its own base, so the files are replaced in one
    step (restore, build_db) and the page offers a reload when it is done."""
    result = STATUS.update(check(data, remote)) or dict(STATUS)
    if result["status"] == "newer":
        restore(data, remote, force=True)
        write_state(data, result["remote"], last_change(data / "manifest.db"))
        rebuild(data)
        STATUS["status"] = "restored"
    return dict(STATUS)


def run(data: Path, remote: str | None = DEFAULT_REMOTE) -> dict:
    folder = data / "backup" / "auto"
    made = snapshot(data, folder)
    pruned = prune(folder)
    if remote and STATUS.get("status") == "conflict":  # sending ours as "newest" would bury the other machine's work
        return {"snapshot": made.name if made else None, "pruned": len(pruned), "sent": False, "waiting": True}
    sent = bool(remote) and online(remote) and push(folder, remote)
    if sent and snapshots(folder):
        write_state(data, snapshots(folder)[-1].name, last_change(data / "manifest.db"))
    return {"snapshot": made.name if made else None, "pruned": len(pruned), "sent": sent, "waiting": not sent}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--remote", default=None, help="rclone remote or local folder (default: this machine's setting)")
    parser.add_argument("--local-only", action="store_true")
    parser.add_argument("--restore", action="store_true", help="download the newest snapshot as manifest.db")
    parser.add_argument("--force", action="store_true", help="with --restore: replace the existing manifest.db")
    args = parser.parse_args()
    args.remote = args.remote or remote_for(args.data)
    if args.restore:
        print("Restauré :", restore(args.data, args.remote, args.force), "- lancer ensuite : python -m biblio.build_db")
        return 0
    print(run(args.data, None if args.local_only else args.remote))
    return 0


if __name__ == "__main__":
    sys.exit(main())
