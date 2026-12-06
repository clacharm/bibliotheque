"""Find the cover of a book on the web (Open Library, Google Books) so it can be put inside the EPUB.

Open Library serves covers by ISBN or by cover number; Google Books gives a link in the record of the volume.
Every image is downloaded and checked (a real picture, large enough, not a blank) before it is offered.
"""

import io
import re
from dataclasses import dataclass

from PIL import Image, ImageStat, UnidentifiedImageError

from biblio.sources import Http, SourceError, answered

MIN_WIDTH, MIN_HEIGHT = 150, 220  # smaller than this is a thumbnail, not a cover
MAX_BYTES = 8_000_000
MAX_CANDIDATES = 6
JPEG_QUALITY = 88
OPEN_LIBRARY_COVERS = "https://covers.openlibrary.org/b"


@dataclass
class Cover:
    source: str
    url: str
    jpeg: bytes
    width: int
    height: int


def as_jpeg(raw: bytes) -> tuple[bytes, int, int] | None:
    """The image re-encoded as JPEG with its size, or None when it is not a usable cover."""
    if not raw or len(raw) > MAX_BYTES:
        return None
    try:
        img = Image.open(io.BytesIO(raw)).convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        return None
    if img.width < MIN_WIDTH or img.height < MIN_HEIGHT or img.height < img.width * 0.9:  # landscape: not a cover
        return None
    if ImageStat.Stat(img.convert("L")).stddev[0] < 5:  # blank "image not available" placeholder
        return None
    out = io.BytesIO()
    img.save(out, "JPEG", quality=JPEG_QUALITY, optimize=True)
    return out.getvalue(), img.width, img.height


def fetch(http: Http, source: str, url: str, **params: str | int) -> Cover | None:
    try:
        resp = http.get(url, **params)
        if not answered(resp):
            return None
    except SourceError:
        return None
    if (resp.headers.get("content-type") or "").split(";")[0].strip() not in (
        "image/jpeg",
        "image/png",
        "image/gif",
        "image/webp",
    ):
        return None
    done = as_jpeg(resp.content)
    return Cover(source, url, *done) if done else None


def google_links(http: Http, isbn: str | None, title: str, author: str | None, key: str) -> list[str]:
    q = f"isbn:{isbn}" if isbn else f'intitle:"{title}"' + (f' inauthor:"{author}"' if author else "")
    params: dict[str, str | int] = {"q": q, "maxResults": 4, "fields": "items(volumeInfo(imageLinks))"}
    if key:
        params["key"] = key
    try:
        resp = http.get("https://www.googleapis.com/books/v1/volumes", **params)
        if not answered(resp):
            return []
    except SourceError:
        return []
    links = []
    for item in resp.json().get("items", []):
        img = item.get("volumeInfo", {}).get("imageLinks") or {}
        link = img.get("thumbnail") or img.get("smallThumbnail")
        if link:
            link = re.sub(r"zoom=\d", "zoom=0", link.replace("http://", "https://")).replace("&edge=curl", "")
            links.append(link)
    return links


def open_library_ids(http: Http, title: str, author: str | None) -> list[int]:
    params: dict[str, str | int] = {"title": title, "limit": 4, "fields": "cover_i"}
    if author:
        params["author"] = author
    try:
        resp = http.get("https://openlibrary.org/search.json", **params)
        if not answered(resp):
            return []
    except SourceError:
        return []
    return [d["cover_i"] for d in resp.json().get("docs", []) if d.get("cover_i")]


def find(
    http: Http, title: str, author: str | None = None, isbn: str | None = None, google_key: str = ""
) -> list[Cover]:
    """Covers found for the book, the largest first. The ISBN gives the surest match; the title search adds other editions to choose from."""
    found: list[Cover] = []
    seen: set[bytes] = set()

    def add(cover: Cover | None) -> None:
        if cover and cover.jpeg[:2000] not in seen and len(found) < MAX_CANDIDATES:
            seen.add(cover.jpeg[:2000])
            found.append(cover)

    if isbn:
        add(fetch(http, "Open Library", f"{OPEN_LIBRARY_COVERS}/isbn/{isbn}-L.jpg", default="false"))
    for link in google_links(http, isbn, title, author, google_key)[:3]:
        add(fetch(http, "Google Books", link))
    for cover_id in open_library_ids(http, title, author)[:3]:  # other editions: the user picks the right one
        add(fetch(http, "Open Library", f"{OPEN_LIBRARY_COVERS}/id/{cover_id}-L.jpg", default="false"))
    return sorted(found, key=lambda c: -c.width * c.height)
