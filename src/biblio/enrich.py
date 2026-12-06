"""Metadata enrichment: find ISBN/DOI/arXiv ids locally, query public APIs, store *proposals*.

Proposals live in manifest.db (table `enrichment`, keyed by file SHA1) with a confidence
score. Nothing reaches the library until a proposal is accepted (UI) - and user decisions
('accepted'/'rejected') are never overwritten by a later run.
"""

import argparse
import json
import re
import sqlite3
import sys
import time
from dataclasses import asdict, dataclass, field
from difflib import SequenceMatcher
from pathlib import Path

from biblio import settings, sources
from biblio.build_db import is_unknown, normalize
from biblio.identifiers import LocalInfo, extract
from biblio.sources import Candidate, Http, SourceError

SCHEMA = """
CREATE TABLE IF NOT EXISTS enrichment (
    sha1 TEXT PRIMARY KEY,
    status TEXT NOT NULL,            -- proposed | none | accepted | rejected
    source TEXT, kind TEXT, confidence REAL,
    title TEXT, authors TEXT, year INTEGER, publisher TEXT, isbn TEXT, language TEXT,
    summary TEXT, subjects TEXT, doi TEXT, arxiv_id TEXT, url TEXT,
    alternatives TEXT,               -- JSON list of other candidates
    ids TEXT,                        -- JSON: identifiers found locally and where
    fetched_at TEXT
);
"""

SKIP_CATEGORIES = ("Documentation", "Auto", "Revues")  # no ISBN/DOI to find there
SKIP_SOURCE_FOLDERS = ("/SPELEOLOGIE/Bibliotheque/Revues speleo/",)  # caving reports: nothing to look up
EXPEDITION_TITLE = re.compile(r"^\d{4}-\d{2}-\D")  # "2008-04-Vietnam": year-number-place, an expedition report
ARTICLE_MAX_PAGES = 60
class Cancelled(Exception):
    """Raised by a progress hook to stop a running search at the next book."""


SURE_ENOUGH = 0.8  # a proposal at or above this is not searched again with the author read from the file name
MIN_CONFIDENCE = 0.5


@dataclass
class Result:
    best: Candidate | None = None
    alternatives: list[Candidate] = field(default_factory=list)
    info: LocalInfo = field(default_factory=LocalInfo)
    failed: bool = False  # a source was unreachable: do not record "no result"
    candidates: list[Candidate] = field(default_factory=list)  # every scored candidate, best first


def similarity(a: str, b: str) -> float:
    na, nb = normalize(a), normalize(b)
    if not na or not nb:
        return 0.0
    full = SequenceMatcher(None, na, nb).ratio()
    # "Clean Code : A Handbook..." should match "Clean Code".
    short = SequenceMatcher(None, na, normalize(b.split(":")[0])).ratio()
    # "Le cycle de Lucifal" inside "Le cycle de Lucifal. [Épisode 5], Lucifal": a subtitle was added
    words = [w for w in na.split() if len(w) > 2]
    theirs = set(nb.split())
    contained = 0.92 if len(words) >= 2 and all(w in theirs for w in words) else 0.0
    return max(full, short, contained)


def same_word(a: str, b: str) -> bool:
    """'Elisabeth' and 'Elizabeth' are the same first name; 'Cherryh' is not 'Chandler'."""
    return a == b or (len(a) > 3 and len(b) > 3 and SequenceMatcher(None, a, b).ratio() >= 0.84)


def author_overlap(local: str | None, candidates: list[str]) -> float | None:
    words = [w for w in normalize(local or "").split() if len(w) > 2]
    if not words:
        return None
    theirs = {w for a in candidates for w in normalize(a).split()}
    hits = [w for w in words if any(same_word(w, t) for t in theirs)]
    share = len(hits) / len(words)
    # the longest name is the surname in practice: finding it is nearly as good as finding everything
    if max(words, key=len) in hits:
        share = max(share, 0.85)
    return share


def score(local_title: str, local_author: str | None, cand: Candidate, by_id: bool) -> float:
    t = similarity(local_title, cand.title)
    if by_id:
        return 0.95 if t >= 0.3 or len(local_title.split()) < 3 else 0.6
    a = author_overlap(local_author, cand.authors)
    conf = min(0.75, 0.75 * t) if a is None else 0.6 * t + 0.4 * a
    if a == 0:  # same title but nobody in common among the authors: almost surely another book
        conf *= 0.4
    return round(conf * (0.5 if t < 0.6 else 1.0), 3)


def rescore(data: Path) -> dict:
    """Score the stored proposals again from scratch, with the local title and author as the library knows them.

    Only 'proposed' rows move (up or down); decisions are never touched. No network.
    """
    from biblio.build_db import title_from_filename

    man = sqlite3.connect(data / "manifest.db", timeout=60)
    man.row_factory = sqlite3.Row
    rows = man.execute(
        """SELECT e.sha1, e.confidence, e.title, e.authors, e.ids, c.title AS ctitle, c.author AS cauthor, f.name
           FROM enrichment e JOIN files f ON f.sha1 = e.sha1 AND f.status = 'copied'
           LEFT JOIN classification c ON c.path = f.path
           WHERE e.status = 'proposed' GROUP BY e.sha1"""
    ).fetchall()
    moved = 0
    for r in rows:
        cand = Candidate(
            source="rescore", kind="book", title=r["title"] or "", authors=json.loads(r["authors"] or "[]")
        )
        by_id = bool((json.loads(r["ids"] or "{}") or {}).get("found"))  # matched through an ISBN, DOI or arXiv id
        local_titles = {t for t in (r["ctitle"], title_from_filename(r["name"])) if t}
        best = max((score(t, r["cauthor"], cand, by_id) for t in local_titles), default=r["confidence"] or 0.0)
        if abs(best - (r["confidence"] or 0.0)) > 0.001:
            man.execute("UPDATE enrichment SET confidence = ? WHERE sha1 = ?", (round(best, 3), r["sha1"]))
            moved += 1
    man.commit()
    return {"examined": len(rows), "changed": moved}


COOLDOWN_SECONDS = 900
_cooling: dict[str, float] = {}  # source name -> time it may be asked again after "429 Too Many Requests"


def lookup(
    http: Http,
    info: LocalInfo,
    title: str,
    author: str | None,
    keys: dict[str, str],
    article: bool,
    comic: str | None = None,
) -> Result:
    res = Result(info=info)
    by_id: list[Candidate] = []
    scored: list[Candidate] = []

    def attempt(fn, *args, is_id: bool) -> None:
        name = getattr(fn, "__name__", "source")
        if _cooling.get(name, 0) > time.monotonic():  # this source refused us a moment ago: do not queue behind it
            res.failed = True
            return
        try:
            found = fn(http, *args)
        except SourceError as exc:
            if "429" in str(exc):
                _cooling[name] = time.monotonic() + COOLDOWN_SECONDS
            res.failed = True
            return
        for c in found:
            c.confidence = score(title, author, c, is_id)
            (by_id if is_id else scored).append(c)

    if info.arxiv_id:
        attempt(sources.arxiv_id_lookup, info.arxiv_id, is_id=True)
    if info.doi and not by_id:
        attempt(sources.crossref_doi, info.doi, is_id=True)
    if info.isbn and not by_id:
        attempt(sources.openlibrary_isbn, info.isbn, is_id=True)
        if not by_id:
            attempt(sources.bnf_isbn, info.isbn, is_id=True)

    if not by_id:
        q_title, q_author = info.title or title, info.author or author
        if article:
            attempt(sources.arxiv_title_search, q_title, is_id=False)
            attempt(sources.crossref_search, q_title, q_author, is_id=False)
            attempt(lambda h, t: sources.hal_search(h, t, 3), q_title, is_id=False)
        elif comic == "manga":
            attempt(sources.anilist_search, q_title, is_id=False)
            attempt(sources.bnf_search, q_title, q_author, is_id=False)
        else:
            attempt(sources.openlibrary_search, q_title, q_author, is_id=False)
            attempt(sources.bnf_search, q_title, q_author, is_id=False)
            if q_author and not scored:  # the author spelling may be what blocks the match: retry on the title
                attempt(sources.openlibrary_search, q_title, None, is_id=False)
                attempt(sources.bnf_search, q_title, None, is_id=False)
            if comic and keys.get("comicvine"):
                attempt(lambda h, t: sources.comicvine_search(h, keys["comicvine"], t), q_title, is_id=False)
            if keys.get("google"):
                attempt(
                    lambda h, t, a: sources.google_books(h, keys["google"], None, t, a), q_title, q_author, is_id=False
                )

    pool = sorted(by_id or scored, key=lambda c: -c.confidence)
    res.candidates = pool[:6]
    if pool and pool[0].confidence >= MIN_CONFIDENCE:
        res.best, res.alternatives = pool[0], pool[1:3]
    return res


def comic_query(category: str, title: str) -> str:
    """'BD/Valérian' + 'T01 - Nitaar' -> 'Valérian Nitaar': the series lives in the folder, not in the file name."""
    parts = category.split("/")
    series = parts[1] if len(parts) > 1 and parts[0] == "BD" else ""
    if normalize(series) in {"bande dessinee", "bd", "comics", "manga"}:  # a generic folder, not a series
        series = ""
    rest = re.sub(r"^\s*(?:T|Tome|Vol\.?|N°?)\s*\d+\s*[-–:.]?\s*", "", title, flags=re.I)
    rest = re.sub(r"\b(?:T|Tome)\s*\d+\b", " ", rest, flags=re.I)  # "Série - T04 - Titre" -> "Série - Titre"
    rest = re.sub(r"(?:\s+[-–])+\s+", " ", rest)  # separators between words, not hyphens inside names
    if series and normalize(series) not in normalize(rest):
        rest = f"{series} {rest}"
    return re.sub(r"\s+", " ", rest).strip()


SEPARATOR = re.compile(r"\s+[-–]\s+")
VOLUME_PART = re.compile(r"(?:(?:T|Tome|Vol\.?|N°?)\s*)?\d+", re.I)


def title_author_variants(name: str) -> list[tuple[str, str]]:
    """'Terrain De Chasse - Patricia Briggs' or 'Camus, Albert - La Peste': the author is part of the name.

    The author is at one end or the other, so both readings are returned as (title, author); the scoring rejects the wrong one.
    """
    parts = [p.strip() for p in SEPARATOR.split(name) if p.strip() and not VOLUME_PART.fullmatch(p.strip())]
    if len(parts) < 2:
        return []
    return [(" ".join(parts[:-1]), parts[-1]), (" ".join(parts[1:]), parts[0])]


def enrich_file(
    http: Http, path: Path, title: str, author: str | None, keys: dict[str, str], category: str = ""
) -> Result:
    info = extract(path)
    if is_unknown(author):
        author = None  # 'Inconnu(e)' is not a name to match candidates against
    if category.startswith("BD"):
        title = info.title or comic_query(category, title)
        info.title = None  # the series-aware query drives the search
    article = path.suffix.lower() == ".pdf" and not info.isbn and (info.pages or 999) <= ARTICLE_MAX_PAGES
    comic = ("manga" if category.startswith("BD/Manga") else "comic") if category.startswith("BD") else None
    res = lookup(http, info, title, author, keys, article, comic)
    if author or info.author or article or comic or (res.best and res.best.confidence >= SURE_ENOUGH):
        return res
    for t, a in title_author_variants(title):  # no author known: it may be written in the file name
        alt = lookup(http, info, t, a, keys, article, comic)
        if alt.best and (not res.best or alt.best.confidence > res.best.confidence):
            res = alt
        elif alt.failed and not res.best:
            res.failed = True  # a source was unreachable: do not record "no result" for this book
    return res


def save(db: sqlite3.Connection, sha1: str, res: Result) -> None:
    """Record a result; user decisions (accepted/rejected) are never overwritten."""
    if res.best is None and res.failed:
        return  # unreachable source: leave the file pending for a later run
    c = res.best
    row = (
        sha1,
        "proposed" if c else "none",
        c.source if c else None,
        c.kind if c else None,
        c.confidence if c else None,
        c.title if c else None,
        json.dumps(c.authors) if c else None,
        c.year if c else None,
        c.publisher if c else None,
        c.isbn or res.info.isbn if c else None,
        c.language if c else None,
        c.summary if c else None,
        json.dumps(c.subjects) if c else None,
        c.doi or res.info.doi if c else None,
        c.arxiv_id or res.info.arxiv_id if c else None,
        c.url if c else None,
        json.dumps([asdict(a) for a in res.alternatives]),
        json.dumps({"found": res.info.found, "isbn": res.info.isbn, "doi": res.info.doi, "arxiv": res.info.arxiv_id}),
    )
    db.execute(
        """INSERT INTO enrichment(sha1, status, source, kind, confidence, title, authors, year, publisher, isbn,
               language, summary, subjects, doi, arxiv_id, url, alternatives, ids, fetched_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
           ON CONFLICT(sha1) DO UPDATE SET status=excluded.status, source=excluded.source, kind=excluded.kind,
               confidence=excluded.confidence, title=excluded.title, authors=excluded.authors, year=excluded.year,
               publisher=excluded.publisher, isbn=excluded.isbn, language=excluded.language,
               summary=excluded.summary, subjects=excluded.subjects, doi=excluded.doi, arxiv_id=excluded.arxiv_id,
               url=excluded.url, alternatives=excluded.alternatives, ids=excluded.ids, fetched_at=excluded.fetched_at
           WHERE enrichment.status IN ('proposed', 'none')""",
        row,
    )
    db.commit()


def pending_files(data: Path, limit: int, category: str = "", shard: tuple[int, int] = (0, 1)) -> list[dict]:
    """One representative file per work (epub first) that has no enrichment row yet."""
    lib = sqlite3.connect(f"file:{data / 'library.db'}?mode=ro", uri=True)
    lib.row_factory = sqlite3.Row
    man = sqlite3.connect(data / "manifest.db", timeout=60)
    man.executescript(SCHEMA)
    done = {r[0] for r in man.execute("SELECT sha1 FROM enrichment")}
    for folder in SKIP_SOURCE_FOLDERS:  # by where the book came from: the library may not be sorted yet
        done |= {r[0] for r in man.execute("SELECT sha1 FROM files WHERE path LIKE ?", (f"%{folder}%",)) if r[0]}
    rows = lib.execute(
        """SELECT w.id AS work_id, w.title, w.author, w.category, f.sha1, f.path, f.ext
           FROM works w JOIN files f ON f.work_id = w.id
           ORDER BY w.id, CASE f.ext WHEN '.epub' THEN 0 WHEN '.pdf' THEN 1 ELSE 2 END"""
    )
    out, seen = [], set()
    for r in rows:
        if r["work_id"] in seen:
            continue
        seen.add(r["work_id"])
        if r["sha1"] in done or r["category"].startswith(SKIP_CATEGORIES) or EXPEDITION_TITLE.match(r["title"]):
            continue
        if category and not r["category"].startswith(category):
            continue
        if int(r["sha1"][:8], 16) % shard[1] != shard[0]:  # parallel streams take disjoint files
            continue
        out.append(dict(r))
        if len(out) >= limit:
            break
    return out


def run_batch(
    data: Path,
    limit: int,
    category: str = "",
    on_progress=None,
    http: Http | None = None,
    shard: tuple[int, int] = (0, 1),
    on_item=None,
) -> dict:
    stored = settings.load_keys()
    keys = {
        "google": stored.get("googlebooks", ""),
        "openalex": stored.get("openalex", ""),
        "comicvine": stored.get("comicvine", ""),
    }
    http = http or Http()
    man = sqlite3.connect(data / "manifest.db", timeout=60)
    man.executescript(SCHEMA)
    todo = pending_files(data, limit, category, shard)
    counts = {"proposed": 0, "none": 0, "skipped": 0}
    for i, f in enumerate(todo, 1):
        path = Path(f["path"])
        if on_item:
            on_item(f["title"])
        if not path.is_file():  # external drive unplugged
            counts["skipped"] += 1
            continue
        res = enrich_file(http, path, f["title"], f["author"], keys, f["category"])
        save(man, f["sha1"], res)
        counts["proposed" if res.best else "none" if not res.failed else "skipped"] += 1
        if on_progress:
            on_progress(i, len(todo), counts)
    return counts


def selected_files(data: Path, work_ids: list[int]) -> list[dict]:
    """One representative file (epub first) for each of the chosen works, in the order given."""
    lib = sqlite3.connect(f"file:{data / 'library.db'}?mode=ro", uri=True)
    lib.row_factory = sqlite3.Row
    out = []
    for wid in dict.fromkeys(work_ids):
        row = lib.execute(
            """SELECT w.id AS work_id, w.title, w.author, w.category, f.sha1, f.path, f.ext
               FROM works w JOIN files f ON f.work_id = w.id WHERE w.id = ?
               ORDER BY CASE f.ext WHEN '.epub' THEN 0 WHEN '.pdf' THEN 1 ELSE 2 END LIMIT 1""",
            (wid,),
        ).fetchone()
        if row:
            out.append(dict(row))
    return out


def run_selection(
    data: Path, work_ids: list[int], on_progress=None, http: Http | None = None, method=None, on_item=None
) -> dict:
    """Look up the chosen books again, whatever happened to them before (none found, refused, still proposed).

    A proposal already accepted is left alone: it was applied to the library by the user.
    `method(http, path, file, keys)` returns the Result for one book; by default the usual lookup by identifier or title.
    """
    stored = settings.load_keys()
    keys = {
        "google": stored.get("googlebooks", ""),
        "openalex": stored.get("openalex", ""),
        "comicvine": stored.get("comicvine", ""),
    }
    http = http or Http()
    man = sqlite3.connect(data / "manifest.db", timeout=60)
    man.executescript(SCHEMA)
    todo = selected_files(data, work_ids)
    counts = {"proposed": 0, "none": 0, "skipped": 0, "accepted": 0}
    for i, f in enumerate(todo, 1):
        path = Path(f["path"])
        if on_item:
            on_item(f["title"])
        status = man.execute("SELECT status FROM enrichment WHERE sha1 = ?", (f["sha1"],)).fetchone()
        if status and status[0] == "accepted":
            counts["accepted"] += 1
        elif not path.is_file():  # external drive unplugged, Dropbox folder missing
            counts["skipped"] += 1
        else:
            if status and status[0] == "rejected":
                man.execute("DELETE FROM enrichment WHERE sha1 = ?", (f["sha1"],))  # asked again on purpose
            if method:
                res = method(http, path, f, keys)
            else:
                res = enrich_file(http, path, f["title"], f["author"], keys, f["category"])
            save(man, f["sha1"], res)
            counts["proposed" if res.best else "none" if not res.failed else "skipped"] += 1
        if on_progress:
            on_progress(i, len(todo), counts)
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--category", default="", help="only works whose category starts with this")
    parser.add_argument("--shard", default="0/1", help="i/n: this stream takes the files whose hash falls on i of n")
    parser.add_argument("--rescore", action="store_true", help="re-score the stored proposals locally, no network")
    args = parser.parse_args()
    if args.rescore:
        print(rescore(args.data))
        return 0
    start = time.monotonic()

    def show(i: int, n: int, counts: dict) -> None:
        if i % 10 == 0 or i == n:
            print(f"[{i}/{n}] {counts} {(time.monotonic() - start) / i:.1f}s/file", flush=True)

    i, n = (int(x) for x in args.shard.split("/"))
    print(run_batch(args.data, args.limit, args.category, show, shard=(i, n)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
