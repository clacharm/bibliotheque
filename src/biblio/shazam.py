"""Identify a book by reading it: take a few short passages from its body and look them up in full-text indexes.

Open Library ("search inside", Internet Archive scans) and Google Books both search the text of the books. A passage
also turns up in books that quote it, so one passage proves little; the book that comes back for several passages
taken far apart is the one being read.
"""

import html
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from pypdf import PdfReader

from biblio.build_db import normalize
from biblio.enrich import Result
from biblio.identifiers import LocalInfo
from biblio.sources import Candidate, Http, SourceError, year_of

EXCERPTS = 4  # passages looked up per book
WORDS = 8  # words in one passage: long enough to be specific, short enough to survive a line break or a typo
POSITIONS = (0.25, 0.45, 0.65, 0.85)  # where in the book the passages are taken
TEXT_SUFFIXES = (".epub", ".pdf")
SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")
TAGS = re.compile(r"<[^>]+>")
HYPHEN_BREAK = re.compile(r"(\w)-\s*\n\s*(\w)")
CHUNK = 3000  # characters: a book stored in a few huge files is cut into pieces so passages can be spread over it
MIN_PAGES = 8


@dataclass
class Vote:
    candidate: Candidate
    passages: set[int] = field(default_factory=set)


class PdfPages:
    """The pages of a PDF, read only when asked for: a long book is not extracted page by page just to sample it."""

    def __init__(self, path: Path):
        self.reader = PdfReader(str(path))
        self.count = len(self.reader.pages)
        self.cache: dict[int, str] = {}

    def __len__(self) -> int:
        return self.count

    def __getitem__(self, i: int) -> str:
        if i not in self.cache:
            try:
                self.cache[i] = self.reader.pages[i].extract_text() or ""
            except Exception:  # noqa: BLE001 - one damaged page must not stop the others
                self.cache[i] = ""
        return self.cache[i]

    def __iter__(self):
        return (self[i] for i in range(self.count))


def book_pages(path: Path):
    """The text of the book in reading order, one string per page (PDF, read on demand) or section (EPUB). [] when unreadable."""
    suffix = path.suffix.lower()
    try:
        if suffix == ".pdf":
            return PdfPages(path)
        if suffix == ".epub":
            with zipfile.ZipFile(path) as zf:
                names = sorted(n for n in zf.namelist() if n.lower().endswith((".xhtml", ".html", ".htm")))
                return [html.unescape(TAGS.sub(" ", zf.read(n).decode("utf-8", "replace"))) for n in names]
    except Exception:  # noqa: BLE001 - damaged files raise many kinds of errors; an unreadable book gives no passage
        return []
    return []


def passage_from(text: str) -> str | None:
    """A run of WORDS words from the middle of a sentence made of plain words (no numbers, no headings)."""
    text = HYPHEN_BREAK.sub(r"\1\2", text)
    for sentence in SENTENCE_END.split(" ".join(text.split())):
        words = sentence.split()
        if len(words) < WORDS + 4 or len(words) > 45:
            continue
        letters = sum(c.isalpha() or c.isspace() for c in sentence)
        if letters / len(sentence) < 0.93:  # figures, formulas, tables of contents
            continue
        start = (len(words) - WORDS) // 2
        return " ".join(w.strip("«»\"“”()[]") for w in words[start : start + WORDS])
    return None


def passages(pages: list[str]) -> list[str]:
    """Up to EXCERPTS passages taken at different places of the book, skipping the front and back matter."""
    found: list[str] = []
    if len(pages) < MIN_PAGES:  # few big sections: cut the whole text into pieces
        whole = " ".join(list(pages))
        pages = [whole[i : i + CHUNK] for i in range(0, len(whole), CHUNK)]
    n = len(pages)
    if n < MIN_PAGES:
        return found
    for position in POSITIONS[:EXCERPTS]:
        centre = int(n * position)
        for page in range(centre, min(centre + 6, n)):  # the exact page may be an illustration or a blank
            if (p := passage_from(pages[page])) and p not in found:
                found.append(p)
                break
    return found


def open_library_inside(http: Http, passage: str) -> list[Candidate]:
    resp = http.get("https://openlibrary.org/search/inside.json", q=f'"{passage}"', limit=8)
    if resp.status_code != 200:
        return []
    out = []
    for hit in resp.json().get("hits", {}).get("hits", []):
        f = hit.get("fields", {})
        title = (f.get("meta_title") or [""])[0]
        if title:
            out.append(
                Candidate(
                    source="openlibrary",
                    kind="book",
                    title=title,
                    authors=f.get("meta_creator", [])[:3],
                    year=year_of(str((f.get("meta_year") or [""])[0])),
                    publisher=(f.get("meta_publisher") or [None])[0],
                    url="https://archive.org/details/" + hit.get("_id", "").split("|")[0],
                )
            )
    return out


def google_books_inside(http: Http, key: str, passage: str) -> list[Candidate]:
    resp = http.get("https://www.googleapis.com/books/v1/volumes", q=f'"{passage}"', maxResults=8, key=key)
    if resp.status_code == 429:
        raise SourceError("google books: quota")
    if resp.status_code != 200:
        return []
    out = []
    for item in resp.json().get("items", []):
        v = item.get("volumeInfo", {})
        ids = {i["type"]: i["identifier"] for i in v.get("industryIdentifiers", [])}
        if v.get("title"):
            out.append(
                Candidate(
                    source="googlebooks",
                    kind="book",
                    title=v["title"] + (f" : {v['subtitle']}" if v.get("subtitle") else ""),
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
    return out


def tally(found: list[list[Candidate]]) -> list[tuple[Candidate, int]]:
    """The books returned for the passages, best first, with the number of passages each was found for."""
    votes: dict[str, Vote] = {}
    for i, candidates in enumerate(found):
        for c in candidates:
            key = normalize(c.title)
            if not key:
                continue
            vote = votes.setdefault(key, Vote(c))
            vote.passages.add(i)
            if not vote.candidate.isbn and c.isbn:  # keep the richest record seen for the same title
                vote.candidate = c
    ranked = sorted(votes.values(), key=lambda v: (-len(v.passages), v.candidate.year is None))
    return [(v.candidate, len(v.passages)) for v in ranked]


def confidence(votes: int, passages_tried: int) -> float:
    """One passage found is a lead (quotations are everywhere); two are a hint, three or four nearly proof."""
    if votes < 2:
        return 0.3
    return min(0.9, 0.25 * votes) if votes * 2 >= passages_tried else 0.45


def identify(http: Http, path: Path, google_key: str = "") -> Result:
    """Read the book, look its passages up, and propose the book they come from. No proposal if nothing is readable."""
    if path.suffix.lower() not in TEXT_SUFFIXES:
        return Result()
    taken = passages(book_pages(path))
    if not taken:
        return Result()
    found: list[list[Candidate]] = []
    failed = False
    for passage in taken:
        batch: list[Candidate] = []
        for lookup in (
            lambda p: open_library_inside(http, p),
            lambda p: google_books_inside(http, google_key, p) if google_key else [],
        ):
            try:
                batch += lookup(passage)
            except SourceError:
                failed = True
        found.append(batch)
    ranked = tally(found)
    if not ranked:
        return Result(failed=failed, info=LocalInfo(found={"shazam": f"0 extrait sur {len(taken)}"}))
    best, votes = ranked[0]
    best.confidence = confidence(votes, len(taken))
    info = LocalInfo(found={"shazam": f"{votes} extrait(s) sur {len(taken)}"})
    return Result(best=best, alternatives=[c for c, _ in ranked[1:4]], info=info, failed=failed)
