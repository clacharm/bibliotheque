"""Author profiles from public sources: biography, portrait and complete bibliography.

Only the author's public name goes to the web (French Wikipedia, Wikidata, Wikimedia Commons, Open Library); the
books we own are compared locally. Everything is stored in manifest.db (tables `author_profiles`, `author_works`),
with the source and licence of each text and image. A biography edited by hand is never overwritten.
Batch for the most prolific authors, throttled and resumable: python -m biblio.authors --limit 50
"""

import argparse
import hashlib
import html
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

from biblio.series import clean, fold, same_person
from biblio.series import number as volume_number
from biblio.sources import Http, SourceError

SCHEMA = """
CREATE TABLE IF NOT EXISTS author_profiles (
    author_key TEXT PRIMARY KEY,
    name TEXT,
    status TEXT NOT NULL DEFAULT 'found',  -- found | none (nobody matched; not searched again by the batch)
    wikipedia_title TEXT, wikipedia_url TEXT, wikidata_id TEXT, website TEXT,
    bio TEXT, bio_source TEXT, bio_license TEXT,
    birth TEXT, death TEXT, nationality TEXT,
    image_url TEXT, image_file TEXT, image_page TEXT, image_credit TEXT, image_license TEXT,
    match_note TEXT,
    fetched_at TEXT,
    edited INTEGER NOT NULL DEFAULT 0,    -- the biography was written by hand: refreshes leave it alone
    no_bio INTEGER NOT NULL DEFAULT 0     -- 'pas de biographie': do not look for one
);
CREATE TABLE IF NOT EXISTS author_works (
    id INTEGER PRIMARY KEY,
    author_key TEXT NOT NULL,
    title TEXT NOT NULL, title_alt TEXT,   -- French title and original/other title when both are known
    year INTEGER, series TEXT, series_index INTEGER,
    source TEXT NOT NULL, source_url TEXT
);
CREATE INDEX IF NOT EXISTS idx_author_works ON author_works(author_key);
"""

WIKIPEDIA = "https://fr.wikipedia.org"
SPARQL = "https://query.wikidata.org/sparql"
LICENSE_BIO = "CC BY-SA 4.0"
PERSON_WORDS = re.compile(
    r"écrivain|auteur|romancier|romancière|nouvelliste|poète|poétesse|dramaturge|scénariste|dessinat|illustrat|essayiste"
    r"|philosophe|journaliste|historien|traduct|biographe|chroniqueur|mangaka|ingénieur|professeur|chercheu|médecin"
    r"|physicien|chimiste|mathématicien|informaticien|économiste|enseignant|naturaliste|biologiste|psycholog"
    r"|sociolog|théolog|universitaire|photographe|avocat|éditeur|cuisini|mécanicien|électricien",
    re.IGNORECASE,
)
FREE_LICENSE = re.compile(r"^(CC[ -]BY|CC0|Public domain|PD[ -]|GFDL|Attribution|OGL|FAL)", re.IGNORECASE)
SERIES_TYPES = {"Q277759", "Q1667921", "Q13593966", "Q7725310", "Q21198342", "Q2621812", "Q1004"}  # series, cycles
EDITION_TYPES = {"Q3331189"}  # a version/edition/translation, not the work
MAX_CANDIDATES = 4
MIN_WORKS_FROM_WIKIDATA = 3  # below this, Open Library completes the list


@dataclass
class Person:
    title: str
    url: str
    description: str
    extract: str
    qid: str | None
    image_src: str | None = None
    image_original: str | None = None
    facts: dict = field(default_factory=dict)
    works: list[dict] | None = None
    hits: int = 0
    lang: str = "fr"  # the Wikipedia the page comes from


def now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def search_name(name: str) -> str:
    """'Hamilton, Peter F.' -> 'Peter F. Hamilton'."""
    last, comma, first = name.partition(",")
    return clean(f"{first} {last}") if comma and first.strip() and "," not in first else clean(name)


def name_matches(page_title: str, name: str) -> bool:
    """The page is titled like the author ('Peter F. Hamilton (écrivain)'); a different first name does not match."""
    base = re.sub(r"\s*\(.*\)$", "", page_title)
    return same_person(base, name) and len(fold(base).split()) >= min(2, len(fold(name).split()))


def strip_tags(text: str) -> str:
    return clean(html.unescape(re.sub(r"<[^>]+>", " ", text)))


# ------------------------------------------------------------------ Wikipedia
class PageNotFound(SourceError):
    """The Wikipedia page named by hand does not exist."""


WIKI_URL = re.compile(r"^https?://([a-z\-]+)(?:\.m)?\.wikipedia\.org/(?:wiki/|w/index\.php\?(?:[^#]*&)?title=)([^&?#]+)", re.IGNORECASE)


def parse_page(ref: str) -> tuple[str, str]:
    """('en', 'Philip Pullman') for the address of a Wikipedia page, ('fr', title) for a plain title."""
    ref = ref.strip()
    if m := WIKI_URL.match(ref):
        return m.group(1).lower(), unquote(m.group(2)).replace("_", " ")
    return "fr", ref


def french_page(http: Http, lang: str, title: str) -> tuple[str, str]:
    """The French article of a page of another Wikipedia when there is one (the biography is shown in French)."""
    if lang == "fr":
        return lang, title
    resp = http.get(
        f"https://{lang}.wikipedia.org/w/api.php", action="query", prop="langlinks", lllang="fr", lllimit=1,
        redirects=1, titles=title, format="json",
    )  # fmt: skip
    refused(resp, f"{lang}.wikipedia.org")
    for page in resp.json().get("query", {}).get("pages", {}).values():
        for link in page.get("langlinks", []):
            return "fr", link.get("*") or link.get("title") or title
    return lang, title


def refused(resp, host: str) -> None:
    """Anything but 200 here is the source failing or refusing us, which must never be recorded as 'no page'."""
    if resp.status_code != 200:
        raise SourceError(f"{host}: HTTP {resp.status_code}")


def wikipedia_summary(http: Http, title: str, lang: str = "fr") -> Person | None:
    base = f"https://{lang}.wikipedia.org"
    resp = http.get(f"{base}/api/rest_v1/page/summary/{quote(title.replace(' ', '_'), safe='')}")
    if resp.status_code == 404:
        return None  # there really is no such page
    refused(resp, f"{lang}.wikipedia.org")
    d = resp.json()
    if d.get("type") != "standard":  # disambiguation, no-extract...
        return None
    page = ((d.get("content_urls") or {}).get("desktop") or {}).get("page") or f"{base}/wiki/{quote(d['title'])}"
    return Person(
        lang=lang,
        title=d["title"],
        url=page,
        description=d.get("description") or "",
        extract=d.get("extract") or "",
        qid=d.get("wikibase_item"),
        image_src=((d.get("thumbnail") or {}).get("source") or "").split("?")[0] or None,
        image_original=((d.get("originalimage") or {}).get("source") or "").split("?")[0] or None,
    )


def wikipedia_search(http: Http, name: str) -> list[str]:
    resp = http.get(
        f"{WIKIPEDIA}/w/api.php", action="query", list="search", srsearch=name, srlimit=8, srnamespace=0, format="json"
    )
    refused(resp, "fr.wikipedia.org")
    return [r["title"] for r in resp.json().get("query", {}).get("search", [])]


def wikipedia_intro(http: Http, title: str, limit: int = 1400, lang: str = "fr") -> str | None:
    """The article's lead section as plain text, cut at a paragraph end."""
    resp = http.get(
        f"https://{lang}.wikipedia.org/w/api.php", action="query", prop="extracts", exintro=1, explaintext=1, redirects=1,
        titles=title, format="json",
    )  # fmt: skip
    refused(resp, f"{lang}.wikipedia.org")
    pages = resp.json().get("query", {}).get("pages", {})
    text = next(iter(pages.values()), {}).get("extract") or ""
    out = ""
    for para in (p.strip() for p in text.split("\n") if p.strip()):
        if out and len(out) + len(para) > limit:
            break
        out += ("\n\n" if out else "") + para
    return out or None


# ------------------------------------------------------------------ Wikidata
def sparql(http: Http, query: str) -> list[dict]:
    resp = http.get(SPARQL, query=query, format="json")
    if resp.status_code != 200:
        raise SourceError(f"query.wikidata.org: HTTP {resp.status_code}")
    return resp.json()["results"]["bindings"]


def value(binding: dict, name: str) -> str:
    return binding.get(name, {}).get("value", "")


def iso_date(time_value: str, precision: str) -> str | None:
    """'+1960-03-02T00:00:00Z' with its Wikidata precision (11 day, 10 month, 9 year or coarser) -> '1960-03-02'."""
    m = re.match(r"(-?\d{4,})-(\d\d)-(\d\d)", time_value)
    if not m or m[1].startswith("-"):
        return None
    year, month, day = m.groups()
    p = int(precision or 9)
    return f"{year}-{month}-{day}" if p >= 11 else f"{year}-{month}" if p == 10 else year


def wikidata_person(http: Http, qid: str) -> dict:
    if not re.fullmatch(r"Q\d+", qid):
        raise ValueError(qid)
    rows = sparql(
        http,
        f"""SELECT ?human ?birth ?birthPrecision ?death ?deathPrecision ?country ?countryFr ?site WHERE {{
  BIND(wd:{qid} AS ?p)
  OPTIONAL {{ ?p wdt:P31 ?h FILTER(?h = wd:Q5) BIND(true AS ?human) }}
  OPTIONAL {{ ?p p:P569/psv:P569 [ wikibase:timeValue ?birth ; wikibase:timePrecision ?birthPrecision ] }}
  OPTIONAL {{ ?p p:P570/psv:P570 [ wikibase:timeValue ?death ; wikibase:timePrecision ?deathPrecision ] }}
  OPTIONAL {{ ?p wdt:P27 ?country . OPTIONAL {{ ?country rdfs:label ?countryFr FILTER(LANG(?countryFr) = "fr") }} }}
  OPTIONAL {{ ?p wdt:P856 ?site }}
}} LIMIT 5""",
    )
    first = rows[0] if rows else {}
    return {
        "human": any(value(r, "human") == "true" for r in rows),
        "birth": iso_date(value(first, "birth"), value(first, "birthPrecision")),
        "death": iso_date(value(first, "death"), value(first, "deathPrecision")),
        "nationality": next((value(r, "countryFr") for r in rows if value(r, "countryFr")), None),
        "website": value(first, "site") or None,
    }


def wikidata_works(http: Http, qid: str) -> list[dict]:
    """Books of the author (property P50) with series (P179) and volume number (P1545); editions and series items dropped."""
    if not re.fullmatch(r"Q\d+", qid):
        raise ValueError(qid)
    rows = sparql(
        http,
        f"""SELECT ?work (SAMPLE(?fr) AS ?titleFr) (SAMPLE(?en) AS ?titleEn) (MIN(?y) AS ?year) ?series
  (SAMPLE(?sfr) AS ?seriesFr) (SAMPLE(?sen) AS ?seriesEn) (MIN(?o) AS ?ord) (GROUP_CONCAT(DISTINCT STR(?t); separator=",") AS ?types)
WHERE {{
  ?work wdt:P50 wd:{qid} .
  OPTIONAL {{ ?work rdfs:label ?fr FILTER(LANG(?fr) = "fr") }}
  OPTIONAL {{ ?work rdfs:label ?en FILTER(LANG(?en) = "en") }}
  OPTIONAL {{ ?work wdt:P577 ?d . BIND(YEAR(?d) AS ?y) }}
  OPTIONAL {{ ?work wdt:P31 ?t }}
  OPTIONAL {{
    ?work p:P179 ?st . ?st ps:P179 ?series .
    OPTIONAL {{ ?st pq:P1545 ?o }}
    OPTIONAL {{ ?series rdfs:label ?sfr FILTER(LANG(?sfr) = "fr") }}
    OPTIONAL {{ ?series rdfs:label ?sen FILTER(LANG(?sen) = "en") }}
  }}
}}
GROUP BY ?work ?series""",
    )
    return merge_works(parse_wikidata_works(rows))


def parse_wikidata_works(rows: list[dict]) -> list[dict]:
    works: dict[str, dict] = {}
    for r in rows:
        qid = value(r, "work").rsplit("/", 1)[-1]
        types = {t.rsplit("/", 1)[-1] for t in value(r, "types").split(",") if t}
        fr, en = value(r, "titleFr"), value(r, "titleEn")
        year = int(value(r, "year")) if value(r, "year").isdigit() else None
        if types & (SERIES_TYPES | EDITION_TYPES) or not (fr or en):
            continue
        if not (year or value(r, "series") or fr):  # unlabelled short fiction and the like
            continue
        series = value(r, "seriesFr") or value(r, "seriesEn")
        ordinal = value(r, "ord")
        entry = {
            "title": fr or en,
            "title_alt": en if fr and en and fold(en) != fold(fr) else None,
            "year": year,
            "series": None if re.fullmatch(r"Q\d+", series) else series or None,
            "series_index": volume_number(ordinal) if ordinal.replace(".", "", 1).isdigit() else None,
            "source": "wikidata",
            "source_url": f"https://www.wikidata.org/wiki/{qid}",
        }
        known = works.get(qid)
        if known is None or (entry["series"] and not known["series"]):
            works[qid] = entry
    return list(works.values())


def merge_works(works: list[dict]) -> list[dict]:
    """One entry per book: items sharing a (folded) title, French or original, are the same book."""
    out: list[dict] = []
    index: dict[str, dict] = {}
    for w in works:
        keys = {fold(w["title"]), fold(w["title_alt"] or "")} - {""}
        twin = next((index[k] for k in keys if k in index), None)
        if twin is None:
            out.append(w)
            twin = w
        else:  # keep the richer entry, fill the gaps from the other
            for field_name in ("year", "series", "series_index", "title_alt"):
                if twin.get(field_name) is None and w.get(field_name) is not None:
                    twin[field_name] = w[field_name]
            if twin["year"] and w["year"]:
                twin["year"] = min(twin["year"], w["year"])
        for k in keys | {fold(twin["title"]), fold(twin["title_alt"] or "")} - {""}:
            index[k] = twin
    return out


# ------------------------------------------------------------------ Open Library (fallback bibliography)
NOISY_TITLE = re.compile(
    r"bundle|\bpts?\.?\s*\d|\bbd\.|\bpart\b|omnibus|trilogy|collection|short story|edition\)| / |, tome", re.IGNORECASE
)


def openlibrary_works(http: Http, name: str) -> list[dict]:
    """Sole-author works of the name; anthologies, bundles and foreign editions are left out."""
    resp = http.get(
        "https://openlibrary.org/search.json", author=name, fields="key,title,first_publish_year,author_name",
        limit=100, sort="old",
    )  # fmt: skip
    if resp.status_code != 200:
        return []
    works = []
    for d in resp.json().get("docs", []):
        names = d.get("author_name") or []
        if len(names) > 2 or not any(same_person(n, name) for n in names) or NOISY_TITLE.search(d["title"]):
            continue
        works.append(
            {
                "title": d["title"], "title_alt": None, "year": d.get("first_publish_year"), "series": None,
                "series_index": None, "source": "openlibrary", "source_url": f"https://openlibrary.org{d['key']}",
            }
        )  # fmt: skip
    return merge_works(works)


# ------------------------------------------------------------------ Wikimedia Commons (free portraits only)
def commons_image(http: Http, person: Person) -> dict | None:
    """The page's image when it lives on Commons under a free licence: {url, page, credit, license}."""
    if not (person.image_original and person.image_src and "/wikipedia/commons/" in person.image_original):
        return None  # a local Wikipedia upload may be non-free
    filename = unquote(urlparse(person.image_original).path.rsplit("/", 1)[-1])
    resp = http.get(
        "https://commons.wikimedia.org/w/api.php", action="query", titles=f"File:{filename}", prop="imageinfo",
        iiprop="extmetadata", format="json",
    )  # fmt: skip
    refused(resp, "commons.wikimedia.org")
    infos = next(iter(resp.json().get("query", {}).get("pages", {}).values()), {}).get("imageinfo") or []
    meta = infos[0].get("extmetadata", {}) if infos else {}
    licence = meta.get("LicenseShortName", {}).get("value", "")
    if not FREE_LICENSE.match(licence) or meta.get("NonFree", {}).get("value", "").lower() == "true":
        return None
    artist = strip_tags(meta.get("Artist", {}).get("value", ""))
    credit = " - ".join(x for x in (artist, licence) if x)
    return {
        "url": person.image_src,
        "page": f"https://commons.wikimedia.org/wiki/File:{quote(filename)}",
        "credit": f"{credit} (Wikimedia Commons)",
        "license": licence,
    }


def cache_image(http: Http, url: str, folder: Path, key: str) -> str | None:
    """Download the portrait under the data dir (never committed); returns the file name."""
    resp = http.get(url)
    ctype = resp.headers.get("content-type", "")
    if resp.status_code != 200 or not ctype.startswith("image/") or len(resp.content) > 5_000_000:
        return None
    ext = {"image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}.get(ctype.split(";")[0], ".jpg")
    folder.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha1(key.encode()).hexdigest()[:16] + ext
    (folder / name).write_bytes(resp.content)
    return name


# ------------------------------------------------------------------ choosing the right person
def count_hits(owned_titles: list[str], texts: list[str]) -> int:
    """How many of our books (title of 5+ letters) turn up in these texts: the cross-check for namesakes."""
    hay = " ".join(fold(t) for t in texts)
    return sum(1 for t in {fold(x) for x in owned_titles} if len(t) >= 5 and f" {t} " in f" {hay} ")


def find_person(
    http: Http, name: str, owned_titles: list[str], title: str | None = None, lang: str = "fr", manual: bool = False
) -> tuple[Person | None, str]:  # fmt: skip
    """The Wikipedia page of this author, or None; the note says how it was decided.

    The page title must read like the name ('Peter F. Hamilton' is not 'Laurell K. Hamilton'). A page is accepted when
    its description names a writing or scientific occupation, or when some of our books are named in it or in the
    author's Wikidata works. Namesakes are ranked by how many of our books they account for.
    """
    wanted = search_name(name)
    candidates: list[Person] = []
    seen: set[str] = set()

    def consider(page: str) -> None:
        if page in seen or len(candidates) >= MAX_CANDIDATES:
            return
        seen.add(page)
        person = wikipedia_summary(http, page, lang)
        if (
            person
            and person.title not in {c.title for c in candidates}
            and (title or name_matches(person.title, wanted))
        ):
            person.hits = count_hits(owned_titles, [person.extract, person.description])
            candidates.append(person)

    def plausible(p: Person) -> bool:
        return manual or bool(PERSON_WORDS.search(p.description) or p.hits)  # a page named by hand is not second-guessed

    if title:
        consider(title)
    else:
        consider(wanted)
        if not any(plausible(c) for c in candidates):
            for page in wikipedia_search(http, wanted):
                if name_matches(page, wanted):
                    consider(page)
    pool = [c for c in candidates if plausible(c)]
    if len(pool) > 1:  # namesakes: our books decide
        for c in pool:
            if c.qid and c.works is None:
                c.works = wikidata_works(http, c.qid)
                c.hits = count_hits(
                    owned_titles, [c.extract, *(w["title"] for w in c.works)] + [w["title_alt"] or "" for w in c.works]
                )
    ranked = sorted(pool, key=lambda c: (-c.hits, not PERSON_WORDS.search(c.description)))
    for person in ranked:
        if person.qid:
            person.facts = wikidata_person(http, person.qid)
            if not person.facts["human"] and not manual:
                continue
        note = f"{person.hits} de vos titres reconnus" if person.hits else "même nom et profession d'auteur"
        if manual:
            note = "page indiquée à la main"
        if len(pool) > 1:
            note += f" ; homonymes écartés : {', '.join(c.title for c in pool if c is not person)}"
        return person, note
    return None, "aucune page ne correspond"


# ------------------------------------------------------------------ storage
def get_profile(db: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    db.row_factory = sqlite3.Row
    return db.execute("SELECT * FROM author_profiles WHERE author_key = ?", (key,)).fetchone()


def refresh(
    db: sqlite3.Connection, http: Http, key: str, name: str, owned_titles: list[str], images: Path,
    title: str | None = None,
) -> str:  # fmt: skip
    """Look the author up and store what is found: 'found', 'none' or 'skipped'. Raises SourceError when offline.

    A hand-edited biography stays as it is; 'no_bio' authors are not searched; a stored match is reused unless `title`
    names another Wikipedia page.
    """
    old = get_profile(db, key)
    if old and old["no_bio"] and not old["wikidata_id"] and not title:
        return "skipped"
    stored = old["wikipedia_url"] if old and old["status"] == "found" else None
    manual = bool(title) or bool(old and (old["match_note"] or "").startswith("page indiquée"))
    ref = title or stored
    lang, page = french_page(http, *parse_page(ref)) if ref else ("fr", None)
    person, note = find_person(http, name, owned_titles, page, lang, manual)
    if title and person is None:
        raise PageNotFound(f"page « {title} » introuvable")
    if person is None:
        db.execute(
            "INSERT INTO author_profiles(author_key, name, status, match_note, fetched_at) VALUES (?, ?, 'none', ?, ?)"
            " ON CONFLICT(author_key) DO UPDATE SET status = 'none', match_note = excluded.match_note, fetched_at = excluded.fetched_at",
            (key, name, note, now()),
        )
        db.commit()
        return "none"

    facts = person.facts or (wikidata_person(http, person.qid) if person.qid else {})
    skip_bio = bool(old and (old["edited"] or old["no_bio"]))
    bio = None if skip_bio else (wikipedia_intro(http, person.title, lang=person.lang) or person.extract or None)
    image = commons_image(http, person)
    image_file = cache_image(http, image["url"], images, key) if image else None
    works = person.works if person.works is not None else (wikidata_works(http, person.qid) if person.qid else [])
    if len(works) < MIN_WORKS_FROM_WIKIDATA:
        works = merge_works(works + openlibrary_works(http, search_name(name)))

    fields = {
        "name": name, "status": "found", "wikipedia_title": person.title, "wikipedia_url": person.url,
        "wikidata_id": person.qid, "website": facts.get("website"), "birth": facts.get("birth"),
        "death": facts.get("death"), "nationality": facts.get("nationality"), "match_note": note,
        "image_url": image["url"] if image else None, "image_file": image_file,
        "image_page": image["page"] if image else None, "image_credit": image["credit"] if image else None,
        "image_license": image["license"] if image else None, "fetched_at": now(),
    }  # fmt: skip
    if not skip_bio:
        fields |= {"bio": bio, "bio_source": person.url if bio else None, "bio_license": LICENSE_BIO if bio else None}
    cols = ["author_key", *fields]
    updates = ", ".join(f"{c} = excluded.{c}" for c in fields)
    db.execute(
        f"INSERT INTO author_profiles({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
        f" ON CONFLICT(author_key) DO UPDATE SET {updates}",
        [key, *fields.values()],
    )
    db.execute("DELETE FROM author_works WHERE author_key = ?", (key,))
    db.executemany(
        "INSERT INTO author_works(author_key, title, title_alt, year, series, series_index, source, source_url)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (key, w["title"], w["title_alt"], w["year"], w["series"], w["series_index"], w["source"], w["source_url"])
            for w in works
        ],
    )
    db.commit()
    return "found"


def save_bio(db: sqlite3.Connection, key: str, name: str, text: str) -> None:
    """A biography written by hand ('Modifier'); an empty text drops it so that the next refresh fetches one again."""
    text = text.strip()
    db.execute("INSERT OR IGNORE INTO author_profiles(author_key, name, status) VALUES (?, ?, 'found')", (key, name))
    if text:
        db.execute(
            "UPDATE author_profiles SET bio = ?, bio_source = NULL, bio_license = NULL, edited = 1 WHERE author_key = ?",
            (text, key),
        )
    else:
        db.execute(
            "UPDATE author_profiles SET bio = NULL, bio_source = NULL, bio_license = NULL, edited = 0 WHERE author_key = ?",
            (key,),
        )
    db.commit()


def set_no_bio(db: sqlite3.Connection, key: str, name: str, flag: bool) -> None:
    db.execute("INSERT OR IGNORE INTO author_profiles(author_key, name, status) VALUES (?, ?, 'found')", (key, name))
    db.execute("UPDATE author_profiles SET no_bio = ? WHERE author_key = ?", (int(flag), key))
    db.commit()


# ------------------------------------------------------------------ batch
def run_batch(data: Path, limit: int, http: Http | None = None, on_progress=None) -> dict:
    """Authors with the most books and no profile yet, one after the other (a re-run continues where it stopped)."""
    http = http or Http()
    man = sqlite3.connect(data / "manifest.db", timeout=60)
    man.executescript(SCHEMA)
    lib = sqlite3.connect(data / "library.db")
    done = {
        r[0] for r in man.execute("SELECT author_key FROM author_profiles WHERE fetched_at IS NOT NULL OR no_bio = 1")
    }
    rows = lib.execute(
        "SELECT author_key, author, count(*) n FROM works WHERE author_key IS NOT NULL AND author_key != ''"
        " GROUP BY author_key ORDER BY n DESC, author_key"
    ).fetchall()
    counts = {"found": 0, "none": 0, "skipped": 0, "failed": 0}
    todo = [r for r in rows if r[0] not in done][:limit]
    for i, (key, name, _) in enumerate(todo, 1):
        titles = [t for (t,) in lib.execute("SELECT title FROM works WHERE author_key = ?", (key,))]
        try:
            counts[refresh(man, http, key, name, titles, data / "author_images")] += 1
        except SourceError:
            counts["failed"] += 1  # offline or throttled: not recorded, the next run tries again
        if on_progress:
            on_progress(i, len(todo), counts)
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()
    start = time.monotonic()

    def show(i: int, n: int, counts: dict) -> None:
        print(f"[{i}/{n}] {counts} {(time.monotonic() - start) / i:.1f}s/author", flush=True)

    print(run_batch(args.data, args.limit, on_progress=show))
    return 0


if __name__ == "__main__":
    sys.exit(main())
