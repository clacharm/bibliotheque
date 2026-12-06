"""Caving expedition reports named "1977-10-Crete": give them a readable title and a year.

The number in the middle is the report's number within its year (1977-10, 1977-17), not a month. Titles that carry a
full date ("1963-06-20 Midi Libre", press cuttings) are left alone.
"""

import argparse
import re
import sqlite3
import sys
from pathlib import Path

REPORT = re.compile(r"^(?P<year>\d{4})-(?P<number>\d{2})-(?P<rest>\D.*)$")


def parse(title: str) -> dict | None:
    """{'title', 'year'} for 'YYYY-NN-Place', None when the name does not look like an expedition report."""
    m = REPORT.match(title.strip())
    if not m:
        return None
    words = [w for w in re.split(r"[-_\s]+", re.sub(r"\.ocr$", "", m["rest"], flags=re.IGNORECASE)) if w and w.lower() != "ocr"]
    bis = any(w.lower() == "bis" for w in words)
    place = " ".join(w for w in words if w.lower() != "bis")
    if not place:
        return None
    number = f"{int(m['number'])}{' bis' if bis else ''}"
    return {"title": f"Expédition {place} {m['year']} (n° {number})", "year": int(m["year"])}


def apply(data: Path, dry_run: bool = True) -> list[tuple[str, str]]:
    """Rewrite the titles and set the year; the manifest keeps them across library.db rebuilds."""
    man = sqlite3.connect(data / "manifest.db", timeout=60)
    man.row_factory = sqlite3.Row
    man.execute("ATTACH ? AS lib", (str(data / "library.db"),))
    changes = []
    rows = man.execute(
        """SELECT w.id, w.title, f.sha1 FROM lib.works w JOIN lib.files f ON f.work_id = w.id
           WHERE w.title GLOB '[12][0-9][0-9][0-9]-[0-9][0-9]-*'"""
    ).fetchall()
    for r in rows:
        new = parse(r["title"])
        if not new:
            continue
        changes.append((r["title"], new["title"]))
        if dry_run:
            continue
        man.execute(
            "UPDATE classification SET title = ? WHERE path IN (SELECT path FROM files WHERE sha1 = ? AND status = 'copied')",
            (new["title"], r["sha1"]),
        )
        old = man.execute("SELECT 1 FROM enrichment WHERE sha1 = ?", (r["sha1"],)).fetchone()
        if old:
            man.execute(
                "UPDATE enrichment SET title = ?, year = ?, status = 'accepted', source = 'manual', confidence = 1.0 "
                "WHERE sha1 = ?",
                (new["title"], new["year"], r["sha1"]),
            )
        else:
            man.execute(
                "INSERT INTO enrichment(sha1, status, source, confidence, title, year, fetched_at) "
                "VALUES (?, 'accepted', 'manual', 1.0, ?, ?, datetime('now'))",
                (r["sha1"], new["title"], new["year"]),
            )
        man.execute("UPDATE lib.works SET title = ?, year = ? WHERE id = ?", (new["title"], new["year"], r["id"]))
        man.execute("UPDATE lib.search SET title = ? WHERE rowid = ?", (new["title"], r["id"]))
    man.commit()
    return changes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--apply", action="store_true", help="write the changes (default: only list them)")
    args = parser.parse_args()
    changes = apply(args.data, dry_run=not args.apply)
    for before, after in changes[:15]:
        print(f"{before}  ->  {after}")
    print(f"{len(changes)} title(s) {'rewritten' if args.apply else 'would be rewritten'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
