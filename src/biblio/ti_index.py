"""Techniques de l'ingénieur: real titles for the 'f3230.pdf' files, from the collection's own index pages.

The 5-CD set ships "Index des 5 CD/<treatise>/<volume>/<volume>.htm": for every article its code, its title and its
date. Only the PDFs were copied into the library, so without this index a file is just a code.
"""

import argparse
import html
import re
import sqlite3
import sys
from pathlib import Path

ENTRY = re.compile(r"¨\s*([A-Za-z]{1,3}\d{2,5})\s*\n\s*(.+?)\s*\n\s*(\d{2}-\d{4})?", re.MULTILINE)
CODE = re.compile(r"^([a-z]{1,3}\d{2,5})(.*)$", re.IGNORECASE)
SUFFIXES = {"doc": "documentation", "felec": "figures", "fel": "figures", "for": "formulaire", "tec": "technique"}


def text_of(page: Path) -> str:
    raw = page.read_bytes().decode("latin-1")
    return html.unescape(re.sub(r"<[^>]+>", "\n", raw))


def read_index(root: Path) -> dict[str, dict]:
    """{'a100': {'title', 'year', 'treatise', 'volume'}} from <root>/<treatise>/<volume>/<volume>.htm."""
    out = {}
    for treatise in sorted(p for p in root.iterdir() if p.is_dir()):
        head = text_of(treatise / f"{treatise.name}.htm") if (treatise / f"{treatise.name}.htm").is_file() else ""
        m = re.search(r"Techniques de l'Ing.nieur - \S+ - (.+)", head)
        name = m[1].strip().capitalize() if m else ""
        for volume in sorted(p for p in treatise.iterdir() if p.is_dir()):
            page = volume / f"{volume.name}.htm"
            if not page.is_file():
                continue
            body = text_of(page)
            label = re.search(r"Volume\s+(\S+\s*\d+)\s*-\s*(.+)", body)
            for code, title, date in ENTRY.findall(re.sub(r"[ \t]+", " ", body)):
                out[code.lower()] = {
                    "title": re.sub(r"\s+", " ", title).strip(),
                    "year": int(date[-4:]) if date else None,
                    "treatise": f"{treatise.name.upper()} - {name}" if name else treatise.name.upper(),
                    "volume": f"{label[1].strip()} {label[2].strip()}" if label else volume.name.upper(),
                }
    return out


def describe(stem: str, index: dict[str, dict]) -> dict | None:
    """Title, year and shelf of a file named like an article code ('f3260doc', 'r2512felec'), None if unknown."""
    m = CODE.match(stem.strip())
    if not m or m[1].lower() not in index:
        return None
    entry = index[m[1].lower()]
    extra = SUFFIXES.get(m[2].lower().strip(" _-"), m[2].strip(" _-"))
    title = f"{entry['title']} ({m[1].upper()}{', ' + extra if extra else ''})"
    parts = ["Documentation", "Techniques-ingenieur", entry["treatise"], entry["volume"]]
    shelf = "/".join(re.sub(r"\s+", " ", re.sub(r'[\\/:*?"<>|]+', "-", p)).strip(" .") for p in parts)
    return {"title": title, "year": entry["year"], "category": shelf}


def apply(data: Path, root: Path, dry_run: bool = True) -> list[tuple[str, str]]:
    index = read_index(root)
    man = sqlite3.connect(data / "manifest.db", timeout=60)
    man.execute("ATTACH ? AS lib", (str(data / "library.db"),))
    done = []
    rows = man.execute(
        """SELECT DISTINCT w.id, lf.path, lf.sha1 FROM lib.works w JOIN lib.files lf ON lf.work_id = w.id
           WHERE w.category LIKE 'Documentation%Techniques-ingenieur%'"""
    ).fetchall()
    for _, path, sha in rows:
        title = Path(path).stem  # the file name carries the code, the work title may already be the real one
        found = describe(title, index)
        if not found:
            continue
        done.append((title, found["title"]))
        if dry_run:
            continue
        man.execute(
            "INSERT OR IGNORE INTO classification(path, category, source, status) "
            "SELECT path, '_A-classer', 'manual', 'proposed' FROM files WHERE sha1 = ? AND status = 'copied'",
            (sha,),
        )
        man.execute(
            "UPDATE classification SET category = ?, title = ?, status = 'accepted' "
            "WHERE path IN (SELECT path FROM files WHERE sha1 = ? AND status = 'copied')",
            (found["category"], found["title"], sha),
        )
        if man.execute("SELECT 1 FROM enrichment WHERE sha1 = ?", (sha,)).fetchone():
            man.execute(
                "UPDATE enrichment SET title = ?, year = ?, status = 'accepted', source = 'manual', confidence = 1.0 "
                "WHERE sha1 = ?",
                (found["title"], found["year"], sha),
            )
        else:
            man.execute(
                "INSERT INTO enrichment(sha1, status, source, confidence, title, year, fetched_at) "
                "VALUES (?, 'accepted', 'manual', 1.0, ?, ?, datetime('now'))",
                (sha, found["title"], found["year"]),
            )
    man.commit()
    return done


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("index", type=Path, help='the "Index des 5 CD" folder')
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    index = read_index(args.index)
    print(f"{len(index)} articles in the index")
    done = apply(args.data, args.index, dry_run=not args.apply)
    for before, after in done[:12]:
        print(f"{before}  ->  {after}")
    print(f"{len(done)} title(s) {'updated' if args.apply else 'would be updated'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
