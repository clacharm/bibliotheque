"""Read the title page of a book with the AI: title, authors, publisher, year, ISBN... as printed on the page.

A page that has a text layer is sent as text (cheaper and exact); only a scanned page is sent as an image.
"""

import io
import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pypdfium2
from pypdf import PdfReader

from biblio import ai, shazam
from biblio.series import number as volume_number

MAX_PAGES = 4
MIN_TEXT = 80  # characters: below this a PDF page is taken for a scan and sent as an image
MAX_PAGE_CHARS = 5000
EPUB_SECTIONS = 4  # an EPUB has no pages: its first sections hold the title and copyright pages
OUTPUT_TOKENS = 700

SYSTEM = (
    "Tu lis la ou les premières pages d'un livre (page de titre, page de copyright, couverture). "
    "Relève uniquement ce qui est imprimé sur ces pages. N'invente rien et ne complète pas de mémoire : "
    "laisse une chaîne vide pour toute information absente. Écris les noms d'auteurs complets, tels qu'imprimés "
    "(prénom puis nom). L'ISBN ne contient que des chiffres (et X final), sans tirets. "
    "La langue est un code à deux lettres (fr, en, de...). L'année est celle de l'édition imprimée sur la page. "
    "Si le livre fait partie d'une série, le titre est celui de ce volume et non le nom de la série. "
    "Le numéro de tome n'est donné que s'il est imprimé sur ces pages pour ce volume (« Tome 3 », « n° 12 », « Livre II ») ; "
    "une liste « Du même auteur » ou « Dans la même série » n'indique pas le numéro de ce volume : laisse alors le tome vide."
)


def _str(description: str) -> dict:
    return {"type": "string", "description": description}


SCHEMA = {
    "type": "object",
    "properties": {
        "title": _str("Titre principal du livre"),
        "subtitle": _str("Sous-titre"),
        "authors": {"type": "array", "items": {"type": "string"}, "description": "Auteurs, un nom complet par entrée"},
        "translator": _str("Traducteur"),
        "publisher": _str("Éditeur"),
        "collection": _str("Collection de l'éditeur"),
        "series": _str("Série ou cycle auquel appartient le livre"),
        "volume": _str("Numéro du tome dans la série"),
        "year": _str("Année d'édition, quatre chiffres"),
        "isbn": _str("ISBN"),
        "language": _str("Langue du texte, code à deux lettres"),
        "readable": {"type": "boolean", "description": "Vrai si les pages montrent bien les informations d'un livre"},
    },
    "required": [
        "title", "subtitle", "authors", "translator", "publisher", "collection", "series", "volume", "year", "isbn",
        "language", "readable",
    ],
    "additionalProperties": False,
}  # fmt: skip


@dataclass
class PagePlan:
    kind: str  # text | image
    number: int | None = None  # PDF page, 1-based
    text: str = ""


def plan(path: Path, pages: list[int]) -> list[PagePlan]:
    """What would be sent for these pages (no image is drawn yet): the cost is worked out from this."""
    suffix = path.suffix.lower()
    if suffix == ".epub":
        sections = [s for s in (" ".join(p.split()) for p in shazam.book_pages(path)) if s][:EPUB_SECTIONS]
        if not sections:
            raise ai.AIError("Ce livre ne contient pas de texte à lire.")
        return [PagePlan("text", None, "\n\n".join(sections)[:MAX_PAGE_CHARS])]
    if suffix != ".pdf":
        raise ai.AIError("La lecture par l'IA fonctionne pour les PDF et les EPUB.")
    wanted = sorted({p for p in pages if p >= 1})[:MAX_PAGES] or [1]
    try:
        reader = PdfReader(str(path))
        count = len(reader.pages)
        out = []
        for n in wanted:
            if n > count:
                continue
            text = " ".join((reader.pages[n - 1].extract_text() or "").split())
            out.append(PagePlan("text", n, text[:MAX_PAGE_CHARS]) if len(text) >= MIN_TEXT else PagePlan("image", n))
    except Exception as exc:
        raise ai.AIError("Ce PDF n'a pas pu être lu.") from exc
    if not out:
        raise ai.AIError(f"Ce PDF n'a que {count} page(s).")
    return out


def cost_of(pages: list[PagePlan]) -> ai.Cost:
    return ai.estimate(
        text_chars=sum(len(p.text) for p in pages),
        images=sum(p.kind == "image" for p in pages),
        output_tokens=OUTPUT_TOKENS,
    )


def render(path: Path, number: int) -> bytes:
    """A PDF page drawn as a JPEG, long side IMAGE_SIDE pixels."""
    pdf = pypdfium2.PdfDocument(str(path))
    try:
        page = pdf[number - 1]
        scale = ai.IMAGE_SIDE / max(page.get_size())
        image = page.render(scale=scale).to_pil().convert("RGB")
    finally:
        pdf.close()
    buf = io.BytesIO()
    image.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def read(key: str, path: Path, pages: list[PagePlan]) -> tuple[dict, ai.Cost]:
    content: list[dict] = []
    for p in pages:
        label = f"Page {p.number}" if p.number else "Début du livre"
        if p.kind == "image":
            content += [ai.text_block(f"{label} :"), ai.image_block(render(path, p.number or 1))]
        else:
            content.append(ai.text_block(f"{label} :\n{p.text}"))
    content.append(ai.text_block("Relève les informations du livre."))
    data, cost = ai.ask(key, SYSTEM, content, SCHEMA, max_tokens=800)
    data["authors"] = [a.strip() for a in data.get("authors", []) if a.strip()]
    return data, cost


# ---- many books at once, from the lists (the books are not opened by the user) ----------------------------------
TITLEPAGE_MAX_BOOKS = 40
FIRST_PAGES = [1, 2]
CEILING = 1.5  # the run stops when it has cost this many times the amount the user confirmed


def plan_books(books: list[dict]) -> tuple[list[tuple[dict, list[PagePlan]]], list[str]]:
    """What would be sent for each book, and the names of the books that cannot be read (format, missing file)."""
    ready, skipped = [], []
    for book in books[:TITLEPAGE_MAX_BOOKS]:
        path = Path(book["path"])
        if not path.is_file():
            skipped.append(f"{book['title']} (fichier absent)")
            continue
        try:
            ready.append((book, plan(path, FIRST_PAGES)))
        except ai.AIError as exc:
            skipped.append(f"{book['title']} ({exc})")
    return ready, skipped


def cost_of_books(ready: list[tuple[dict, list[PagePlan]]]) -> ai.Cost:
    cost = ai.Cost()
    for _, pages in ready:
        cost += cost_of(pages)
    return cost


def _same(a: str | None, b: str | None) -> bool:
    return " ".join((a or "").lower().split()) == " ".join((b or "").lower().split())


def suggestion_from_page(book: dict, fields: dict) -> dict | None:
    """The changes to the record that the title page justifies (empty values and identical ones are left out)."""
    if not fields.get("readable"):
        return None
    suggested: dict = {}
    if (title := " ".join((fields.get("title") or "").split())) and not _same(title, book["title"]):
        suggested["title"] = title
    if (author := "; ".join(fields.get("authors") or [])) and not _same(author, book["author"]):
        suggested["author"] = author
    if (publisher := (fields.get("publisher") or "").strip()) and not _same(publisher, book.get("publisher")):
        suggested["publisher"] = publisher
    if re.fullmatch(r"\d{4}", year := (fields.get("year") or "").strip()) and int(year) != book.get("year"):
        suggested["year"] = int(year)
    if (isbn := re.sub(r"[^0-9Xx]", "", fields.get("isbn") or "")) and isbn != (book.get("isbn") or ""):
        suggested["isbn"] = isbn
    if (lang := (fields.get("language") or "").strip().lower()) and not book.get("language"):
        suggested["language"] = lang[:2]
    if (series := (fields.get("series") or "").strip()) and not _same(series, book["series"]):
        suggested["series"] = series
        if (volume := volume_number(fields.get("volume") or "")) is not None:
            suggested["series_index"] = volume
    return suggested or None


def run_books(
    key: str,
    manifest: Path,
    ready: list[tuple[dict, list[PagePlan]]],
    max_usd: float,
    on_progress: Callable[[int, int, ai.Cost], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> dict:
    """Read the first pages of each book, store what they say as suggestions (reviewed on /ia)."""
    man = sqlite3.connect(manifest, timeout=60)
    spent, stored, stopped = ai.Cost(), 0, None
    try:
        for i, (book, pages) in enumerate(ready, 1):
            if should_stop and should_stop():
                stopped = "Arrêté à votre demande : ce qui était déjà traité est conservé."
                break
            if spent.usd > max_usd * CEILING:
                stopped = "Plafond de coût atteint : la suite n'a pas été envoyée."
                break
            try:
                fields, cost = read(key, Path(book["path"]), pages)
            except ai.AIError as exc:
                stopped = str(exc)
                break
            spent += cost
            ai.log_usage(manifest, "titlepage", cost)
            s = suggestion_from_page(book, fields)
            if s:
                payload = json.dumps({"current": {"title": book["title"]}, "suggested": s, "name": Path(book["path"]).stem})
                man.execute(
                    "INSERT OR REPLACE INTO ai_suggestions(sha1, feature, payload) VALUES (?, 'titlepage', ?)", (book["sha1"], payload)
                )
                stored += 1
            else:
                man.execute(
                    "INSERT OR REPLACE INTO ai_suggestions(sha1, feature, payload, status) VALUES (?, 'titlepage', '{}', 'none')",
                    (book["sha1"],),
                )
            man.commit()
            if on_progress:
                on_progress(i, len(ready), spent)
    finally:
        man.close()
    return {"books": len(ready), "suggestions": stored, "cost": spent.as_dict(), "stopped": stopped}
