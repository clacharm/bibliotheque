"""EPUB workshop (page /atelier): clean, search/replace and restyle an EPUB, without ever touching the original.

The changes of one book are a list of operations kept in data/atelier/<sha1 of the original>.json (see epubwork);
the working copy is the original with those operations replayed, so one can be dropped at any time. Saving writes a new
file in `_EPUB-corriges/` (registered in the library like the other repaired books) and hides the file it replaces,
exactly as the text corrector does (reversible in /doublons).
"""

import hashlib
import json
import threading
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field

from biblio import cleanliness, epubfix, epubspell, epubwork
from biblio.web.classify_api import library_rw, paths
from biblio.web.editor_api import CORRECTED_DIR, Book, publish, read_json, safe_name, write_json
from biblio.web.import_api import library_dir, sha1_of
from biblio.web.reader_api import MEDIA, lookup

router = APIRouter(prefix="/api/atelier")

SUFFIX = " (nettoyé)"
MAX_EDITABLE = 3_000_000
LOCK = threading.RLock()
ORIGINALS: dict[str, epubwork.Files] = {}
WORKING: dict[tuple[str, str], tuple[epubwork.Files, list[int]]] = {}
CACHE_SIZE = 3
SECURITY = {
    "Content-Security-Policy": "default-src 'none'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; font-src 'self' data:",
    "X-Content-Type-Options": "nosniff",
}
RECIPES = [
    {
        "label": "Tirets de dialogue → tiret cadratin",
        "pattern": r"(<p\b[^>]*>)\s*[-–]\s+",
        "replace": "$1— ",
        "scope": "html",
    },
    {
        "label": "Lignes de séparation « * * * » → <hr/>",
        "pattern": r"<p\b[^>]*>\s*(?:\*\s*){3,}</p>",
        "replace": "<hr/>",
        "scope": "html",
    },
    {"label": "Espace manquant après une virgule", "pattern": r"([,;])(?=[^\W\d_])", "replace": "$1 ", "scope": "text"},
    {"label": "Appels de note [12]", "pattern": r"\[\d{1,3}\]", "replace": "", "scope": "text"},
    {
        "label": "Retirer les classes des paragraphes",
        "pattern": r'(<p)\s+class="[^"]*"',
        "replace": "$1",
        "scope": "html",
    },
    {"label": "Retirer les liens (garder le texte)", "pattern": r"</?a\b[^>]*>", "replace": "", "scope": "html"},
    {
        "label": "Doubles espaces après un point",
        "pattern": r"(?<=[.!?…]) {2,}(?=\S)",
        "replace": " ",
        "scope": "text",
    },
]


def atelier_dir() -> Path:
    path = paths()[0].parent / "atelier"
    path.mkdir(parents=True, exist_ok=True)
    return path


def sidecar_path(sha1: str) -> Path:
    return atelier_dir() / f"{sha1}.json"


def open_book(file_id: int) -> Book:
    path, ext = lookup(file_id)
    if ext != ".epub":
        raise HTTPException(422, "L'atelier ne travaille que sur des EPUB")
    row = (
        library_rw()
        .execute(
            """SELECT f.sha1, f.work_id, w.title, w.author, w.category FROM files f
               JOIN works w ON w.id = f.work_id WHERE f.id = ?""",
            (file_id,),
        )
        .fetchone()
    )
    source, source_sha1 = path, row["sha1"]
    for side in atelier_dir().glob("*.json"):  # the workshop reopened on its own result: back to the original
        data = read_json(side, {})
        out = data.get("output") or {}  # type: ignore[union-attr]
        if out.get("path") == str(path) or out.get("sha1") == row["sha1"]:
            source, source_sha1 = Path(data["source"]["path"]), data["source"]["sha1"]  # type: ignore[index]
            if not source.is_file():
                raise HTTPException(503, "L'EPUB d'origine de cette version est introuvable (disque absent ?)")
            break
    return Book(file_id, path, source, source_sha1, row["work_id"], row["title"], row["author"], row["category"])


def load_sidecar(book: Book) -> dict:
    data = read_json(sidecar_path(book.source_sha1), None)
    if isinstance(data, dict):
        return data
    return {
        "version": 1,
        "source": {"sha1": book.source_sha1, "path": str(book.source), "name": book.source.name},
        "ops": [],
        "output": None,
    }


def save_sidecar(book: Book, side: dict) -> None:
    write_json(sidecar_path(book.source_sha1), side)


def ops_hash(ops: list[dict]) -> str:
    return hashlib.sha1(json.dumps(ops, sort_keys=True).encode()).hexdigest()  # noqa: S324 - cache key


def original_files(book: Book) -> epubwork.Files:
    with LOCK:
        if book.source_sha1 not in ORIGINALS:
            if len(ORIGINALS) >= CACHE_SIZE:
                ORIGINALS.pop(next(iter(ORIGINALS)))
            ORIGINALS[book.source_sha1] = epubwork.load(book.source)
        return ORIGINALS[book.source_sha1]


def working(book: Book, side: dict) -> tuple[epubwork.Files, list[int]]:
    """The original with every operation replayed (cached), and how many changes each operation made."""
    key = (book.source_sha1, ops_hash(side["ops"]))
    with LOCK:
        if key not in WORKING:
            if len(WORKING) >= CACHE_SIZE:
                WORKING.pop(next(iter(WORKING)))
            try:
                WORKING[key] = epubwork.replay(original_files(book), side["ops"])
            except epubwork.WorkError as exc:
                raise HTTPException(422, str(exc)) from exc
        return WORKING[key]


def state(book: Book) -> dict:
    side = load_sidecar(book)
    files, counts = working(book, side)
    original = original_files(book)
    saved = side.get("output") or {}
    return {
        "file": {"id": book.file_id, "title": book.title, "author": book.author, "name": book.source.name},
        "files": epubwork.listing(files, original),
        "ops": [{**op, "count": n} for op, n in zip(side["ops"], counts, strict=True)],
        "dirty": ops_hash(side["ops"]) != saved.get("log", ops_hash([])),
        "output": saved.get("path"),
        "problems": epubwork.broken_by_work(original, files),
        "cleaners": epubwork.catalog(),
        "css_presets": [{"id": p["id"], "label": p["label"]} for p in epubwork.css_presets()],
        "recipes": RECIPES,
    }


def add_op(book: Book, op: dict, replaces: tuple[str, ...] = ()) -> dict:
    """Append an operation (an earlier one with the same `replaces` fields is dropped)."""
    with LOCK:
        side = load_sidecar(book)
        if replaces:
            side["ops"] = [
                o for o in side["ops"] if not (o["op"] == op["op"] and all(o.get(k) == op.get(k) for k in replaces))
            ]
        side["ops"].append({**op, "at": datetime.now().isoformat(timespec="seconds")})
        working(book, side)  # an operation that fails to replay must not enter the log
        save_sidecar(book, side)
    return state(book)


def work_error(exc: epubwork.WorkError) -> HTTPException:
    return HTTPException(422, str(exc))


# ----------------------------------------------------------------------------------------------- reading
@router.get("/{file_id}")
def overview(file_id: int) -> dict:
    return state(open_book(file_id))


@router.get("/{file_id}/score")
def score(file_id: int) -> dict:
    book = open_book(file_id)
    return cleanliness.analyse_files(working(book, load_sidecar(book))[0])


@router.get("/{file_id}/file")
def read_file(file_id: int, name: str, original: bool = False) -> dict:
    book = open_book(file_id)
    side = load_sidecar(book)
    files = original_files(book) if original else working(book, side)[0]
    if name not in files:
        raise HTTPException(404, "Fichier inexistant dans ce livre")
    data = files[name]
    kind = epubwork.kind(name)
    text = epubwork.decode(data) if kind in ("html", "css", "meta", "text") else None
    if text is not None and len(text) > MAX_EDITABLE:
        raise HTTPException(413, "Fichier trop volumineux pour être affiché ici")
    return {
        "name": name,
        "kind": kind,
        "size": len(data),
        "text": text,
        "changed": original_files(book).get(name) != working(book, side)[0].get(name),
        "paragraphs": [{"index": p.index, "text": p.text} for p in epubspell.parse_paragraphs(text)]
        if text is not None and kind == "html"
        else [],
    }


@router.get("/{file_id}/raw/{path:path}")
def raw(file_id: int, path: str) -> Response:
    """A file of the working copy as the browser would get it, for the preview frame (scripts are forbidden)."""
    book = open_book(file_id)
    files = working(book, load_sidecar(book))[0]
    if path not in files:
        raise HTTPException(404, "Fichier inexistant dans ce livre")
    suffix = Path(path).suffix.lower()
    media = {
        ".xhtml": "text/html",
        ".html": "text/html",
        ".htm": "text/html",
        ".css": "text/css",
        ".svg": "image/svg+xml",
    }
    media_type = media.get(suffix) or MEDIA.get(suffix) or {
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp",
        ".ttf": "font/ttf", ".otf": "font/otf", ".woff": "font/woff", ".woff2": "font/woff2",
    }.get(suffix, "application/octet-stream")  # fmt: skip
    return Response(files[path], media_type=media_type, headers=SECURITY)


# ----------------------------------------------------------------------------------------------- search and replace
class SearchBody(BaseModel):
    pattern: str = Field(min_length=1, max_length=2000)
    replace: str | None = Field(None, max_length=2000)
    regex: bool = True
    ignore_case: bool = False
    whole_word: bool = False
    dotall: bool = False
    scope: str = "text"
    files: list[str] | None = None


@router.post("/{file_id}/search")
def search(file_id: int, body: SearchBody) -> dict:
    book = open_book(file_id)
    files = working(book, load_sidecar(book))[0]
    try:
        return epubwork.search(files, body.model_dump())
    except epubwork.WorkError as exc:
        raise work_error(exc) from exc


class ReplaceBody(SearchBody):
    replace: str = Field("", max_length=2000)  # type: ignore[assignment]
    expected: int | None = None  # the count the user saw in the search


@router.post("/{file_id}/replace")
def replace(file_id: int, body: ReplaceBody) -> dict:
    book = open_book(file_id)
    spec = body.model_dump(exclude={"expected"})
    files = working(book, load_sidecar(book))[0]
    try:
        total = epubwork.search(files, {**spec, "replace": None})["total"]
        if body.expected is not None and total != body.expected:
            raise HTTPException(409, f"Le nombre de correspondances a changé ({total} au lieu de {body.expected})")
        if not total:
            raise HTTPException(422, "Aucune correspondance : rien à remplacer")
        epubwork.replace(files, spec)  # fail now on a bad replacement, not at the next replay
    except epubwork.WorkError as exc:
        raise work_error(exc) from exc
    return add_op(book, {"op": "replace", **spec})


# ----------------------------------------------------------------------------------------------- cleaners and style sheets
class CleanBody(BaseModel):
    ids: list[str] = Field(min_length=1)
    files: list[str] | None = None


@router.post("/{file_id}/clean/preview")
def clean_preview(file_id: int, body: CleanBody) -> dict:
    """How many changes each cleaner would make on the working copy (nothing is changed)."""
    book = open_book(file_id)
    files = working(book, load_sidecar(book))[0]
    counts = {}
    try:
        for cid in body.ids:  # each on its own, so that the counts do not depend on the order ticked
            counts[cid] = epubwork.clean(files, [cid], body.files)[1][cid]
    except epubwork.WorkError as exc:
        raise work_error(exc) from exc
    return {"counts": counts}


@router.post("/{file_id}/clean")
def clean(file_id: int, body: CleanBody) -> dict:
    book = open_book(file_id)
    files = working(book, load_sidecar(book))[0]
    try:
        counts = epubwork.clean(files, body.ids, body.files)[1]
    except epubwork.WorkError as exc:
        raise work_error(exc) from exc
    if not sum(counts.values()):
        raise HTTPException(422, "Ces nettoyages ne changent rien dans le livre")
    return add_op(book, {"op": "clean", "ids": body.ids, "files": body.files})


class CssBody(BaseModel):
    preset: str
    mode: str = Field("replace", pattern="^(replace|append)$")


@router.post("/{file_id}/css")
def css(file_id: int, body: CssBody) -> dict:
    book = open_book(file_id)
    if body.preset not in epubwork.CSS_PRESETS:
        raise HTTPException(422, "Feuille de style inconnue")
    return add_op(book, {"op": "css", "preset": body.preset, "mode": body.mode})


class FileBody(BaseModel):
    name: str = Field(min_length=1, max_length=500)
    content: str = Field(max_length=MAX_EDITABLE)


class ParagraphBody(BaseModel):
    name: str = Field(min_length=1, max_length=500)
    index: int = Field(ge=0)
    expected: str = Field(max_length=MAX_EDITABLE)
    text: str = Field(max_length=MAX_EDITABLE)


class MergeParagraphsBody(BaseModel):
    name: str = Field(min_length=1, max_length=500)
    indices: list[int] = Field(min_length=2, max_length=1000)
    expected: list[str] = Field(min_length=2, max_length=1000)


@router.post("/{file_id}/paragraphs/merge")
def merge_paragraphs(file_id: int, body: MergeParagraphsBody) -> dict:
    with LOCK:
        book = open_book(file_id)
        files = working(book, load_sidecar(book))[0]
        raw = epubwork.decode(files.get(body.name, b""))
        if not raw or epubwork.kind(body.name) != "html":
            raise HTTPException(404, "Chapitre inexistant dans ce livre")
        paragraphs = epubspell.parse_paragraphs(raw)
        if len(body.indices) != len(body.expected) or any(i < 0 or i >= len(paragraphs) for i in body.indices):
            raise HTTPException(400, "Sélection de paragraphes invalide")
        if any(paragraphs[i].text != expected for i, expected in zip(body.indices, body.expected, strict=True)):
            raise HTTPException(409, "Les paragraphes ont changé : rouvrez le fichier avant de les réunir.")
        try:
            content = epubspell.merge_paragraphs(raw, body.indices)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return write_file(file_id, FileBody(name=body.name, content=content))


@router.post("/{file_id}/paragraph")
def write_paragraph(file_id: int, body: ParagraphBody) -> dict:
    """Edit text nodes only: retain paragraph IDs, links, emphasis and all surrounding markup."""
    with LOCK:
        book = open_book(file_id)
        files = working(book, load_sidecar(book))[0]
        raw = epubwork.decode(files.get(body.name, b""))
        if not raw or epubwork.kind(body.name) != "html":
            raise HTTPException(404, "Chapitre inexistant dans ce livre")
        paragraphs = epubspell.parse_paragraphs(raw)
        if body.index >= len(paragraphs):
            raise HTTPException(404, "Paragraphe inexistant")
        if paragraphs[body.index].text != body.expected:
            raise HTTPException(409, "Ce paragraphe a changé : rouvrez le fichier avant de le corriger.")
        content = epubspell.rewrite_document(raw, {body.index: body.text})
        return write_file(file_id, FileBody(name=body.name, content=content))


@router.post("/{file_id}/file")
def write_file(file_id: int, body: FileBody) -> dict:
    """A file edited by hand (CSS, a chapter's HTML, the OPF...) is kept as a whole-file operation."""
    book = open_book(file_id)
    side = load_sidecar(book)
    files = working(book, side)[0]
    if body.name not in files or epubwork.kind(body.name) not in ("html", "css", "meta", "text"):
        raise HTTPException(404, "Fichier texte inexistant dans ce livre")
    if epubwork.decode(files[body.name]) == body.content:
        raise HTTPException(422, "Aucune modification dans ce fichier")
    if original_files(book).get(body.name) == body.content.encode("utf-8"):  # back to the original: forget the edits
        with LOCK:
            side["ops"] = [o for o in side["ops"] if not (o["op"] == "file" and o["name"] == body.name)]
            save_sidecar(book, side)
        return state(book)
    return add_op(book, {"op": "file", "name": body.name, "content": body.content}, replaces=("name",))


@router.delete("/{file_id}/ops/{index}")
def drop_op(file_id: int, index: int) -> dict:
    book = open_book(file_id)
    with LOCK:
        side = load_sidecar(book)
        if not 0 <= index < len(side["ops"]):
            raise HTTPException(404, "Opération inexistante")
        del side["ops"][index]
        working(book, side)  # the rest must still replay
        save_sidecar(book, side)
    return state(book)


# ----------------------------------------------------------------------------------------------- writing the new book
def target_path(book: Book, side: dict) -> Path:
    """Where the cleaned book goes: next to the repaired ones, never over the original."""
    if side.get("output"):
        target = Path(side["output"]["path"])
        root = next((p for p in target.parents if p.name == CORRECTED_DIR), None)
    else:
        source_tree = next((p for p in book.source.parents if p.name == CORRECTED_DIR), None)
        root = source_tree or library_dir() / CORRECTED_DIR
        stem = book.source.stem.removesuffix(SUFFIX).removesuffix(" (corrigé)")
        folder = (
            book.source.parent
            if source_tree
            else root / safe_name(book.author, "Auteur inconnu") / safe_name(book.title, stem)
        )
        target = folder / f"{safe_name(stem, 'livre')}{SUFFIX}.epub"
    if root is None or root.resolve() not in target.resolve().parents or target.resolve() == book.source.resolve():
        raise HTTPException(500, "Chemin de sortie refusé")
    if not root.parent.is_dir():
        raise HTTPException(503, f"Disque de la bibliothèque absent : {root.parent}")
    return target


class SaveBody(BaseModel):
    force: bool = False  # save although some chapter no longer parses as XML


@router.post("/{file_id}/save")
def save(file_id: int, body: SaveBody | None = None) -> dict:
    book = open_book(file_id)
    with LOCK:
        side = load_sidecar(book)
        if not side["ops"]:
            raise HTTPException(422, "Aucune modification à enregistrer")
        files, _ = working(book, side)
        broken = epubwork.broken_by_work(original_files(book), files)
        if broken and not (body and body.force):
            names = ", ".join(sorted(broken))
            raise HTTPException(
                409, f"Ces fichiers ne sont plus du XML valide, le livre risque de ne plus s'ouvrir : {names}"
            )
        target = target_path(book, side)
        epubwork.dump(files, target)
        sha1 = sha1_of(target)
        epubfix.register(paths()[0].parent, target, book.category, book.author or "", book.title)
        new_id = publish(book, target, sha1)
        side["output"] = {
            "path": str(target),
            "sha1": sha1,
            "log": ops_hash(side["ops"]),
            "saved_at": datetime.now().isoformat(timespec="seconds"),
        }
        save_sidecar(book, side)
    return {"file_id": new_id, "path": str(target)}
