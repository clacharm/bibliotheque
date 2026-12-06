"""OPDS catalogue of the library (Atom feeds), read by e-reader apps: KOReader, Moon+ Reader, Boox, PocketBook...

Pure functions: they read library.db and return the XML of one feed. `base` is the address prefix of the catalogue
(`/opds/<token>`), so every link in a feed stays inside it.
"""

import re
import sqlite3
import unicodedata
from datetime import UTC, datetime
from urllib.parse import quote
from xml.sax.saxutils import escape, quoteattr

from biblio import manual_zip
from biblio.devices import device_filename

PAGE = 50
NAV = "application/atom+xml;profile=opds-catalog;kind=navigation"
ACQ = "application/atom+xml;profile=opds-catalog;kind=acquisition"
MEDIA = {
    ".epub": "application/epub+zip",
    ".pdf": "application/pdf",
    ".mobi": "application/x-mobipocket-ebook",
    ".azw3": "application/x-mobi8-ebook",
    ".cbz": "application/vnd.comicbook+zip",
    ".cbr": "application/vnd.comicbook-rar",
    ".djvu": "image/vnd.djvu",
    ".chm": "application/vnd.ms-htmlhelp",
}
HAS_FILES = "EXISTS (SELECT 1 FROM files f WHERE f.work_id = w.id)"
COLUMNS = "w.id, w.title, w.author, w.category, w.year, w.summary, w.language, w.series, w.series_index"


def fts_query(q: str) -> str:
    terms = re.findall(r"\w+", unicodedata.normalize("NFC", q), flags=re.UNICODE)
    return " ".join(f'"{t}"*' for t in terms)


def now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def link(rel: str, href: str, kind: str = NAV, title: str | None = None) -> str:
    extra = f" title={quoteattr(title)}" if title else ""
    return f'<link rel="{rel}" href={quoteattr(href)} type="{kind}"{extra}/>'


def feed(
    title: str, ident: str, base: str, self_href: str, entries: list[str], kind: str, extra: list[str] = ()
) -> bytes:
    links = [
        link("self", self_href, kind),
        link("start", f"{base}/", NAV, "Accueil"),
        link("search", f"{base}/search?q={{searchTerms}}", ACQ, "Rechercher"),
        *extra,
    ]
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:dc="http://purl.org/dc/terms/" '
        'xmlns:opds="http://opds-spec.org/2010/catalog">\n'
        f"<id>{escape(ident)}</id><title>{escape(title)}</title><updated>{now()}</updated>\n"
        f"<author><name>Bibliothèque de Cédric</name></author>\n"
        + "\n".join(links)
        + "\n"
        + "\n".join(entries)
        + "\n</feed>\n"
    )
    return xml.encode("utf-8")


def nav_entry(title: str, href: str, summary: str, ident: str, kind: str = NAV) -> str:
    return (
        f"<entry><title>{escape(title)}</title><id>{escape(ident)}</id><updated>{now()}</updated>"
        f'<content type="text">{escape(summary)}</content>'
        f'<link rel="subsection" href={quoteattr(href)} type="{kind}"/></entry>'
    )


def served_ext(ext: str) -> str:
    """The format a file is offered in: a manual in sections is sent as one PDF (no reader app opens the archive)."""
    return ".pdf" if ext == manual_zip.EXT else ext


def book_entry(db: sqlite3.Connection, base: str, work: sqlite3.Row) -> str:
    """A book with one acquisition link per format (chapters of a manual are not offered on their own)."""
    files = db.execute(
        "SELECT id, ext, part, size FROM files WHERE work_id = ? ORDER BY part_order, id", (work["id"],)
    ).fetchall()
    whole = [f for f in files if not f["part"]] or files
    links = []
    for f in whole:
        ext = served_ext(f["ext"])
        name = device_filename(work["title"], work["author"], ext, f["part"])
        href = f"{base}/file/{f['id']}/{quote(name)}"
        length = f' length="{f["size"]}"' if ext == f["ext"] else ""  # a converted file's size is not known yet
        links.append(
            f'<link rel="http://opds-spec.org/acquisition" href={quoteattr(href)} '
            f'type="{MEDIA.get(ext, "application/octet-stream")}"{length}/>'
        )
    cover = f"{base}/cover/{work['id']}.jpg"
    links.append(f'<link rel="http://opds-spec.org/image" href={quoteattr(cover)} type="image/jpeg"/>')
    links.append(f'<link rel="http://opds-spec.org/image/thumbnail" href={quoteattr(cover)} type="image/jpeg"/>')
    title = work["title"] + (f" (tome {work['series_index']})" if work["series"] and work["series_index"] else "")
    parts = [
        f"<title>{escape(title)}</title><id>urn:biblio:work:{work['id']}</id><updated>{now()}</updated>",
        f"<author><name>{escape(work['author'] or 'Auteur inconnu')}</name></author>",
    ]
    if work["language"]:
        parts.append(f"<dc:language>{escape(work['language'])}</dc:language>")
    if work["year"]:
        parts.append(f"<dc:issued>{work['year']}</dc:issued>")
    if work["category"]:
        parts.append(
            f"<category term={quoteattr(work['category'])} label={quoteattr(work['category'].split('/')[-1])}/>"
        )
    if work["summary"]:
        parts.append(f'<summary type="text">{escape(work["summary"][:1500])}</summary>')
    return "<entry>" + "".join(parts) + "".join(links) + "</entry>"


def acquisition(
    db: sqlite3.Connection,
    base: str,
    title: str,
    ident: str,
    self_href: str,
    sql: str,
    params: list,
    page: int,
    head: list[str] = (),
) -> bytes:
    """A page of books; `sql` selects COLUMNS from works w and ends with its ORDER BY."""
    rows = db.execute(f"{sql} LIMIT ? OFFSET ?", [*params, PAGE + 1, page * PAGE]).fetchall()
    entries = [*head, *(book_entry(db, base, r) for r in rows[:PAGE])]
    extra = []
    root = self_href.split("&page=")[0].split("?page=")[0]
    sep = "&" if "?" in root else "?"
    if len(rows) > PAGE:
        extra.append(link("next", f"{root}{sep}page={page + 1}", ACQ))
    if page > 0:
        extra.append(link("previous", f"{root}{sep}page={page - 1}" if page > 1 else root, ACQ))
    return feed(title, ident, base, self_href, entries, ACQ, extra)


def root(db: sqlite3.Connection, base: str) -> bytes:
    n = db.execute(f"SELECT count(*) FROM works w WHERE {HAS_FILES}").fetchone()[0]
    entries = [
        nav_entry("Rayons", f"{base}/shelf", f"{n} livres rangés par rayon", "urn:biblio:shelves"),
        nav_entry("Auteurs", f"{base}/authors", "Par ordre alphabétique", "urn:biblio:authors"),
        nav_entry("Séries", f"{base}/series", "Tous les tomes d'une série", "urn:biblio:series"),
        nav_entry("Derniers ajouts", f"{base}/recent", "Les livres ajoutés en dernier", "urn:biblio:recent", ACQ),
    ]
    return feed("Bibliothèque de Cédric", "urn:biblio:root", base, f"{base}/", entries, NAV)


def shelf(db: sqlite3.Connection, base: str, category: str, page: int) -> bytes:
    """Sub-shelves of a shelf (navigation) followed by the books that sit directly on it."""
    prefix = category.strip("/")
    like = f"{prefix}/%" if prefix else "%"
    counts: dict[str, int] = {}
    for cat, n in db.execute(
        f"SELECT w.category, count(*) FROM works w WHERE w.category LIKE ? AND {HAS_FILES} GROUP BY w.category",
        (like,),
    ):
        rest = cat[len(prefix) + 1 :] if prefix else cat
        counts[rest.split("/")[0]] = counts.get(rest.split("/")[0], 0) + n
    head = []
    if page == 0:
        for name, n in sorted(counts.items(), key=lambda kv: kv[0].lower()):
            sub = f"{prefix}/{name}" if prefix else name
            head.append(
                nav_entry(name, f"{base}/shelf?c={quote(sub, safe='')}", f"{n} livres", f"urn:biblio:shelf:{sub}")
            )
    sql = f"SELECT {COLUMNS} FROM works w WHERE w.category = ? AND {HAS_FILES} ORDER BY w.title COLLATE NOCASE"
    href = (
        f"{base}/shelf?c={quote(prefix, safe='')}&page={page}" if page else f"{base}/shelf?c={quote(prefix, safe='')}"
    )
    return acquisition(
        db, base, prefix.split("/")[-1] or "Rayons", f"urn:biblio:shelf:{prefix}", href, sql, [prefix], page, head
    )


def authors(db: sqlite3.Connection, base: str, page: int) -> bytes:
    rows = db.execute(
        f"SELECT a.author_key, min(a.name) AS name, count(DISTINCT a.work_id) AS n FROM work_authors a"
        f" JOIN works w ON w.id = a.work_id WHERE {HAS_FILES} GROUP BY a.author_key"
        f" ORDER BY name COLLATE NOCASE LIMIT ? OFFSET ?",
        (PAGE + 1, page * PAGE),
    ).fetchall()
    entries = [
        nav_entry(
            r["name"],
            f"{base}/author?k={quote(r['author_key'], safe='')}",
            f"{r['n']} livres",
            f"urn:biblio:author:{r['author_key']}",
            ACQ,
        )
        for r in rows[:PAGE]
    ]
    extra = [link("next", f"{base}/authors?page={page + 1}")] if len(rows) > PAGE else []
    if page:
        extra.append(link("previous", f"{base}/authors?page={page - 1}"))
    return feed("Auteurs", "urn:biblio:authors", base, f"{base}/authors?page={page}", entries, NAV, extra)


def author(db: sqlite3.Connection, base: str, key: str, page: int) -> bytes:
    name = db.execute("SELECT min(name) FROM work_authors WHERE author_key = ?", (key,)).fetchone()[0] or key
    sql = (
        f"SELECT {COLUMNS} FROM works w JOIN work_authors a ON a.work_id = w.id"
        f" WHERE a.author_key = ? AND {HAS_FILES}"
        f" ORDER BY w.series IS NULL, w.series COLLATE NOCASE, w.series_index, w.title COLLATE NOCASE"
    )
    href = f"{base}/author?k={quote(key, safe='')}" + (f"&page={page}" if page else "")
    return acquisition(db, base, name, f"urn:biblio:author:{key}", href, sql, [key], page)


def series_list(db: sqlite3.Connection, base: str, page: int) -> bytes:
    rows = db.execute(
        f"SELECT w.series_key, min(w.series) AS name, count(*) AS n FROM works w"
        f" WHERE w.series_key IS NOT NULL AND {HAS_FILES} GROUP BY w.series_key"
        f" ORDER BY name COLLATE NOCASE LIMIT ? OFFSET ?",
        (PAGE + 1, page * PAGE),
    ).fetchall()
    entries = [
        nav_entry(
            r["name"],
            f"{base}/serie?k={quote(r['series_key'], safe='')}",
            f"{r['n']} tomes",
            f"urn:biblio:series:{r['series_key']}",
            ACQ,
        )
        for r in rows[:PAGE]
    ]
    extra = [link("next", f"{base}/series?page={page + 1}")] if len(rows) > PAGE else []
    if page:
        extra.append(link("previous", f"{base}/series?page={page - 1}"))
    return feed("Séries", "urn:biblio:series", base, f"{base}/series?page={page}", entries, NAV, extra)


def one_series(db: sqlite3.Connection, base: str, key: str, page: int) -> bytes:
    name = db.execute("SELECT min(series) FROM works WHERE series_key = ?", (key,)).fetchone()[0] or key
    sql = (
        f"SELECT {COLUMNS} FROM works w WHERE w.series_key = ? AND {HAS_FILES}"
        f" ORDER BY w.series_index IS NULL, w.series_index, w.title COLLATE NOCASE"
    )
    href = f"{base}/serie?k={quote(key, safe='')}" + (f"&page={page}" if page else "")
    return acquisition(db, base, name, f"urn:biblio:series:{key}", href, sql, [key], page)


def recent(db: sqlite3.Connection, base: str, page: int) -> bytes:
    sql = f"SELECT {COLUMNS} FROM works w WHERE {HAS_FILES} ORDER BY w.id DESC"
    return acquisition(
        db,
        base,
        "Derniers ajouts",
        "urn:biblio:recent",
        f"{base}/recent" + (f"?page={page}" if page else ""),
        sql,
        [],
        page,
    )


def search(db: sqlite3.Connection, base: str, q: str, page: int) -> bytes:
    query = fts_query(q)
    href = f"{base}/search?q={quote(q, safe='')}" + (f"&page={page}" if page else "")
    if not query:
        return feed("Recherche", "urn:biblio:search", base, href, [], ACQ)
    sql = (
        f"SELECT {COLUMNS} FROM works w JOIN search s ON s.rowid = w.id WHERE search MATCH ? AND {HAS_FILES}"
        f" ORDER BY rank"
    )
    return acquisition(db, base, f"Recherche : {q}", f"urn:biblio:search:{q}", href, sql, [query], page)


def opensearch(base: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">'
        "<ShortName>Bibliothèque</ShortName><Description>Chercher dans la bibliothèque</Description>"
        f'<Url type="{ACQ}" template={quoteattr(f"{base}/search?q={{searchTerms}}")}/>'
        "</OpenSearchDescription>\n"
    ).encode()
