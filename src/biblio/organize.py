"""Physical organisation: move books from the bulk-copy folder into the library tree.

For every file of library.db the destination is
  <library_root>/<category>[/<author> for Romans]/<file name>
and manuals split by section code (Nissan) go to <category>/<manual title>/<NN section>.pdf in the order of
their table of contents. Moves are renames on one volume (nothing is copied or deleted), recorded in a journal
(table `moves` of manifest.db) so that `--undo` can put everything back. Running it again after a
reclassification moves only the books whose destination changed. Chapters of manuals that were merged into one
PDF, and manuals not yet complete, are left where they are.
"""

import argparse
import os
import re
import sqlite3
import sys
import tomllib
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from biblio import libpath, people
from biblio.build_db import section_group_keys
from biblio.manual_zip import EXT as MANUAL_ZIP
from biblio.manual_zip import split_name, tagged
from biblio.series import volume_prefix

JOURNAL = """
CREATE TABLE IF NOT EXISTS moves (
    id INTEGER PRIMARY KEY, sha1 TEXT, src TEXT NOT NULL, dst TEXT NOT NULL, moved_at TEXT, undone_at TEXT
);
"""
UNKNOWN_AUTHOR = "_Auteur-inconnu"
DUPLICATES_DIR = "Doublons"  # files hidden as duplicates wait here, for the user to empty by hand
BATCH = 200


@dataclass
class Move:
    sha1: str
    src: Path
    dst: Path


SPECIAL_LETTERS = str.maketrans(
    {
        "œ": "oe",
        "Œ": "OE",
        "æ": "ae",
        "Æ": "AE",
        "ß": "ss",
        "ø": "o",
        "Ø": "O",
        "ł": "l",
        "Ł": "L",
        "đ": "d",
        "Đ": "D",
        "þ": "th",
    }
)
SITE_JUNK = re.compile(
    r"^Livre Roman bouquin francais(?:\s+(?:epub|pdf|ebook|elivre|ibooks|iphone|ipad))*\s*-\s*", re.IGNORECASE
)
MAX_FOLDER, MAX_STEM = 60, 100  # cloud drives and old tools dislike very long paths


def ascii_name(text: str, limit: int) -> str:
    """Letters, digits, '_' and '-' only: accents dropped, every other run of characters becomes one '_'."""
    text = unicodedata.normalize("NFKD", text.translate(SPECIAL_LETTERS))
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"\s+[-–—]\s+", "-", text)  # "Title - Author" -> "Title-Author"
    text = re.sub(r"[^A-Za-z0-9-]+", "_", text)  # non-Latin letters vanish too
    text = re.sub(r"_*-+_*", "-", text).strip("_-")
    if len(text) > limit:  # cut at a word boundary when one is near
        cut = text[:limit]
        text = (
            cut[: max(cut.rfind("_"), cut.rfind("-"))] if max(cut.rfind("_"), cut.rfind("-")) > limit // 2 else cut
        ).strip("_-")
    return text or "_"


def clean_segment(text: str) -> str:
    name = ascii_name(text, MAX_FOLDER)
    return "_" + name if text.startswith("_") and name != "_" else name  # "_A-classer" keeps sorting first


def clean_file_name(name: str) -> str:
    """A file name that survives any cloud drive: ASCII, no spaces, a short stem and a lower-case extension."""
    stem, suffix = split_name(name)
    ext = re.sub(r"[^a-z0-9.]", "", suffix.lower()).strip(".")  # ".manuel.zip" stays whole
    return ascii_name(SITE_JUNK.sub("", stem), MAX_STEM) + (f".{ext}" if ext else "")


def target_dir(root: Path, category: str, author: str | None) -> Path:
    folder = root.joinpath(*(clean_segment(p) for p in category.split("/") if p))
    if category.split("/")[0] == "Romans":
        folder /= clean_segment(author) if author else UNKNOWN_AUTHOR
    return folder


def with_suffix(path: Path, sha1: str) -> Path:
    return tagged(path, sha1[:8])


def plan(data: Path, root: Path, collection: Path, structure: Path) -> tuple[list[Move], Counter]:
    lib = sqlite3.connect(f"file:{data / 'library.db'}?mode=ro", uri=True)
    lib.row_factory = sqlite3.Row
    man = sqlite3.connect(f"file:{data / 'manifest.db'}?mode=ro", uri=True, timeout=60)
    section_keys = {f"manual|{k}" for k in section_group_keys(man, structure)}
    rows = lib.execute(
        """SELECT f.sha1, f.path, f.ext, f.part, f.part_order, w.key, w.title, w.author, w.author_key, w.category,
                  w.series, w.series_index, w.series_key
           FROM files f JOIN works w ON w.id = f.work_id ORDER BY w.id, f.part_order, f.id"""
    ).fetchall()
    series_sizes = {  # a series gets its own folder only when the library holds at least two of its books
        r[0]: r[1]
        for r in lib.execute(
            "SELECT series_key, count(DISTINCT lower(title)) FROM works WHERE series_key IS NOT NULL GROUP BY 1"
        )
    }

    folders = people.folder_names(lib.execute("SELECT author_key, name FROM work_authors"))  # one folder per person
    stats: Counter = Counter()
    moves: list[Move] = []
    taken: set[str] = set()  # destinations already planned (case-insensitive volumes)
    for r in rows:
        src = Path(r["path"])
        sections = r["key"] in section_keys and r["ext"] != MANUAL_ZIP  # a .manuel.zip is shelved like a book
        if r["key"].startswith("manual|") and r["key"] not in section_keys and r["part"] is not None:
            stats["manuel à chapitres : laissé en place"] += 1  # merged PDF already in the library, or not yet complete
            continue
        if not src.is_file():
            stats["fichier introuvable"] += 1
            continue
        if root not in src.parents and collection not in src.parents:
            stats["hors du dossier de copie : laissé en place"] += 1
            continue
        kind = "section" if sections else "livre"
        if sections:
            label = "Sommaire" if (r["part"] or "").lower() == "sommaire" else (r["part"] or "").upper()
            name = f"{r['part_order']:02d}-{clean_segment(label)}{src.suffix.lower()}"
            dst = target_dir(root, r["category"], None) / clean_segment(r["title"]) / name
        else:
            author = folders.get(r["author_key"]) or r["author"]
            folder, name = target_dir(root, r["category"], author), clean_file_name(src.name)
            if r["series_key"] and series_sizes.get(r["series_key"], 0) >= 2:
                folder /= clean_segment(r["series"])
                if r["series_index"] is not None and not name[:1].isdigit():
                    name = f"{volume_prefix(r['series_index'])}-{name}"  # volumes sort in reading order in any file list
            dst = folder / name
        if dst == src:
            stats[f"déjà rangé ({kind})"] += 1
            continue
        if dst.as_posix().lower() in taken or (dst.exists() and dst != src):
            dst = with_suffix(dst, r["sha1"])
            stats["nom déjà pris : suffixe ajouté"] += 1
        taken.add(dst.as_posix().lower())
        moves.append(Move(r["sha1"], src, dst))
        stats[f"à déplacer ({r['category'].split('/')[0]})"] += 1
    moves += plan_hidden(man, root, collection, taken, stats)
    return moves, stats


def plan_hidden(man: sqlite3.Connection, root: Path, collection: Path, taken: set[str], stats: Counter) -> list[Move]:
    """Files hidden as duplicates (not in library.db) go to <root>/Doublons/, on the same shelves as the library."""
    if not man.execute("SELECT 1 FROM sqlite_master WHERE name = 'hidden_files'").fetchone():
        return []
    moves = []
    folder = root / DUPLICATES_DIR
    rows = man.execute(
        """SELECT f.sha1, f.dest, c.category, c.author FROM files f JOIN hidden_files h ON h.sha1 = f.sha1
           LEFT JOIN classification c ON c.path = f.path
           WHERE f.status = 'copied' AND f.dest IS NOT NULL ORDER BY f.dest"""
    ).fetchall()
    seen: set[str] = set()
    for sha1, dest, category, author in rows:
        src = Path(libpath.resolve(dest, root))
        if folder in src.parents or dest in seen or not src.is_file():
            continue
        seen.add(dest)
        if root not in src.parents and collection not in src.parents:
            continue
        dst = target_dir(folder, category or "_A-classer", author) / clean_file_name(
            src.name
        )  # same shelves as the library
        if dst.as_posix().lower() in taken or dst.exists():
            dst = with_suffix(dst, sha1)
        taken.add(dst.as_posix().lower())
        moves.append(Move(sha1, src, dst))
        stats["à déplacer (Doublons masqués)"] += 1
    return moves


def apply(data: Path, moves: list[Move], limit: int | None = None, root: Path | None = None) -> tuple[int, list[str]]:
    """Do the moves; the manifest and the journal store each path relative to the library folder `root`."""
    man = sqlite3.connect(data / "manifest.db", timeout=120)
    man.executescript(JOURNAL)
    done, errors = 0, []
    root = root or libpath.root(data)
    for i, m in enumerate(moves[:limit] if limit else moves, 1):
        try:
            if m.dst.exists():
                raise FileExistsError("destination déjà occupée")
            m.dst.parent.mkdir(parents=True, exist_ok=True)
            os.rename(m.src, m.dst)  # same volume: instant, nothing is copied
            man.execute(
                "INSERT INTO moves(sha1, src, dst, moved_at) VALUES (?, ?, ?, datetime('now'))",
                (m.sha1, libpath.relative(m.src, root), libpath.relative(m.dst, root)),
            )
            new, olds = (
                libpath.relative(m.dst, root),
                (libpath.relative(m.src, root), str(m.src)),
            )  # relative, or absolute from before
            man.execute("UPDATE files SET dest = ? WHERE dest IN (?, ?) AND status = 'copied'", (new, *olds))
            for table in ("merged", "bundles"):  # a merged manual PDF, a manual kept as a .manuel.zip
                if man.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone():
                    man.execute(f"UPDATE {table} SET dest = ? WHERE dest IN (?, ?)", (new, *olds))
            done += 1
        except OSError as exc:
            errors.append(f"{m.src.name}: {exc}")
        if i % BATCH == 0:
            man.commit()
    man.commit()
    return done, errors


def remove_empty_dirs(root: Path) -> int:
    """Delete the folders a re-organisation left empty (os.rmdir only succeeds on an empty one)."""
    removed = 0
    for folder, _, _ in sorted(os.walk(root), key=lambda t: -len(Path(t[0]).parts)):
        if Path(folder) == root or Path(folder).name == DUPLICATES_DIR:
            continue
        try:
            os.rmdir(folder)
            removed += 1
        except OSError:
            pass
    return removed


def undo(data: Path, root: Path | None = None, since_id: int | None = None) -> tuple[int, list[str]]:
    """Put every moved file back where it came from (newest first); only the moves after `since_id` when given."""
    res = libpath.resolver(data) if root is None else libpath.resolver_for(root)
    man = sqlite3.connect(data / "manifest.db", timeout=120)
    man.executescript(JOURNAL)
    done, errors = 0, []
    rows = man.execute(
        "SELECT id, src, dst FROM moves WHERE undone_at IS NULL AND id > ? ORDER BY id DESC", (since_id or 0,)
    ).fetchall()
    for mid, src, dst in rows:  # stored relative to the library folder (or absolute, outside it)
        try:
            if Path(res(src)).exists():
                raise FileExistsError("l'emplacement d'origine est occupé")
            Path(res(src)).parent.mkdir(parents=True, exist_ok=True)
            os.rename(res(dst), res(src))
            man.execute("UPDATE files SET dest = ? WHERE dest = ? AND status = 'copied'", (src, dst))
            for table in ("merged", "bundles"):
                if man.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone():
                    man.execute(f"UPDATE {table} SET dest = ? WHERE dest = ?", (src, dst))
            man.execute("UPDATE moves SET undone_at = datetime('now') WHERE id = ?", (mid,))
            done += 1
        except OSError as exc:
            errors.append(f"{Path(dst).name}: {exc}")
    man.commit()
    return done, errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--structure", type=Path, default=Path("structure.toml"))
    parser.add_argument("--apply", action="store_true", help="really move the files (default: only show the plan)")
    parser.add_argument("--limit", type=int, help="move at most N files (trial)")
    parser.add_argument("--undo", action="store_true", help="put every moved file back")
    parser.add_argument("--since-id", type=int, help="with --undo: only the moves whose journal id is above this one")
    args = parser.parse_args()

    if args.undo:
        done, errors = undo(args.data, since_id=args.since_id)
        print(f"{done} fichiers remis à leur place, {len(errors)} erreurs")
        [print("  ", e) for e in errors[:10]]
        return 0

    cfg = tomllib.loads(args.structure.read_text(encoding="utf-8"))
    root, collection = libpath.root(args.data, args.structure), Path(cfg["collection_dir"])
    if not collection.is_dir():
        print(f"Dossier de copie introuvable : {collection} (disque externe branché ?)", file=sys.stderr)
        return 1
    root.mkdir(exist_ok=True)
    if os.stat(collection).st_dev != os.stat(root).st_dev:
        print("La bibliothèque et le dossier de copie ne sont pas sur le même volume : arrêt.", file=sys.stderr)
        return 1

    moves, stats = plan(args.data, root, collection, args.structure)
    for label, n in sorted(stats.items()):
        print(f"{n:6d}  {label}")
    for m in moves[:6]:
        print(f"   {m.src.name}  ->  {m.dst.relative_to(root)}")
    if not args.apply:
        print(f"\nSimulation : {len(moves)} déplacements prévus. Relancer avec --apply pour les faire.")
        return 0
    done, errors = apply(args.data, moves, args.limit, root)
    print(f"\n{done} fichiers déplacés, {len(errors)} erreurs")
    [print("  ", e) for e in errors[:10]]
    if done:
        print(f"{remove_empty_dirs(root)} dossiers vides supprimés")
    return 0


if __name__ == "__main__":
    sys.exit(main())
