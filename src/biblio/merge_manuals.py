"""Merge manuals scanned chapter by chapter into one PDF each ("Alfa Romeo-159 (05-).pdf").

Only complete manuals are merged (every chapter copied). The chapters stay where they are; the
merged PDF is written into the library with one bookmark per chapter and recorded in the
`merged` table of manifest.db, after which library.db shows the manual as a single book.
"""

import argparse
import hashlib
import re
import sqlite3
import sys
import tomllib
from pathlib import Path

from biblio import libpath, manual_zip, multipart
from biblio.build_db import chapter_groups, section_group_keys

SCHEMA = """
CREATE TABLE IF NOT EXISTS merged (
    rel_dir TEXT PRIMARY KEY, title TEXT NOT NULL, category TEXT NOT NULL, dest TEXT NOT NULL,
    sha1 TEXT NOT NULL, size INTEGER NOT NULL, parts INTEGER NOT NULL, created_at TEXT
);
"""


def safe_name(title: str) -> str:
    return re.sub(r"[\\/:*?\"<>|]", "-", title).strip(" .") + ".pdf"


def sha1_of(path: Path) -> str:
    digest = hashlib.sha1()  # noqa: S324 - content fingerprint, not security
    with path.open("rb") as fh:
        while chunk := fh.read(4 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def merge_parts(parts: list[multipart.Part], target: Path) -> None:
    """Concatenate the chapters in reading order, one bookmark each; writes atomically."""
    manual_zip.write_pdf(((str(p.dest), p.label) for p in parts), target)


def run(data: Path, library: Path, structure: Path, limit: int | None = None, dry_run: bool = False) -> dict:
    man = sqlite3.connect(data / "manifest.db", timeout=60)
    man.executescript(SCHEMA)
    done = {r[0]: (r[1], r[2]) for r in man.execute("SELECT rel_dir, parts, dest FROM merged")}
    bundled = (
        {r[0] for r in man.execute("SELECT rel_dir FROM bundles")} if manual_zip.has_table(man, "bundles") else set()
    )
    stats = {"merged": 0, "incomplete": 0, "already": 0, "failed": 0}
    messages: list[str] = []
    section_coded = section_group_keys(man, structure)  # kept as an ordered folder: the merged PDF would be huge
    groups = chapter_groups(man, structure, libpath.resolver_for(library))
    twins = multipart.duplicate_groups(groups)
    for rel_dir, parts in sorted(groups.items()):
        if rel_dir in twins:
            stats["duplicate_of_another"] = stats.get("duplicate_of_another", 0) + 1
            continue
        if rel_dir in bundled:  # kept as one .manuel.zip: a merged PDF is made on the fly when a device needs one
            stats["bundled"] = stats.get("bundled", 0) + 1
            continue
        if rel_dir in section_coded:
            stats["kept_as_folder"] = stats.get("kept_as_folder", 0) + 1
            continue
        if rel_dir in done and done[rel_dir][0] == len(parts):
            stats["already"] += 1
            continue
        redo = rel_dir in done  # the group gained chapters since the merge (better detection): merge it again
        missing = [p.name for p in parts if not (p.dest and Path(p.dest).is_file())]
        if missing:
            stats["incomplete"] += 1
            continue
        category = multipart.group_category(man, parts)
        target = library / category / safe_name(multipart.title_of(rel_dir))
        if dry_run:
            messages.append(f"{rel_dir}: {len(parts)} chapitres -> {target}{' (refait)' if redo else ''}")
            stats["merged"] += 1
        else:
            try:
                merge_parts(parts, target)
            except Exception as exc:  # noqa: BLE001 - one damaged scan must not stop the others
                stats["failed"] += 1
                messages.append(f"{rel_dir}: {exc}")
                continue
            man.execute(
                "INSERT OR REPLACE INTO merged VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))",
                (
                    rel_dir,
                    multipart.title_of(rel_dir),
                    category,
                    libpath.relative(target, library),
                    sha1_of(target),
                    target.stat().st_size,
                    len(parts),
                ),
            )
            man.commit()
            old = Path(libpath.resolve(done[rel_dir][1], library)) if redo else None
            if old and old != target and old.is_file():
                old.unlink()  # the previous merged PDF is our own output, rebuilt from the chapters that stay in place
            stats["merged"] += 1
        if limit and stats["merged"] >= limit:
            break
    return {**stats, "messages": messages}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--structure", type=Path, default=Path("structure.toml"))
    parser.add_argument("--limit", type=int, help="merge at most N manuals (trial run)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    library = Path(tomllib.loads(args.structure.read_text(encoding="utf-8"))["library_root"])
    result = run(args.data, library, args.structure, args.limit, args.dry_run)
    for line in result.pop("messages")[:40]:
        print(line)
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
