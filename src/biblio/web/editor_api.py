"""EPUB editor: find the words an OCR got wrong and fix them in a NEW copy of the book.

The original is never modified. Corrections are kept in a sidecar (data/editor/books/<sha1 of the original>.json) and
replayed on the original each time the corrected book is written to `_EPUB-corriges/<author>/<title>/`, registered in
manifest.db like the other repaired books; the file it replaces is hidden from the library (reversible, see
duplicates_api). The analysis is cached per sha1 in data/editor/analysis/; the user's own dictionary (words kept
as they are) lives in data/editor/dictionary.json. Nothing is written outside the data dir and `_EPUB-corriges`.
"""

import hashlib
import json
import re
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from biblio import epubfix, epubspell
from biblio.web.classify_api import library_rw, paths
from biblio.web.duplicates_api import HideBody, hide
from biblio.web.import_api import library_dir, sha1_of
from biblio.web.reader_api import lookup

router = APIRouter(prefix="/api/editor")

CORRECTED_DIR = "_EPUB-corriges"
SUFFIX = " (corrigé)"
MAX_TEXT = 100_000
LOCK = threading.RLock()
CONTEXTS = 8


def editor_dir() -> Path:
    path = paths()[0].parent / "editor"
    for sub in ("books", "analysis"):
        (path / sub).mkdir(parents=True, exist_ok=True)
    return path


def write_json(path: Path, data: object) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def read_json(path: Path, default: object) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


# ----------------------------------------------------------------------------------------------- user dictionary
def user_words() -> set[str]:
    return set(read_json(editor_dir() / "dictionary.json", {}).get("words", []))  # type: ignore[union-attr]


def save_user_words(words: set[str]) -> None:
    write_json(editor_dir() / "dictionary.json", {"words": sorted(words)})


# ----------------------------------------------------------------------------------------------- the book being edited
@dataclass
class Book:
    file_id: int
    path: Path  # the file as listed in the library
    source: Path  # the untouched original every analysis and correction refers to
    source_sha1: str
    work_id: int
    title: str
    author: str | None
    category: str


def sidecar_path(sha1: str) -> Path:
    return editor_dir() / "books" / f"{sha1}.json"


def find_sidecar_of_output(path: Path, sha1: str) -> dict | None:
    """The sidecar whose corrected book is this file (the editor reopened on its own result)."""
    for side in (editor_dir() / "books").glob("*.json"):
        data = read_json(side, {})
        out = data.get("output") or {}  # type: ignore[union-attr]
        if out.get("sha1") == sha1 or out.get("path") == str(path):
            return data  # type: ignore[return-value]
    return None


def open_book(file_id: int) -> Book:
    path, ext = lookup(file_id)
    if ext != ".epub":
        raise HTTPException(422, "Seuls les EPUB peuvent être corrigés")
    row = (
        library_rw()
        .execute(
            """SELECT f.sha1, f.work_id, w.title, w.author, w.category FROM files f
               JOIN works w ON w.id = f.work_id WHERE f.id = ?""",
            (file_id,),
        )
        .fetchone()
    )
    previous = find_sidecar_of_output(path, row["sha1"])
    source, source_sha1 = path, row["sha1"]
    if previous:
        source, source_sha1 = Path(previous["source"]["path"]), previous["source"]["sha1"]
        if not source.is_file():
            raise HTTPException(503, "L'EPUB d'origine de cette version corrigée est introuvable (disque absent ?)")
    return Book(file_id, path, source, source_sha1, row["work_id"], row["title"], row["author"], row["category"])


def load_sidecar(book: Book) -> dict:
    data = read_json(sidecar_path(book.source_sha1), None)
    if isinstance(data, dict):
        return data
    return {
        "version": 1,
        "source": {"sha1": book.source_sha1, "path": str(book.source), "name": book.source.name},
        "corrections": [],
        "output": None,
    }


def save_sidecar(book: Book, data: dict) -> None:
    write_json(sidecar_path(book.source_sha1), data)


def log_hash(corrections: list[dict]) -> str:
    return hashlib.sha1(json.dumps(corrections, sort_keys=True).encode()).hexdigest()


def analysis_of(book: Book) -> dict:
    """The cached analysis of the original (computed once per sha1; a few seconds for a long novel)."""
    cache = editor_dir() / "analysis" / f"{book.source_sha1}.json"
    with LOCK:
        data = read_json(cache, None)
        if isinstance(data, dict) and data.get("version") == epubspell.ANALYSIS_VERSION:
            return data
        data = epubspell.analyze(book.source)
        write_json(cache, data)
        return data


# ----------------------------------------------------------------------------------------------- state sent to the page
def handled(occurrence: list[int], doc: str, surface: str, corrections: list[dict]) -> bool:
    """Is this occurrence already covered by a correction (a word rule, its own replacement or a paragraph edit)?"""
    _, para, start, _ = occurrence
    for c in corrections:
        if c["op"] == "word":
            if c["old"] == surface:
                return True
        elif c["doc"] == doc and c["para"] == para and (c["op"] == "paragraph" or c["start"] == start):
            return True
    return False


def view(book: Book, with_items: bool = True) -> dict:
    analysis, side, kept = analysis_of(book), load_sidecar(book), user_words()
    docs, corrections = analysis["docs"], side["corrections"]
    rules = {c["old"]: c["new"] for c in corrections if c["op"] == "word"}
    items, counts = [], {"total": 0, "open": 0, "fixed": 0, "kept": 0}
    for s in analysis["suspects"]:
        counts["total"] += 1
        done = sum(handled(o, docs[o[0]], s["word"], corrections) for o in s["occurrences"])
        if s["word"].lower() in kept:
            status = "kept"
        elif done == s["count"]:
            status = "fixed"
        else:
            status = "partial" if done else "open"
        counts["open" if status in ("open", "partial") else status] += 1
        if with_items:
            items.append(
                {
                    "word": s["word"],
                    "count": s["count"],
                    "kind": s["kind"],
                    "suggestions": s["suggestions"][:5],
                    "contexts": s["contexts"],
                    "occurrences": s["occurrences"],
                    "status": status,
                    "done": done,
                    "replaced_by": rules.get(s["word"]),
                }
            )
    saved = side.get("output") or {}
    return {
        "file": {"id": book.file_id, "title": book.title, "author": book.author, "name": book.source.name},
        "words": analysis["words"],
        "docs": docs,
        "progress": counts,
        "items": items,
        "corrections": [{k: v for k, v in c.items() if k not in ("before",)} for c in corrections],
        "dirty": log_hash(corrections) != saved.get("log", log_hash([])),
        "output": saved.get("path"),
    }


# ----------------------------------------------------------------------------------------------- reading
def paragraph_of(book: Book, doc_index: int, para: int) -> tuple[str, str]:
    """(document name, text of the paragraph in the original)."""
    docs = analysis_of(book)["docs"]
    if not 0 <= doc_index < len(docs):
        raise HTTPException(404, "Chapitre inexistant")
    name = docs[doc_index]
    for d_name, raw in epubspell.read_documents(book.source):
        if d_name == name:
            paragraphs = epubspell.parse_paragraphs(raw)
            if 0 <= para < len(paragraphs):
                return name, paragraphs[para].text
    raise HTTPException(404, "Paragraphe inexistant")


@router.get("/{file_id}/analysis")
def analysis(file_id: int) -> dict:
    return view(open_book(file_id))


@router.get("/{file_id}/context")
def context(file_id: int, d: int, p: int) -> dict:
    """A paragraph as in the original and as it reads with the corrections made so far."""
    book = open_book(file_id)
    name, text = paragraph_of(book, d, p)
    corrections = load_sidecar(book)["corrections"]
    return {
        "doc": name,
        "chapter": Path(name).name,
        "original": text,
        "current": epubspell.current_text(text, name, p, corrections),
    }


class PreviewBody(BaseModel):
    old: str = Field(min_length=1, max_length=200)


@router.post("/{file_id}/preview")
def preview(file_id: int, body: PreviewBody) -> dict:
    """How many times a word would be replaced, with a few contexts (nothing is changed)."""
    book = open_book(file_id)
    key = epubspell.normalize_surface(body.old)
    count, shown = 0, []
    for d, (name, raw) in enumerate(epubspell.read_documents(book.source)):
        for para in epubspell.parse_paragraphs(raw):
            for start, end, _ in epubspell.find_spans(para.text, [key]):
                count += 1
                if len(shown) < CONTEXTS:
                    shown.append(
                        {"occurrence": [d, para.index, start, end], **epubspell.snippet(para.text, start, end)}
                    )
    return {"count": count, "contexts": shown}


# ----------------------------------------------------------------------------------------------- corrections
def stamp(correction: dict) -> dict:
    return {**correction, "at": datetime.now().isoformat(timespec="seconds")}


def add_correction(book: Book, correction: dict, same: tuple[str, ...]) -> dict:
    """Append a correction, replacing an earlier one of the same kind on the same target."""
    with LOCK:
        side = load_sidecar(book)
        side["corrections"] = [
            c
            for c in side["corrections"]
            if not (c["op"] == correction["op"] and all(c[k] == correction[k] for k in same))
        ]
        side["corrections"].append(stamp(correction))
        save_sidecar(book, side)
    return view(book)


class ReplaceAllBody(BaseModel):
    old: str = Field(min_length=1, max_length=200)
    new: str = Field(max_length=200)
    expected: int | None = None  # the count shown in the preview the user confirmed


@router.post("/{file_id}/replace-all")
def replace_all(file_id: int, body: ReplaceAllBody) -> dict:
    book = open_book(file_id)
    old = epubspell.normalize_surface(body.old)
    if body.expected is not None and preview(file_id, PreviewBody(old=old))["count"] != body.expected:
        raise HTTPException(409, "Le nombre d'occurrences a changé, relisez l'aperçu")
    return add_correction(book, {"op": "word", "old": old, "new": body.new}, ("old",))


class ReplaceOneBody(BaseModel):
    d: int
    p: int
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    old: str
    new: str = Field(max_length=200)


@router.post("/{file_id}/replace-one")
def replace_one(file_id: int, body: ReplaceOneBody) -> dict:
    book = open_book(file_id)
    name, text = paragraph_of(book, body.d, body.p)
    if text[body.start : body.end] != body.old or body.start >= body.end:
        raise HTTPException(409, "Le texte a changé à cet endroit")
    correction = {"op": "occurrence", "doc": name, "para": body.p, "start": body.start, "end": body.end}
    return add_correction(book, {**correction, "old": body.old, "new": body.new}, ("doc", "para", "start"))


class ParagraphBody(BaseModel):
    d: int
    p: int
    text: str = Field(max_length=MAX_TEXT)


@router.post("/{file_id}/paragraph")
def edit_paragraph(file_id: int, body: ParagraphBody) -> dict:
    """Set the text of a whole paragraph (its tags stay: only the text nodes are rewritten)."""
    book = open_book(file_id)
    name, text = paragraph_of(book, body.d, body.p)
    if body.text == text:  # back to the original: forget the earlier edit
        with LOCK:
            side = load_sidecar(book)
            side["corrections"] = [
                c
                for c in side["corrections"]
                if not (c["op"] == "paragraph" and c["doc"] == name and c["para"] == body.p)
            ]
            save_sidecar(book, side)
        return view(book)
    correction = {"op": "paragraph", "doc": name, "para": body.p, "before": text, "after": body.text}
    return add_correction(book, correction, ("doc", "para"))


@router.delete("/{file_id}/corrections/{index}")
def undo(file_id: int, index: int) -> dict:
    book = open_book(file_id)
    with LOCK:
        side = load_sidecar(book)
        if not 0 <= index < len(side["corrections"]):
            raise HTTPException(404, "Correction inexistante")
        del side["corrections"][index]
        save_sidecar(book, side)
    return view(book)


class KeepBody(BaseModel):
    word: str = Field(min_length=1, max_length=200)


@router.post("/{file_id}/keep")
def keep(file_id: int, body: KeepBody) -> dict:
    """ "Garder tel quel": the word joins the user's dictionary and is no longer flagged in any book."""
    book = open_book(file_id)
    with LOCK:
        save_user_words(user_words() | {epubspell.normalize_surface(body.word).lower()})
    return view(book)


@router.post("/{file_id}/unkeep")
def unkeep(file_id: int, body: KeepBody) -> dict:
    book = open_book(file_id)
    with LOCK:
        save_user_words(user_words() - {epubspell.normalize_surface(body.word).lower()})
    return view(book)


# ----------------------------------------------------------------------------------------------- writing the new book
def safe_name(text: str | None, fallback: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f/\\:*?\"<>|]+", "-", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .-")[:120]
    return cleaned or fallback


def target_path(book: Book, side: dict) -> Path:
    """Where the corrected book goes: next to the repaired ones, never over the original."""
    if side.get("output"):  # saving again overwrites our own previous result
        target = Path(side["output"]["path"])
        root = next((p for p in target.parents if p.name == CORRECTED_DIR), None)
    else:
        source_tree = next((p for p in book.source.parents if p.name == CORRECTED_DIR), None)
        root = source_tree or library_dir() / CORRECTED_DIR
        stem = book.source.stem.removesuffix(SUFFIX)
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


def publish(book: Book, target: Path, sha1: str) -> int:
    """Show the corrected file in the library (library.db) in place of the one it replaces; returns its file id."""
    lib = library_rw()
    size = target.stat().st_size
    row = lib.execute("SELECT id FROM files WHERE path = ?", (str(target),)).fetchone()
    if row:
        lib.execute("UPDATE files SET sha1 = ?, size = ? WHERE id = ?", (sha1, size, row["id"]))
        lib.commit()
        return row["id"]
    new_id = lib.execute(
        "INSERT INTO files(work_id, sha1, ext, size, path) VALUES (?, ?, '.epub', ?, ?)",
        (book.work_id, sha1, size, str(target)),
    ).lastrowid
    lib.execute("UPDATE search SET filenames = filenames || ' ' || ? WHERE rowid = ?", (target.name, book.work_id))
    lib.commit()
    previous = lib.execute("SELECT id FROM files WHERE sha1 = ? AND id != ?", (book.source_sha1, new_id)).fetchone()
    if previous:
        hide(HideBody(file_id=previous["id"]))  # the original stays on disk; unhide it in /doublons to get it back
    return new_id  # type: ignore[return-value]


@router.post("/{file_id}/save")
def save(file_id: int) -> dict:
    """Write the corrected EPUB (a new file), register it in the library and hide the file it replaces."""
    book = open_book(file_id)
    with LOCK:
        side = load_sidecar(book)
        if not side["corrections"]:
            raise HTTPException(422, "Aucune correction à enregistrer")
        target = target_path(book, side)
        changed = epubspell.write_corrected(book.source, target, side["corrections"])
        sha1 = sha1_of(target)
        epubfix.register(paths()[0].parent, target, book.category, book.author or "", book.title)
        new_id = publish(book, target, sha1)
        side["output"] = {
            "path": str(target),
            "sha1": sha1,
            "log": log_hash(side["corrections"]),
            "saved_at": datetime.now().isoformat(timespec="seconds"),
            "paragraphs": changed,
        }
        save_sidecar(book, side)
    return {"file_id": new_id, "path": str(target), "paragraphs": changed}
