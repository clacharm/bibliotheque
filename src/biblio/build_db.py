"""Build data/library.db (works, files, full-text index) from the copy manifest.

library.db is disposable: it is rebuilt from scratch from manifest.db +
classification, which stay the source of truth until the library is organised.
One *work* = one book; it owns one *file* per format/edition (a SHA1 each).
"""

import argparse
import json
import re
import sqlite3
import sys
import tomllib
import unicodedata
from pathlib import Path

from biblio import libpath, manual_zip, multipart, people, series

SCHEMA = """
CREATE TABLE works (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL UNIQUE,         -- normalised author + title, used to group formats
    title TEXT NOT NULL,
    author TEXT,
    author_key TEXT,                  -- word-order independent, to group author spellings
    category TEXT NOT NULL,
    isbn TEXT, year INTEGER, publisher TEXT, language TEXT,   -- from accepted enrichment proposals
    summary TEXT, subjects TEXT, doi TEXT, arxiv_id TEXT, url TEXT,
    series TEXT, series_index INTEGER, series_key TEXT,       -- from the title (series.py)
    paper INTEGER NOT NULL DEFAULT 0,  -- also (or only) on paper
    paper_location TEXT,
    wish INTEGER NOT NULL DEFAULT 0,   -- wished, not owned
    rework INTEGER NOT NULL DEFAULT 0, -- a file of this book is flagged as to be reworked (repair, spelling)
    meta_diff INTEGER NOT NULL DEFAULT 0  -- the EPUB's own metadata differs from this record (meta_sync)
);
CREATE TABLE files (
    id INTEGER PRIMARY KEY,
    work_id INTEGER NOT NULL REFERENCES works(id),
    sha1 TEXT NOT NULL,
    ext TEXT NOT NULL,
    size INTEGER NOT NULL,
    path TEXT NOT NULL,               -- where the copy lives now
    part TEXT,                        -- chapter label for manuals scanned page range by page range
    part_order INTEGER NOT NULL DEFAULT 0,
    UNIQUE (work_id, sha1)
);
CREATE INDEX idx_files_sha1 ON files(sha1);
CREATE TABLE sections (               -- the PDF sections of a .manuel.zip, in reading order (from its manifest.json)
    file_id INTEGER NOT NULL REFERENCES files(id),
    pos INTEGER NOT NULL,
    file TEXT NOT NULL,               -- name inside the archive
    label TEXT NOT NULL,
    size INTEGER NOT NULL,
    PRIMARY KEY (file_id, pos)
);
CREATE TABLE origins (                -- every original location of a file (incl. duplicates)
    sha1 TEXT NOT NULL,
    path TEXT NOT NULL
);
CREATE INDEX idx_files_work ON files(work_id);
CREATE INDEX idx_origins_sha1 ON origins(sha1);
CREATE INDEX idx_works_category ON works(category);
CREATE INDEX idx_works_author_key ON works(author_key);
CREATE INDEX idx_works_series ON works(series_key);
CREATE TABLE work_authors (           -- every person named in a work's author string ('A et B' gives two rows)
    work_id INTEGER NOT NULL REFERENCES works(id),
    author_key TEXT NOT NULL,
    name TEXT NOT NULL,
    pos INTEGER NOT NULL
);
CREATE INDEX idx_work_authors_key ON work_authors(author_key);
CREATE INDEX idx_work_authors_work ON work_authors(work_id);
CREATE VIRTUAL TABLE search USING fts5(
    title, author, category, filenames, extra,
    tokenize = 'unicode61 remove_diacritics 2'
);
"""


def normalize(text: str) -> str:
    """Lowercase, strip accents, drop bracketed parts and punctuation."""
    text = re.sub(r"[\(\[].*?[\)\]]", " ", text)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def title_from_filename(name: str) -> str:
    stem = Path(name).stem.replace("_", " ")
    return re.sub(r"\s+", " ", stem).strip() or name


PERSON_KEYS: dict[str, str] = {}  # person as written -> key, filled by build() so that spellings unite


def author_key(author: str | None) -> str:
    """Key of the first person of an author string: 'King, Stephen' and 'Stephen King' agree, so do co-authored forms."""
    chunks = people.split_people(author)
    if not chunks:
        return ""
    return PERSON_KEYS.get(chunks[0]) or people.person_key(chunks[0]) or " ".join(sorted(normalize(chunks[0]).split()))


def add_paper_books(db, src) -> None:
    """Books that exist on paper only (or are wished): works without any file."""
    if not src.execute("SELECT 1 FROM sqlite_master WHERE name = 'paper_books'").fetchone():
        return
    rows = src.execute(
        """SELECT id, title, author, category, series, series_index, year, publisher, language, isbn, summary,
                  subjects, location, status FROM paper_books"""
    ).fetchall()
    for r in rows:
        akey = author_key(r[2])
        skey = f"~|{series.fold(r[4])}" if r[4] else None
        cur = db.execute(
            """INSERT INTO works(key, title, author, author_key, category, year, publisher, language, isbn, summary,
                   subjects, series, series_index, series_key, paper, paper_location, wish)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (f"paper|{r[0]}", r[1], r[2], akey or None, r[3] or "_A-classer", r[6], r[7], r[8], r[9], r[10], r[11],
             r[4], r[5], skey, int(r[13] == "papier"), r[12], int(r[13] == "souhaite")),
        )  # fmt: skip
        refresh_work_authors(db, cur.lastrowid, r[2])


UNKNOWN_AUTHORS = {"inconnu", "auteur inconnu"}  # placeholders written in place of a name: as good as no author


def is_unknown(author: str | None) -> bool:
    """No author, or a placeholder such as 'Inconnu(e)': a found author may take its place."""
    return not author or author_key(author) in UNKNOWN_AUTHORS


def refresh_work_authors(db, work_id: int, author: str | None) -> None:
    """Rewrite the persons of one work after its author string was edited."""
    db.execute("DELETE FROM work_authors WHERE work_id = ?", (work_id,))
    db.executemany(
        "INSERT INTO work_authors(work_id, author_key, name, pos) VALUES (?, ?, ?, ?)",
        [
            (work_id, PERSON_KEYS.get(c) or people.person_key(c), c, i)
            for i, c in enumerate(people.split_people(author))
        ],
    )


def backfill_work_authors(db) -> int:
    """Persons of the works that have an author but no row in work_authors (books added by the import before it
    wrote them): without a row the book is missing from its author's page. Returns how many works were fixed."""
    rows = db.execute(
        "SELECT id, author FROM works WHERE author IS NOT NULL AND author <> '' "
        "AND NOT EXISTS (SELECT 1 FROM work_authors a WHERE a.work_id = works.id)"
    ).fetchall()
    for r in rows:
        refresh_work_authors(db, r[0], r[1])
    db.commit()
    return len(rows)


def work_key(author: str | None, title: str) -> str:
    return f"{author_key(author)}|{normalize(title)}"


def _group_config(structure: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    roots, section_roots = multipart.DEFAULT_ROOTS, multipart.SECTION_ROOTS
    if structure.exists():
        cfg = tomllib.loads(structure.read_text(encoding="utf-8"))
        roots = tuple(cfg.get("multipart_roots", roots))
        section_roots = tuple(cfg.get("section_roots", section_roots))
    return roots, section_roots


def section_group_keys(man: sqlite3.Connection, structure: Path) -> set[str]:
    """Keys of the manuals split by section code (never merged into one PDF)."""
    roots, section_roots = _group_config(structure)
    parts = multipart.load_parts(man, tuple({*roots, *section_roots}))
    return set(multipart.section_groups(parts, section_roots, multipart.load_orders(man)))


def chapter_groups(man: sqlite3.Connection, structure: Path, res=None) -> dict[str, list[multipart.Part]]:
    """Manuals split into files: numbered chapters (00a, 01...) and section-coded ones (Nissan AT, BR...)."""
    roots, section_roots = _group_config(structure)
    parts = multipart.load_parts(man, tuple({*roots, *section_roots}), res or libpath.resolver(None, structure))
    orders = multipart.load_orders(man)
    sections = multipart.section_groups(parts, section_roots, orders)
    return {**multipart.group_parts(parts, roots, orders), **sections}


def add_sections(db: sqlite3.Connection, file_id: int, meta: dict | None) -> None:
    """The sections of a .manuel.zip, so that the book sheet and the reader list them without opening the archive."""
    db.executemany(
        "INSERT INTO sections(file_id, pos, file, label, size) VALUES (?, ?, ?, ?, ?)",
        [(file_id, i, s["file"], s["label"], s["size"]) for i, s in enumerate((meta or {}).get("sections", []))],
    )


def add_manuals(
    db: sqlite3.Connection, man: sqlite3.Connection, groups: dict[str, list[multipart.Part]], res, meta_of=None
) -> int:
    """One work per manual: its .manuel.zip when it was packed (plus the merged PDF, another format of the same book),
    else its merged PDF when it exists, else the chapters copied so far. An archive whose chapters are no longer found
    (removed once packed, or a folder the grouping no longer recognises) is still shown, from the `bundles` table."""
    has_merged = manual_zip.has_table(man, "merged")
    bundles = (
        {r[0]: r[1:] for r in man.execute("SELECT rel_dir, dest, sha1, size, title, category FROM bundles")}
        if manual_zip.has_table(man, "bundles")
        else {}
    )
    added = 0
    twins = multipart.duplicate_groups(groups)  # the same manual stored in two folders is shown once
    for rel_dir in sorted(set(groups) | set(bundles)):
        parts = groups.get(rel_dir, [])
        if rel_dir in twins and rel_dir not in bundles:
            continue
        ready = [p for p in parts if p.dest and p.sha1]
        merged = None
        if has_merged:
            merged = man.execute(
                "SELECT dest, sha1, size, category FROM merged WHERE rel_dir = ?", (rel_dir,)
            ).fetchone()
        bundle = bundles.get(rel_dir)
        if not ready and not merged and not bundle:
            continue
        if parts:  # the current classification, not the one at merge time
            title, category = multipart.title_of(rel_dir), multipart.group_category(man, parts)
        else:
            title, category = bundle[3], bundle[4]
        cur = db.execute(
            "INSERT INTO works(key, title, author, author_key, category) VALUES (?, ?, NULL, NULL, ?)",
            (f"manual|{rel_dir}", title, category),
        )
        if bundle:
            dest, sha, size = bundle[:3]
            file_id = db.execute(
                "INSERT INTO files(work_id, sha1, ext, size, path) VALUES (?, ?, ?, ?, ?)",
                (cur.lastrowid, sha, manual_zip.EXT, size, res(dest)),
            ).lastrowid
            add_sections(db, file_id, meta_of(sha, Path(res(dest))) if meta_of else None)
        if merged or bundle:
            files = [(merged[1], ".pdf", merged[2], res(merged[0]), None, 0)] if merged else []
        else:
            files = [
                (p.sha1, ".pdf", p.size, p.dest, p.label, i if p.pos is None else p.pos)
                for i, p in enumerate(
                    parts
                )  # the position in the full manual (or the recorded one), so file names stay stable while it is
                # still being copied
                if p.dest and p.sha1
            ]
        seen = set()
        for sha, ext, size, dest, label, order in files:
            if sha in seen:
                continue
            seen.add(sha)
            db.execute(
                "INSERT INTO files(work_id, sha1, ext, size, path, part, part_order) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (cur.lastrowid, sha, ext, size, dest, label, order),
            )
        added += 1
    return added


def build(data: Path, structure: Path = Path("structure.toml")) -> tuple[int, int]:
    final = data / "library.db"
    out = data / "library.db.building"  # built apart and swapped in at the end: a running server keeps a whole file
    for stale in (out, *(Path(f"{out}{extra}") for extra in ("-wal", "-shm", "-journal"))):
        stale.unlink(missing_ok=True)
    db = sqlite3.connect(out)
    db.executescript(SCHEMA)
    src = sqlite3.connect(f"file:{data / 'manifest.db'}?mode=ro", uri=True, timeout=60)

    has_hidden = src.execute("SELECT 1 FROM sqlite_master WHERE name = 'hidden_files'").fetchone()
    has_enrichment = src.execute("SELECT 1 FROM sqlite_master WHERE name = 'enrichment'").fetchone()
    enrich_cols = "e.authors, e.year, e.publisher, e.isbn, e.language, e.summary, e.subjects, e.doi, e.arxiv_id, e.url"
    rows = src.execute(
        f"""SELECT f.path, f.sha1, f.name, f.ext, f.size, f.dest, c.category, c.author, c.title,
                   {enrich_cols if has_enrichment else ", ".join(["NULL"] * 10)}
            FROM files f LEFT JOIN classification c ON c.path = f.path
            {"LEFT JOIN enrichment e ON e.sha1 = f.sha1 AND e.status = 'accepted'" if has_enrichment else ""}
            WHERE f.status = 'copied' AND f.sha1 IS NOT NULL
              {"AND f.sha1 NOT IN (SELECT sha1 FROM hidden_files)" if has_hidden else ""}"""
    ).fetchall()

    res = libpath.resolver(data, structure)  # the manifest holds paths relative to the library folder of this machine
    groups = chapter_groups(src, structure, res)
    grouped = {p.path for parts in groups.values() for p in parts}  # chapters never show up as books
    grouped |= manual_zip.bundled_paths(src)  # nor once packed into a .manuel.zip (even after their removal)
    meta_db: list[sqlite3.Connection] = []

    def meta_of(sha1: str, path: Path) -> dict | None:
        """manifest.json of an archive, kept in manifest.db after its first reading (the file may be online-only)."""
        if not meta_db:
            meta_db.append(sqlite3.connect(data / "manifest.db", timeout=60))
        return manual_zip.cached_meta(meta_db[0], sha1, path)

    work_ids: dict[str, int] = {}
    exts_of: dict[str, set[str]] = {}
    books = []
    for opath, sha1, name, ext, size, dest, category, author, meta_title, *meta in rows:
        if opath in grouped:
            continue
        if is_unknown(author) and meta[0]:
            author = (json.loads(meta[0]) or [None])[0]  # only fills a missing author
        if ext == manual_zip.EXT and (found := meta_of(sha1, Path(res(dest)))):
            meta_title = meta_title or found["title"]  # a title chosen by hand wins over the archive's own
            meta[4] = meta[4] or found.get("language")
            meta[6] = meta[6] or manual_zip.subjects_of(found)
        books.append(
            (opath, sha1, name, ext, size, res(dest), category, author, meta_title or title_from_filename(name), meta)
        )
    PERSON_KEYS.clear()
    PERSON_KEYS.update(people.canonicalize(b[7] for b in books))
    infos = series.resolve(
        [(author_key(b[7]), b[7], b[8], b[6] or "_A-classer", title_from_filename(b[2])) for b in books]
    )
    on_paper = {}
    if src.execute("SELECT 1 FROM sqlite_master WHERE name = 'paper_files'").fetchone():
        on_paper = dict(src.execute("SELECT sha1, location FROM paper_files"))
    to_rework = set()
    if src.execute("SELECT 1 FROM sqlite_master WHERE name = 'rework_files'").fetchone():
        to_rework = {r[0] for r in src.execute("SELECT sha1 FROM rework_files")}
    forced = {}  # series chosen by hand (bulk edit page): beats whatever the titles say
    if src.execute("SELECT 1 FROM sqlite_master WHERE name = 'series_overrides'").fetchone():
        forced = {r[0]: (r[1], r[2]) for r in src.execute("SELECT sha1, series, series_index FROM series_overrides")}
    forced_names = {series.fold(v[0]) for v in forced.values() if v[0]}  # a hand-named series absorbs same-named ones
    for (opath, sha1, name, ext, size, dest, category, author, _, meta), info in zip(books, infos, strict=True):
        if sha1 in forced:
            info = series.SeriesInfo(forced[sha1][0], forced[sha1][1], info.title)
        by_hand = sha1 in forced or bool(info.series and series.fold(info.series) in forced_names)
        e_authors, year, publisher, isbn, language, summary, subjects, doi, arxiv_id, url = meta
        title = info.title
        base_key = work_key(author, title)
        if not author_key(author):  # no author: the shelf keeps unrelated files with the same name apart
            base_key += f"@{category or '_A-classer'}"
        key, n = base_key, 1
        while key in work_ids and ext in exts_of[key]:  # a work holds one file per format
            n += 1
            key = f"{base_key}#{n}"
        exts_of.setdefault(key, set()).add(ext)
        if key not in work_ids:
            cur = db.execute(
                """INSERT INTO works(key, title, author, author_key, category,
                       isbn, year, publisher, language, summary, subjects, doi, arxiv_id, url,
                       series, series_index, series_key)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (key, title, author, author_key(author) or None, category or "_A-classer",
                 isbn, year, publisher, language, summary, subjects, doi, arxiv_id, url,
                 info.series, info.index, (f"~|{series.fold(info.series)}" if by_hand else f"{author_key(author)}|{series.fold(info.series)}")
                 if info.series else None),
            )  # fmt: skip
            work_ids[key] = cur.lastrowid  # type: ignore[assignment]
            db.executemany(
                "INSERT INTO work_authors(work_id, author_key, name, pos) VALUES (?, ?, ?, ?)",
                [
                    (work_ids[key], PERSON_KEYS.get(c) or people.person_key(c), c, i)
                    for i, c in enumerate(people.split_people(author))
                ],
            )
        elif summary or isbn:  # a later format of the same work may carry the metadata
            db.execute(
                """UPDATE works SET isbn = coalesce(isbn, ?), year = coalesce(year, ?),
                       publisher = coalesce(publisher, ?), language = coalesce(language, ?),
                       summary = coalesce(summary, ?), subjects = coalesce(subjects, ?),
                       doi = coalesce(doi, ?), arxiv_id = coalesce(arxiv_id, ?), url = coalesce(url, ?) WHERE id = ?""",
                (isbn, year, publisher, language, summary, subjects, doi, arxiv_id, url, work_ids[key]),
            )
        file_id = db.execute(
            "INSERT INTO files(work_id, sha1, ext, size, path) VALUES (?, ?, ?, ?, ?)",
            (work_ids[key], sha1, ext, size, dest),
        ).lastrowid
        if ext == manual_zip.EXT:
            add_sections(db, file_id, meta_of(sha1, Path(dest)))  # type: ignore[arg-type]
        if sha1 in to_rework:
            db.execute("UPDATE works SET rework = 1 WHERE id = ?", (work_ids[key],))
        if sha1 in on_paper:
            db.execute(
                "UPDATE works SET paper = 1, paper_location = coalesce(paper_location, ?) WHERE id = ?",
                (on_paper[sha1], work_ids[key]),
            )

    add_manuals(db, src, groups, res, meta_of)
    for conn in meta_db:
        conn.close()
    add_paper_books(db, src)
    db.executemany(
        "INSERT INTO origins(sha1, path) VALUES (?, ?)",
        src.execute("SELECT sha1, path FROM files WHERE status IN ('copied', 'duplicate') AND sha1 IS NOT NULL"),
    )
    # Mac file names and pasted text often carry decomposed accents (e + U+0301): index them composed, like the queries
    db.create_function("nfc", 1, lambda text: unicodedata.normalize("NFC", text) if text else text, deterministic=True)
    db.execute(
        """INSERT INTO search(rowid, title, author, category, filenames, extra)
           SELECT w.id, nfc(w.title), nfc(COALESCE(w.author, '')), w.category,
                  nfc((SELECT group_concat(replace(replace(f.path, '/', ' '), '_', ' '), ' ')
                       FROM files f WHERE f.work_id = w.id)),
                  nfc(trim(COALESCE(w.summary, '') || ' ' || COALESCE(w.subjects, '') || ' ' || COALESCE(w.publisher, '')))
           FROM works w"""
    )
    series.unify_series_keys(db)
    from biblio import meta_sync  # after the works exist; imported here because meta_sync needs this module

    man_cache = sqlite3.connect(data / "manifest.db")
    try:
        meta_sync.refresh_flags(db, man_cache)
    finally:
        man_cache.close()
    db.commit()
    n_files = db.execute("SELECT count(*) FROM files").fetchone()[0]
    n_works = db.execute("SELECT count(*) FROM works").fetchone()[0]
    db.close()
    for extra in ("-wal", "-shm", "-journal"):
        Path(f"{final}{extra}").unlink(missing_ok=True)
    out.replace(final)
    return n_works, n_files


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("data"))
    args = parser.parse_args()
    works, files = build(args.data)
    print(f"{works} oeuvres, {files} fichiers -> {args.data / 'library.db'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
