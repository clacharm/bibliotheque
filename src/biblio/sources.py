"""Clients for public bibliographic APIs (Open Library, BnF, Crossref, arXiv, Google Books).

Every client returns `Candidate`s and never raises on "no result"; network/HTTP
problems raise `SourceError` so callers can tell "unknown book" from "try again later".
Requests are throttled per host to respect each service's usage policy.
"""

import functools
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlparse
from xml.etree import ElementTree

import httpx


def _user_agent() -> str:
    """Wikimedia (Wikipedia, Wikidata, Commons) refuses, with a 403, clients that do not say how to reach their author:
    name/version, then a contact address (here the project page), as their User-Agent policy asks."""
    from biblio import __version__

    return f"BibliothequePerso/{__version__} (https://github.com/clacharm/bibliotheque; personal library tool) httpx"


USER_AGENT = _user_agent()

# Minimum seconds between two requests to the same host.
MIN_INTERVAL = {
    "openlibrary.org": 1.0,
    "catalogue.bnf.fr": 1.0,
    "api.crossref.org": 0.5,
    "export.arxiv.org": 3.0,  # arXiv API terms: one request every 3 seconds
    "www.googleapis.com": 1.0,
    "api.archives-ouvertes.fr": 1.0,
    "api.openalex.org": 0.5,
    "comicvine.gamespot.com": 3.0,  # free keys allow about 200 requests per hour
    "graphql.anilist.co": 1.0,
    "fr.wikipedia.org": 1.0,  # Wikimedia asks for a descriptive User-Agent and a gentle request rate
    "www.wikidata.org": 1.0,
    "query.wikidata.org": 2.0,  # SPARQL endpoint: heavy queries, one at a time
    "commons.wikimedia.org": 1.0,
    "upload.wikimedia.org": 1.0,
}

NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
    "srw": "http://www.loc.gov/zing/srw/",
    "dc": "http://purl.org/dc/elements/1.1/",
}


class SourceError(Exception):
    """A source could not be queried (network, quota, server error)."""


@dataclass
class Candidate:
    source: str
    kind: str  # book | article
    title: str
    authors: list[str] = field(default_factory=list)
    year: int | None = None
    publisher: str | None = None
    isbn: str | None = None
    language: str | None = None
    summary: str | None = None
    subjects: list[str] = field(default_factory=list)
    doi: str | None = None
    arxiv_id: str | None = None
    url: str | None = None
    pdf_url: str | None = None  # only set when the PDF is openly available
    confidence: float = 0.0


class Http:
    """Throttled GET with a couple of retries on 429/5xx."""

    def __init__(
        self,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.client = httpx.Client(
            timeout=25, follow_redirects=True, headers={"User-Agent": USER_AGENT}, transport=transport
        )
        self._sleep, self._clock = sleep, clock
        self._last: dict[str, float] = {}

    def get(self, url: str, **params: str | int) -> httpx.Response:
        return self._send("GET", url, params=params or None)

    def post_json(self, url: str, payload: dict) -> httpx.Response:
        return self._send("POST", url, json=payload)

    def _send(self, method: str, url: str, **kwargs) -> httpx.Response:
        host = urlparse(url).hostname or ""
        for attempt in range(3):
            wait = MIN_INTERVAL.get(host, 1.0) - (self._clock() - self._last.get(host, -1e9))
            if wait > 0:
                self._sleep(wait)
            self._last[host] = self._clock()
            try:
                resp = self.client.request(method, url, **kwargs)
            except httpx.HTTPError as exc:
                if attempt == 2:
                    raise SourceError(f"{host}: {exc}") from exc
                self._sleep(2 * (attempt + 1))
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt == 2:
                    raise SourceError(f"{host}: HTTP {resp.status_code}")
                self._sleep(5 * (attempt + 1))
                continue
            return resp
        raise SourceError(f"{host}: unreachable")  # pragma: no cover


def answered(resp: httpx.Response) -> bool:
    """True when the source answered; False when it says it has nothing (404). Any other answer (refused key, access
    denied, bad request) is the source failing, never an empty result: it raises, so that nothing is recorded as 'none'."""
    if resp.status_code == 200:
        return True
    if resp.status_code == 404:
        return False
    raise SourceError(f"{resp.request.url.host}: HTTP {resp.status_code}")


def year_of(text: str | None) -> int | None:
    m = re.search(r"\b(1[5-9]\d{2}|20\d{2})\b", text or "")
    return int(m.group(1)) if m else None


def text_of(node: ElementTree.Element | None) -> str | None:
    return " ".join(node.text.split()) if node is not None and node.text else None


# ------------------------------------------------------------------ Open Library
def openlibrary_isbn(http: Http, isbn: str) -> list[Candidate]:
    resp = http.get("https://openlibrary.org/api/books", bibkeys=f"ISBN:{isbn}", format="json", jscmd="data")
    data = resp.json().get(f"ISBN:{isbn}") if resp.status_code == 200 else None
    if not data or not data.get("title"):  # Open Library sometimes knows an ISBN without a title
        return []
    title = data["title"] + (f" : {data['subtitle']}" if data.get("subtitle") else "")
    return [
        Candidate(
            source="openlibrary",
            kind="book",
            title=title,
            authors=[a["name"] for a in data.get("authors", []) if a.get("name")],
            year=year_of(data.get("publish_date")),
            publisher=(data.get("publishers") or [{}])[0].get("name"),
            isbn=isbn,
            subjects=[s["name"] for s in data.get("subjects", [])][:12],
            url=data.get("url"),
        )
    ]


def openlibrary_search(http: Http, title: str, author: str | None) -> list[Candidate]:
    params: dict[str, str | int] = {
        "title": title,
        "limit": 3,
        "fields": "title,author_name,first_publish_year,isbn,subject,language,publisher,key",
    }
    if author:
        params["author"] = author
    resp = http.get("https://openlibrary.org/search.json", **params)
    docs = resp.json().get("docs", []) if resp.status_code == 200 else []
    return [
        Candidate(
            source="openlibrary",
            kind="book",
            title=d.get("title", ""),
            authors=d.get("author_name", [])[:4],
            year=d.get("first_publish_year"),
            publisher=(d.get("publisher") or [None])[0],
            isbn=next((i for i in d.get("isbn", []) if len(i) == 13), None),
            language=(d.get("language") or [None])[0],
            subjects=d.get("subject", [])[:12],
            url=f"https://openlibrary.org{d['key']}" if d.get("key") else None,
        )
        for d in docs
        if d.get("title")
    ]


# ------------------------------------------------------------------ BnF (Dublin Core over SRU)
def clean_bnf_name(raw: str) -> str:
    """'Nevill, Adam L. G. (1969-....). Auteur du texte' -> 'Nevill, Adam L. G.'"""
    name = re.sub(
        r"\.\s*(Auteur|Traducteur|Illustrateur|Directeur|Editeur|Éditeur|Préfacier|Adaptateur|Postfacier)\b.*$", "", raw
    )
    return re.sub(r"\s*\(.*?\)\s*\.?$", "", name).strip()


def dc_values(rec: ElementTree.Element, tag: str) -> list[str]:
    return [t for e in rec.iter(f"{{{NS['dc']}}}{tag}") if (t := text_of(e))]


def _bnf(http: Http, query: str) -> list[Candidate]:
    resp = http.get(
        "https://catalogue.bnf.fr/api/SRU",
        version="1.2",
        operation="searchRetrieve",
        query=query,
        recordSchema="dublincore",
        maximumRecords=3,
    )
    if not answered(resp):
        return []
    try:
        root = ElementTree.fromstring(resp.content)
    except ElementTree.ParseError:
        return []
    out = []
    for rec in root.iter("{http://www.loc.gov/zing/srw/}recordData"):
        dc = functools.partial(dc_values, rec)
        titles = dc("title")
        if not titles:
            continue
        ids = " ".join(dc("identifier"))
        isbn = re.search(r"\b(97[89]\d{10}|\d{9}[\dX])\b", ids.replace("-", ""))
        out.append(
            Candidate(
                source="bnf",
                kind="book",
                title=titles[0].split(" / ")[0],
                authors=[clean_bnf_name(a) for a in dc("creator")][:4],
                year=year_of(" ".join(dc("date"))),
                publisher=(dc("publisher") or [None])[0],
                isbn=isbn.group(1) if isbn else None,
                language=(dc("language") or [None])[0],
                subjects=dc("subject")[:12],
                url=next((i for i in dc("identifier") if i.startswith("http")), None),
            )
        )
    return out


def bnf_isbn(http: Http, isbn: str) -> list[Candidate]:
    return _bnf(http, f'bib.isbn all "{isbn}"')


def bnf_search(http: Http, title: str, author: str | None) -> list[Candidate]:
    clean = title.replace('"', " ")
    query = f'bib.title all "{clean}"' + (f' and bib.author all "{author.replace(chr(34), " ")}"' if author else "")
    return _bnf(http, query)


# ------------------------------------------------------------------ Google Books (needs an API key)
def google_books(http: Http, key: str, isbn: str | None, title: str, author: str | None) -> list[Candidate]:
    q = f"isbn:{isbn}" if isbn else f'intitle:"{title}"' + (f'+inauthor:"{author}"' if author else "")
    resp = http.get("https://www.googleapis.com/books/v1/volumes", q=q, maxResults=3, key=key)
    if resp.status_code == 429:
        raise SourceError("google books: quota")
    if not answered(resp):
        return []
    out = []
    for item in resp.json().get("items", []):
        v = item.get("volumeInfo", {})
        ids = {i["type"]: i["identifier"] for i in v.get("industryIdentifiers", [])}
        out.append(
            Candidate(
                source="googlebooks",
                kind="book",
                title=v.get("title", "") + (f" : {v['subtitle']}" if v.get("subtitle") else ""),
                authors=v.get("authors", [])[:4],
                year=year_of(v.get("publishedDate")),
                publisher=v.get("publisher"),
                isbn=ids.get("ISBN_13") or ids.get("ISBN_10"),
                language=v.get("language"),
                summary=v.get("description"),
                subjects=v.get("categories", [])[:12],
                url=v.get("infoLink"),
            )
        )
    return [c for c in out if c.title]


# ------------------------------------------------------------------ Crossref (articles, chapters)
def _crossref_item(it: dict) -> Candidate:
    authors = [" ".join(filter(None, [a.get("given"), a.get("family")])) for a in it.get("author", [])][:6]
    abstract = re.sub(r"<[^>]+>", " ", it.get("abstract", "") or "")
    return Candidate(
        source="crossref",
        kind="article",
        title=(it.get("title") or [""])[0],
        authors=[a for a in authors if a],
        year=((it.get("issued", {}).get("date-parts") or [[None]])[0] or [None])[0],
        publisher=(it.get("container-title") or [None])[0] or it.get("publisher"),
        language=it.get("language"),
        summary=" ".join(abstract.split()) or None,
        subjects=it.get("subject", [])[:12],
        doi=it.get("DOI"),
        url=it.get("URL"),
    )


def crossref_doi(http: Http, doi: str) -> list[Candidate]:
    resp = http.get(f"https://api.crossref.org/works/{doi}")
    if not answered(resp):
        return []
    return [c for c in [_crossref_item(resp.json().get("message", {}))] if c.title]


def crossref_search(http: Http, title: str, author: str | None, limit: int = 3) -> list[Candidate]:
    params: dict[str, str | int] = {"query.bibliographic": title, "rows": limit}
    if author:
        params["query.author"] = author
    resp = http.get("https://api.crossref.org/works", **params)
    if not answered(resp):
        return []
    return [c for c in map(_crossref_item, resp.json().get("message", {}).get("items", [])) if c.title]


# ------------------------------------------------------------------ arXiv
def parse_arxiv(content: bytes) -> list[Candidate]:
    try:
        root = ElementTree.fromstring(content)
    except ElementTree.ParseError:
        return []
    out = []
    for e in root.findall("atom:entry", NS):
        raw_id = text_of(e.find("atom:id", NS)) or ""
        arxiv_id = re.sub(r"v\d+$", "", raw_id.split("/abs/")[-1])
        title = text_of(e.find("atom:title", NS))
        if not title or "/abs/" not in raw_id:
            continue
        out.append(
            Candidate(
                source="arxiv",
                kind="article",
                title=title,
                authors=[text_of(a.find("atom:name", NS)) or "" for a in e.findall("atom:author", NS)][:8],
                year=year_of(text_of(e.find("atom:published", NS))),
                publisher="arXiv",
                summary=text_of(e.find("atom:summary", NS)),
                subjects=[c.get("term", "") for c in e.findall("atom:category", NS)][:8],
                doi=text_of(e.find("arxiv:doi", NS)),
                arxiv_id=arxiv_id,
                url=f"https://arxiv.org/abs/{arxiv_id}",
                pdf_url=arxiv_pdf_url(arxiv_id),
            )
        )
    return out


def arxiv_id_lookup(http: Http, arxiv_id: str) -> list[Candidate]:
    resp = http.get("https://export.arxiv.org/api/query", id_list=arxiv_id, max_results=1)
    return parse_arxiv(resp.content) if resp.status_code == 200 else []


def arxiv_search(http: Http, query: str, limit: int = 8) -> list[Candidate]:
    """Exact phrase first (finds a known title), then all the words anywhere."""
    words = re.findall(r"\w+", query)[:10]
    if not words:
        return []
    attempts = [f'all:"{" ".join(words)}"']
    if len(words) > 1:
        attempts.append(" AND ".join(f"all:{w}" for w in words if len(w) > 2))
    for search in attempts:
        resp = http.get("https://export.arxiv.org/api/query", search_query=search, max_results=limit)
        found = parse_arxiv(resp.content) if resp.status_code == 200 else []
        if found:
            return found
    return []


def arxiv_title_search(http: Http, title: str) -> list[Candidate]:
    words = re.findall(r"\w+", title)[:10]
    if len(words) < 3:
        return []
    resp = http.get("https://export.arxiv.org/api/query", search_query=f'ti:"{" ".join(words)}"', max_results=3)
    return parse_arxiv(resp.content) if resp.status_code == 200 else []


def arxiv_pdf_url(arxiv_id: str) -> str:
    return f"https://arxiv.org/pdf/{arxiv_id}"


# ------------------------------------------------------------------ HAL (French open archive, no key)
def hal_search(http: Http, query: str, limit: int = 8) -> list[Candidate]:
    words = re.findall(r"\w+", query)[:10]
    for q in [f'"{" ".join(words)}"', " ".join(words)] if len(words) > 1 else [" ".join(words)]:
        found = _hal(http, q, limit)
        if found:
            return found
    return []


def _hal(http: Http, query: str, limit: int) -> list[Candidate]:
    resp = http.get(
        "https://api.archives-ouvertes.fr/search/",
        q=query,
        rows=limit,
        wt="json",
        fl="title_s,authFullName_s,producedDateY_i,uri_s,fileMain_s,abstract_s,doiId_s,language_s,keyword_s,journalTitle_s",
    )
    if not answered(resp):
        return []
    out = []
    for d in resp.json().get("response", {}).get("docs", []):
        if not d.get("title_s"):
            continue
        out.append(
            Candidate(
                source="hal",
                kind="article",
                title=d["title_s"][0],
                authors=d.get("authFullName_s", [])[:6],
                year=d.get("producedDateY_i"),
                publisher=(d.get("journalTitle_s") or ["HAL"])[0]
                if isinstance(d.get("journalTitle_s"), list)
                else "HAL",
                language=(d.get("language_s") or [None])[0],
                summary=(d.get("abstract_s") or [None])[0],
                subjects=d.get("keyword_s", [])[:12],
                doi=d.get("doiId_s"),
                url=d.get("uri_s"),
                pdf_url=d.get("fileMain_s"),
            )
        )
    return out


# ------------------------------------------------------------------ OpenAlex (optional: needs a free API key)
def openalex_search(http: Http, key: str, query: str, limit: int = 8) -> list[Candidate]:
    resp = http.get(
        "https://api.openalex.org/works",
        search=query,
        **{"per-page": limit, "api_key": key},
        select="title,publication_year,authorships,doi,open_access,abstract_inverted_index,language,primary_location",
    )
    if not answered(resp):
        return []
    out = []
    for w in resp.json().get("results", []):
        if not w.get("title"):
            continue
        inverted = w.get("abstract_inverted_index") or {}
        words = sorted((pos, word) for word, positions in inverted.items() for pos in positions)
        oa = w.get("open_access") or {}
        out.append(
            Candidate(
                source="openalex",
                kind="article",
                title=w["title"],
                authors=[a["author"]["display_name"] for a in w.get("authorships", [])][:6],
                year=w.get("publication_year"),
                publisher=((w.get("primary_location") or {}).get("source") or {}).get("display_name"),
                language=w.get("language"),
                summary=" ".join(word for _, word in words) or None,
                doi=(w.get("doi") or "").replace("https://doi.org/", "") or None,
                url=w.get("doi"),
                pdf_url=oa.get("oa_url") if oa.get("is_oa") else None,
            )
        )
    return out


# ------------------------------------------------------------------ comics: ComicVine (free key) and AniList (no key)
def strip_html(text: str | None) -> str | None:
    cleaned = " ".join(re.sub(r"<[^>]+>", " ", text or "").split())
    return cleaned or None


def comicvine_search(http: Http, key: str, query: str, limit: int = 5) -> list[Candidate]:
    resp = http.get(
        "https://comicvine.gamespot.com/api/search/",
        api_key=key,
        format="json",
        resources="volume",
        query=query,
        limit=limit,
        field_list="id,name,start_year,publisher,deck,description,site_detail_url",
    )
    data = resp.json() if resp.status_code == 200 else {}
    if data.get("status_code") == 100:
        raise SourceError("comicvine: clé invalide")
    out = []
    for r in data.get("results", []):
        if not r.get("name"):
            continue
        year = r.get("start_year")
        out.append(
            Candidate(
                source="comicvine",
                kind="book",
                title=r["name"],
                year=int(year) if str(year or "").isdigit() else None,
                publisher=(r.get("publisher") or {}).get("name"),
                summary=strip_html(r.get("deck") or r.get("description")),
                url=r.get("site_detail_url"),
            )
        )
    return out


ANILIST_QUERY = (
    "query($q:String,$n:Int){Page(perPage:$n){media(search:$q,type:MANGA){id title{romaji english native}"
    " startDate{year} description(asHtml:false) siteUrl genres staff(perPage:3){edges{node{name{full}}}}}}}"
)


def anilist_search(http: Http, query: str, limit: int = 5) -> list[Candidate]:
    resp = http.post_json("https://graphql.anilist.co", {"query": ANILIST_QUERY, "variables": {"q": query, "n": limit}})
    media = (resp.json().get("data") or {}).get("Page", {}).get("media", []) if resp.status_code == 200 else []
    out = []
    for m in media:
        t = m.get("title") or {}
        title = t.get("english") or t.get("romaji") or t.get("native")
        if not title:
            continue
        out.append(
            Candidate(
                source="anilist",
                kind="book",
                title=title,
                authors=[e["node"]["name"]["full"] for e in (m.get("staff") or {}).get("edges", [])][:3],
                year=(m.get("startDate") or {}).get("year"),
                summary=strip_html(m.get("description")),
                subjects=(m.get("genres") or [])[:8],
                url=m.get("siteUrl"),
            )
        )
    return out
