"""Automatic import of a folder of new books (page /import, « Import automatique »).

1. Analyse (nothing moves): every book of the inbox is read, its metadata is completed online and stored as a proposal,
   then the library is searched for the same book (by title and author, then by file size and quality). Each file gets
   a decision and a reason, and a Markdown report is written and shown.
2. Apply (after a look at the plan): new books are imported, a better version replaces the one in the library (the
   old file is hidden, reversible in /doublons), a worse or identical one goes to the bin. Whatever is dealt with
   leaves the inbox: the Mac's trash for the originals (imported, bin, audiobooks), `<inbox>_traites/` for the reports. Doubtful files stay where they are.
"""

import copy
import json
import os
import re
import shutil
import sqlite3
import threading
import time
import traceback
import zipfile
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from biblio import comicfile, enrich, identifiers, manual_zip, settings
from biblio.build_db import author_key, is_unknown, title_from_filename
from biblio.classify import clean_author
from biblio.diagnose import short_reason
from biblio.sources import Candidate
from biblio.web import enrich_api
from biblio.web.classify_api import library_rw, paths
from biblio.web.duplicates_api import HideBody, content_signature, hide, similarity, text_signature
from biblio.web.import_api import (
    BOOK_EXTENSIONS,
    PARKING,
    ImportItem,
    ImportRequest,
    commit,
    find_matches,
    inbox_books,
    inbox_dir,
    library_dir,
    local_metadata,
    mac_trash,
    park,
    processed_dir,
    prune_empty,
    sha1_of,
    shelve,
    structure_cfg,
    suggest_category,
)

router = APIRouter(prefix="/api/import/auto")

FORMAT_RANK = {".epub": 5, ".azw3": 4, ".mobi": 3, ".pdf": 2, ".cbz": 2, ".cbr": 2, ".djvu": 1, ".chm": 1}
FORMAT_RANK[manual_zip.EXT] = FORMAT_RANK[".pdf"]  # a manual in sections holds PDFs
SAME_SIZE = 0.03  # sizes this close (a share of the larger) are the same file for a title-only match
BIGGER_FILE = 1.25  # a PDF/other file this much bigger than the library's is taken as the better scan
PAGES_FEWER = 0.95  # comics: fewer pages than this share of the library's copy is a cut one
PAGES_FAR = (0.5, 1.5)  # comics: beyond these ratios it is rather another edition (or an omnibus)
SHARPER = 1.2  # comics: pages with this much more area are the better scan
COMIC_EXTENSIONS = (".cbz", ".cbr")
DATALESS = 0x40000000  # st_flags of a Dropbox file that is only online: reading it makes Dropbox download it first
FETCH_WAIT = 20.0  # seconds given to Dropbox to bring such a file down before the book is left to the user
MORE_TEXT = 1.05  # an EPUB with this much more text is the more complete one
RICHER_METADATA = 1.25
SAME_TEXT = 0.85  # below this ressemblance two EPUBs are not the same text (another edition or translation)

DECISIONS = {
    "importer": "Importer",
    "autre_format": "Importer (autre format d'un livre présent)",
    "remplacer": "Remplacer la version de la bibliothèque",
    "poubelle": "Poubelle",
    "audio": "Livre audio (à la corbeille)",
    "verifier": "À vérifier (rangé dans le dossier « à vérifier »)",
}
MOVES = ("importer", "autre_format", "remplacer")  # decisions that bring the file into the library

LOCK = threading.Lock()
FRESH_JOB: dict = {
    "running": False, "phase": "", "stage": "", "step": "", "done": 0, "total": 0, "current": "", "error": "",
    "stop": False, "stopping": False, "started": 0.0, "elapsed": 0.0, "counts": {}, "dups_inbox": 0, "ignored": 0, "moved": 0, "recent": [],
}  # fmt: skip
JOB: dict = dict(FRESH_JOB)
PLAN: dict = {"items": [], "made_at": "", "inbox": "", "report": "", "ignored": [], "unpacked": []}


# ------------------------------------------------------------------------------------------------ quality
@dataclass
class Packaging:
    ext: str
    size: int
    cover: bool | None = None
    opf: int = 0
    chars: int | None = None
    sketch: list[int] | None = None
    pages: int | None = None  # comics
    pixels: int = 0


AUDIO_MIN_SIZE = 100 * 1000**2  # an audiobook weighs far more than a book: smaller files are not looked at for audio
AUDIO_EXTENSIONS = (".mp3", ".m4a", ".m4b", ".ogg", ".opus", ".flac", ".wav", ".aac")


def epub_problem(path: Path) -> tuple[str, str] | None:
    """None for a real EPUB, else (decision, reason): an audiobook zipped under an .epub name, or a broken file.
    Only the table of contents of the zip is read, so even a gigabyte-sized fake costs nothing."""
    try:
        with zipfile.ZipFile(path) as zf:
            names = [n.lower() for n in zf.namelist()]
    except (zipfile.BadZipFile, OSError):
        return "verifier", short_reason(path) or "pas un EPUB lisible (archive corrompue ou incomplète ?)"
    audio = sum(n.endswith(AUDIO_EXTENSIONS) for n in names)
    pages = sum(n.endswith((".xhtml", ".html", ".htm")) for n in names)
    if path.stat().st_size >= AUDIO_MIN_SIZE and audio >= 3 and audio * 2 >= len(names) and not pages:
        return "audio", f"livre audio déguisé en EPUB ({audio} fichiers audio, aucun texte)"
    if "meta-inf/container.xml" not in names:
        return "verifier", "pas un vrai EPUB (pas de fichier META-INF/container.xml)"
    return None


def available(path: Path, wait: float = FETCH_WAIT) -> bool:
    """True when the file can be read now. A file that is only online (Dropbox) is asked for, and given `wait` seconds:
    reading it blocks as long as Dropbox does not answer, which used to freeze the whole analysis."""
    try:
        if not os.stat(path).st_flags & DATALESS:
            return True
    except OSError:
        return False
    ok: list[bool] = []

    def touch() -> None:
        try:
            with open(path, "rb") as f:
                f.read(1)
            ok.append(True)
        except OSError:
            ok.append(False)

    worker = threading.Thread(target=touch, daemon=True)
    worker.start()
    worker.join(wait)
    return bool(ok and ok[0])


def describe(path: Path, size: int | None = None) -> Packaging:
    """What can be compared between two copies of a book: format, size and, for an EPUB, cover, metadata and text."""
    pack = Packaging(manual_zip.ext_of(path), size if size is not None else path.stat().st_size)
    if pack.ext == ".epub":
        if sig := content_signature(str(path)):
            pack.opf, pack.cover = sig[1], bool(sig[2])
        if text := text_signature(str(path)):
            pack.chars, pack.sketch = text
    elif pack.ext in COMIC_EXTENSIONS:
        comic = comicfile.read(path)
        pack.pages, pack.pixels = comic.pages, comic.pixels
    return pack


def compare_comics(new: Packaging, old: Packaging) -> tuple[str, str] | None:
    """Two copies of a comic: more pages, then sharper pages, win; None when the page counts are unknown."""
    if not new.pages or not old.pages:
        return None
    ratio = new.pages / old.pages
    if not PAGES_FAR[0] <= ratio <= PAGES_FAR[1]:
        return "verifier", f"nombre de pages très différent ({new.pages} contre {old.pages}) : autre édition ?"
    if ratio < PAGES_FEWER:
        return "poubelle", f"moins de pages que la bibliothèque ({new.pages} contre {old.pages}) : copie incomplète"
    if ratio > 1 / PAGES_FEWER:
        return "remplacer", f"plus de pages ({new.pages} contre {old.pages})"
    if new.pixels and old.pixels:
        if new.pixels >= old.pixels * SHARPER:
            return "remplacer", "mêmes pages, en meilleure définition"
        if new.pixels * SHARPER <= old.pixels:
            return "poubelle", "mêmes pages, en moins bonne définition que la bibliothèque"
    return None  # as good as each other: the size decides, as for any file


def compare(new: Packaging, old: Packaging) -> tuple[str, str]:
    """(decision, reason) for a file of the same format as the one the library holds."""
    if new.size == old.size:
        return "poubelle", "même livre, même taille : sans doute le même fichier"
    if (verdict := compare_comics(new, old)) is not None:
        return verdict
    if new.sketch and old.sketch:
        likeness = similarity(new.sketch, old.sketch)
        if likeness < SAME_TEXT:
            return (
                "verifier",
                f"texte différent de celui de la bibliothèque (ressemblance {likeness:.0%}) : autre édition ?",
            )
        if new.cover and not old.cover:
            return "remplacer", "même texte, avec une couverture que l'ancien n'a pas"
        if old.cover and not new.cover:
            return "poubelle", "même texte, mais sans la couverture de la version de la bibliothèque"
        if new.chars and old.chars and new.chars > old.chars * MORE_TEXT:
            return "remplacer", f"texte plus complet ({new.chars:,} lettres contre {old.chars:,})".replace(",", " ")
        if new.chars and old.chars and new.chars < old.chars / MORE_TEXT:
            return "poubelle", "texte moins complet que celui de la bibliothèque"
        if new.opf > old.opf * RICHER_METADATA:
            return "remplacer", "même texte, métadonnées plus complètes"
        return "poubelle", "même texte, pas de meilleure qualité"
    if new.size >= old.size * BIGGER_FILE:
        return (
            "remplacer",
            f"fichier plus gros ({fmt_size(new.size)} contre {fmt_size(old.size)}) : meilleure qualité probable",
        )
    return "poubelle", f"pas plus gros que celui de la bibliothèque ({fmt_size(new.size)} contre {fmt_size(old.size)})"


def fmt_size(n: int) -> str:
    return f"{n / 1e6:.1f} Mo" if n >= 1e6 else f"{max(1, round(n / 1e3))} Ko"


def inbox_quality(p: dict) -> tuple:
    """Among several files of the same book in the inbox, the one to keep."""
    return (
        bool(p.get("cover")),
        p.get("chars") or 0,
        p.get("opf") or 0,
        p.get("pages") or 0,
        p.get("pixels") or 0,
        p["size"],
    )


# ------------------------------------------------------------------------------------------------ analysis
def manifest_db() -> sqlite3.Connection:
    return enrich_api.manifest()


def final_names(local_title: str, local_author: str | None, res: enrich.Result) -> tuple[str, str | None, dict | None]:
    """The title and author to match on: the ones found online when sure enough, else the file's own."""
    best = res.best
    if best and best.confidence >= enrich.SURE_ENOUGH and best.title:
        author = clean_author(best.authors[0]) if best.authors else local_author
        meta = {
            "title": best.title, "authors": best.authors, "year": best.year, "publisher": best.publisher,
            "isbn": best.isbn or res.info.isbn, "language": best.language, "source": best.source,
            "confidence": round(best.confidence, 2),
        }  # fmt: skip
        return best.title, author, meta
    return local_title, local_author, None


def analyse_file(lib, man, cfg, http, keys, path: Path, online: bool, known_sha: dict[str, str]) -> dict:
    ext = manual_zip.ext_of(path)
    size = path.stat().st_size
    if ext == ".epub" and (problem := epub_problem(path)):  # before hashing: a fake can weigh gigabytes
        return {
            "path": str(path), "name": path.name, "ext": ext, "size": size, "sha1": "", "title": title_from_filename(path.name),
            "author": None, "meta": None, "decision": problem[0], "reason": problem[1], "category": "", "existing": None,
            "attach_to": None,
        }  # fmt: skip
    JOB["step"] = "calcul de l'empreinte du fichier"
    sha = sha1_of(path)
    JOB["step"] = "lecture des métadonnées du fichier"
    author, title = local_metadata(path, ext)
    if ext in COMIC_EXTENSIONS:  # ComicInfo.xml names the series, the volume and the writer
        local = identifiers.extract(path)
        author, title = local.author, local.title
    title = title or title_from_filename(path.name)
    author = clean_author(author) if author else None
    item = {
        "path": str(path), "name": path.name, "ext": ext, "size": size, "sha1": sha, "title": title, "author": author,
        "meta": None, "decision": "importer", "reason": "", "category": "", "existing": None, "attach_to": None,
    }  # fmt: skip

    local_title, local_author = title, author
    if online:  # metadata completed where the book lies, before anything else
        row = man.execute("SELECT status, confidence FROM enrichment WHERE sha1 = ?", (sha,)).fetchone()
        res = None
        if row is None:  # a book searched before (even without result) is not searched again: a stopped run resumes
            JOB["step"] = "recherche des métadonnées en ligne"
            res = enrich.enrich_file(http, path, title, author, keys)
            enrich.save(man, sha, res)
        else:
            res = enrich.Result()
            stored = man.execute(
                "SELECT title, authors, year, publisher, isbn, language, source, confidence FROM enrichment WHERE sha1 = ?",
                (sha,),
            ).fetchone()
            if stored and stored["title"]:
                res.best = Candidate(
                    source=stored["source"] or "", kind="book", title=stored["title"], authors=json.loads(stored["authors"] or "[]"),
                    year=stored["year"], publisher=stored["publisher"], isbn=stored["isbn"], language=stored["language"],
                    confidence=stored["confidence"] or 0,
                )  # fmt: skip
        title, author, item["meta"] = final_names(title, author, res)
        item["title"], item["author"] = title, author
    local = (local_author, local_title)

    if man.execute("SELECT 1 FROM hidden_files WHERE sha1 = ?", (sha,)).fetchone():
        item.update(decision="poubelle", reason="déjà écarté auparavant (fichier masqué de la bibliothèque)")
        return item
    exact = lib.execute(
        "SELECT f.path, w.title FROM files f JOIN works w ON w.id = f.work_id WHERE f.sha1 = ?", (sha,)
    ).fetchone()
    if exact:
        item.update(
            decision="poubelle",
            reason="identique à un fichier de la bibliothèque",
            existing={"path": exact[0], "title": exact[1]},
        )
        return item
    if sha in known_sha:
        item.update(decision="poubelle", reason=f"identique à un autre fichier du dossier ({known_sha[sha]})")
        return item
    known_sha[sha] = path.name

    comic = None
    if ext in COMIC_EXTENSIONS:
        JOB["step"] = "lecture des pages de la BD"
        comic = describe(path, size)
        item["pages"], item["pixels"] = comic.pages, comic.pixels
        if not comic.pages:
            item.update(
                decision="verifier",
                reason=short_reason(path) or "archive illisible ou sans page (téléchargement incomplet ?)",
            )
            return item
    JOB["step"] = "recherche dans la bibliothèque"
    matches = find_matches(lib, author, title)
    if not matches and item["meta"]:  # the library may know the book under the name of its file
        matches = find_matches(lib, *local)
    item["category"] = suggest_category(lib, cfg, path, ext, author_key(author), matches)
    if not matches:
        item["reason"] = "aucun livre semblable dans la bibliothèque"
        return item
    top = matches[0]
    same = top["kind"] == "same" or is_unknown(author)  # no author to disagree with: the same title is the same book
    item["attach_to"] = top["id"]
    item["existing"] = {"work_id": top["id"], "title": top["title"], "author": top["author"], "exts": top["exts"]}
    if ext not in top["exts"]:
        if same:
            item.update(
                decision="autre_format",
                reason=f"« {top['title']} » existe en {', '.join(e[1:] for e in top['exts'])} seulement",
            )
        else:
            item.update(
                decision="verifier",
                reason=f"titre proche de « {top['title']} » ({top['author'] or 'auteur inconnu'}), auteur différent",
            )
        return item
    olds = lib.execute(
        "SELECT id, path, size, sha1 FROM files WHERE work_id = ? AND ext = ? ORDER BY size DESC", (top["id"], ext)
    ).fetchall()
    old = next((o for o in olds if Path(o["path"]).is_file()), None)
    if old is None:
        item.update(
            decision="verifier", reason="le fichier de la bibliothèque est introuvable (disque ou Dropbox pas prêt ?)"
        )
        return item
    item["existing"] |= {"file_id": old["id"], "path": old["path"], "size": old["size"]}
    if not same and abs(old["size"] - size) > SAME_SIZE * max(old["size"], size):
        item.update(
            decision="verifier",
            reason=f"titre proche de « {top['title']} » ({top['author'] or 'auteur inconnu'}) mais auteur et taille différents",
        )
        return item
    JOB["step"] = "téléchargement des fichiers Dropbox en ligne seulement"
    for label, where in (("de la bibliothèque", Path(old["path"])), ("du dossier à importer", path)):
        if not available(where):
            item.update(
                decision="verifier",
                reason=f"le fichier {label} est en ligne seulement et Dropbox ne l'a pas téléchargé "
                "(le rendre disponible hors connexion, puis relancer)",
            )
            return item
    JOB["step"] = "comparaison de la qualité avec la version de la bibliothèque"
    new_pack = comic or describe(path, size)
    item["pages"], item["pixels"] = new_pack.pages, new_pack.pixels
    old_pack = describe(Path(old["path"]), old["size"])
    item["cover"], item["chars"], item["opf"] = new_pack.cover, new_pack.chars, new_pack.opf
    item["decision"], item["reason"] = compare(new_pack, old_pack)
    return item


COPY_SUFFIX = re.compile(
    r"(?:\s*[-_.]?\s*(?:\(\d{1,2}\)|\[\d{1,2}\]|copie(?:\s*\d+)?|copy(?:\s*\d+)?))+$", re.IGNORECASE
)


def without_copy_number(title: str) -> str:
    """'Dune (1)', 'Dune - copie 2' -> 'Dune', for grouping files that are copies of each other."""
    stripped = COPY_SUFFIX.sub("", title).strip()
    return stripped if len(stripped) >= 3 else title  # a bare trailing number is a volume, never a copy


def duplicate_key(it: dict) -> tuple:
    plain = re.sub(r"\W+", " ", without_copy_number(it["title"] or "").lower()).strip()
    return (author_key(it["author"]), plain, it["ext"])


def settle_inbox_duplicates(items: list[dict]) -> int:
    """Several files of one book (same format) to bring in at once: only the best goes on, the others go to the bin.
    The groups are kept in `it["group"]` (on every member) for the report."""
    groups: dict[tuple, list[dict]] = {}
    for it in items:
        key = duplicate_key(it)
        if it["decision"] in MOVES and key[1]:
            groups.setdefault(key, []).append(it)
    demoted = 0
    for same in groups.values():
        if len(same) < 2:
            continue
        best = max(same, key=inbox_quality)
        for it in same:
            it["group"] = best["name"]
            if it is not best:
                demoted += 1
                it.update(
                    decision="poubelle",
                    reason=f"un meilleur fichier du même livre est dans le dossier : {best['name']}",
                )
    return demoted


MAX_UNPACKED = 8 * 1024**3  # refuse an archive that would unfold into more than this (zip bombs)


def safe_member(name: str) -> Path | None:
    """The sub-path of an archive member inside the folder it is unpacked to, or None when it would escape it."""
    parts = [p for p in Path(name).parts if p not in ("", ".")]
    if not parts or ".." in parts or Path(name).is_absolute():
        return None
    return Path(*parts)


def unpack_archive(inbox: Path, archive: Path) -> dict:
    """Unfold the books of a zip into `<archive name>/` next to it, then park the zip in `<inbox>_traites/archives/`.
    Only book files are taken out; nothing is overwritten and nothing is deleted."""
    row = {"name": archive.name, "books": 0, "error": ""}
    target = archive.with_suffix("")
    try:
        with zipfile.ZipFile(archive) as zf:
            wanted = [i for i in zf.infolist() if not i.is_dir() and manual_zip.ext_of(i.filename) in BOOK_EXTENSIONS]
            if sum(i.file_size for i in wanted) > MAX_UNPACKED:
                raise ValueError("archive trop volumineuse une fois dépliée")
            for info in wanted:
                sub = safe_member(info.filename)
                if sub is None or sub.name.startswith("."):
                    continue
                dest = target / sub
                if dest.exists():
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, dest.open("wb") as out:
                    shutil.copyfileobj(src, out)
                row["books"] += 1
        park(inbox, archive, "archives")
    except (zipfile.BadZipFile, RuntimeError, ValueError, OSError) as exc:  # RuntimeError: password protected
        row["error"] = str(exc) or type(exc).__name__
    return row


def unpack_archives(inbox: Path) -> list[dict]:
    return [
        unpack_archive(inbox, p)
        for p in sorted(inbox.rglob("*.zip"))
        if p.is_file()
        and not p.name.startswith(".")
        and not manual_zip.is_bundle_name(p.name)  # a manual in sections is a book, not an archive of books
        and PARKING not in p.relative_to(inbox).parts
    ]


def ignored_files(inbox: Path) -> list[dict]:
    """Files of the inbox that are not books, with the reason, so that the count of the folder adds up."""
    out = []
    for p in sorted(inbox.rglob("*")):
        if not p.is_file() or p.name.startswith(".") or PARKING in p.relative_to(inbox).parts:
            continue
        ext = manual_zip.ext_of(p)
        if ext in BOOK_EXTENSIONS:
            continue
        if ext == ".crdownload":
            why = "téléchargement interrompu (incomplet)"
        elif ext in (".zip", ".rar", ".7z"):
            why = "archive non dépliée" + (" (seul le zip est géré)" if ext != ".zip" else "")
        elif len(ext) > 8 or " " in ext:
            why = "pas d'extension reconnaissable (nom collé à la taille ou à la date ?)"
        else:
            why = f"format non géré ({ext or 'sans extension'})"
        out.append({"name": p.name, "size": p.stat().st_size, "why": why})
    return out


def start(kind: str, work) -> None:
    with LOCK:
        if JOB["running"]:
            raise HTTPException(409, "Une opération est déjà en cours")
        JOB.update(
            copy.deepcopy(FRESH_JOB)
            | {"running": True, "phase": kind, "stage": "Démarrage", "started": time.monotonic()}
        )
    threading.Thread(target=work, daemon=True).start()


def report_dir(inbox: Path) -> Path:
    folder = processed_dir(inbox, "rapports")
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def write_report(inbox: Path, kind: str, text: str) -> str:
    path = report_dir(inbox) / f"import-{datetime.now():%Y%m%d-%H%M%S}-{kind}.md"
    path.write_text(text, encoding="utf-8")
    return str(path)


def analysis_report(
    inbox: Path,
    items: list[dict],
    online: bool,
    seconds: float,
    ignored: list[dict],
    unpacked: list[dict],
    moved: int = 0,
) -> str:
    counts = Counter(i["decision"] for i in items)
    out = [
        f"# Import : analyse de {inbox.name}",
        "",
        f"*{datetime.now():%d/%m/%Y %H:%M}, {len(items)} livre(s) examiné(s) en {seconds / 60:.1f} min. "
        + (
            f"{moved} livre(s) déjà importés ou rangés au fur et à mesure (rapport « applique »)."
            if moved
            else "Aucun livre n'a été déplacé."
        )
        + "*",
        "",
    ]
    if unpacked:
        out += [
            f"## Archives dépliées ({len(unpacked)})",
            "",
            "*Le zip est rangé dans `"
            + inbox.name
            + "_traites/archives`, ses livres sont dans un dossier du même nom.*",
            "",
        ]
        out += [
            f"- `{u['name']}` : " + (f"erreur, {u['error']}" if u["error"] else f"{u['books']} livre(s) extrait(s)")
            for u in unpacked
        ]
        out.append("")
    if ignored:
        out += [
            f"## Fichiers ignorés ({len(ignored)})",
            "",
            f"*{len(items)} livre(s) analysé(s) + {len(ignored)} fichier(s) qui ne sont pas des livres lisibles = {len(items) + len(ignored)} fichiers.*",
            "",
        ]
        out += [f"- `{i['name']}` · {fmt_size(i['size'])} : {i['why']}" for i in ignored]
        out.append("")
    out += ["| Décision | Livres |", "|---|---|", *[f"| {DECISIONS[k]} | {counts.get(k, 0)} |" for k in DECISIONS], ""]
    if online:
        found = sum(1 for i in items if i["meta"])
        out += [f"Métadonnées complétées en ligne pour **{found}** livre(s) sur {len(items)}.", ""]
    dups = [
        i
        for i in items
        if i.get("group") or "autre fichier du dossier" in i["reason"] or "meilleur fichier du même" in i["reason"]
    ]
    if dups:
        out += [f"## Doublons dans le dossier ({len(dups)})", ""]
        for i in sorted(dups, key=lambda x: (x.get("group") or "", x["name"])):
            kept = "gardé" if i["decision"] in MOVES else "écarté"
            out.append(
                f"- `{i['name']}` · {fmt_size(i['size'])} · {kept} : {i['reason'] or 'meilleur exemplaire du groupe'}"
            )
        out.append("")
    for key, label in DECISIONS.items():
        rows = [i for i in items if i["decision"] == key]
        if not rows:
            continue
        out += [f"## {label} ({len(rows)})", ""]
        for i in sorted(rows, key=lambda x: (x["author"] or "", x["title"])):
            who = f" — {i['author']}" if i["author"] else ""
            old = (
                f" (bibliothèque : {fmt_size(i['existing']['size'])})"
                if i.get("existing") and i["existing"].get("size")
                else ""
            )
            out.append(f"- **{i['title']}**{who} · `{i['name']}` · {fmt_size(i['size'])}{old} : {i['reason']}")
        out.append("")
    return "\n".join(out)


def log_failure(path: Path) -> None:
    """Keep the traceback of a failed book in the data folder (import-erreurs.log), for whoever has to find the cause."""
    _, man, _ = paths()
    with (man.parent / "import-erreurs.log").open("a", encoding="utf-8") as fh:
        fh.write(f"--- {datetime.now():%Y-%m-%d %H:%M:%S} {path}\n{traceback.format_exc()}\n")


def save_plan() -> None:
    _, man, _ = paths()
    (man.parent / "import-plan.json").write_text(json.dumps(PLAN), encoding="utf-8")


class AnalyseRequest(BaseModel):
    online: bool = True
    live: bool = False  # do each decision as soon as the book is analysed, without a look at the plan first


@router.post("/analyse")
def analyse(body: AnalyseRequest) -> dict:
    inbox = inbox_dir()
    if not inbox.is_dir():
        raise HTTPException(404, f"Dossier introuvable : {inbox}")

    def work() -> None:
        began = time.monotonic()
        man = manifest_db()
        try:
            lib, cfg = library_rw(), structure_cfg()
            stored = settings.load_keys()
            keys = {
                "google": stored.get("googlebooks", ""),
                "openalex": stored.get("openalex", ""),
                "comicvine": stored.get("comicvine", ""),
            }
            http = enrich_api.make_http()
            JOB.update(stage="Dépliage des archives zip", step=str(inbox))
            unpacked = unpack_archives(inbox)
            JOB.update(stage="Lecture du dossier", step=str(inbox))
            files = inbox_books(inbox)
            ignored = ignored_files(inbox)
            JOB.update(total=len(files), ignored=len(ignored), stage="Analyse des livres", step="")
            items: list[dict] = []
            known: dict[str, str] = {}
            counts: Counter = Counter()
            moved: list[tuple[dict, str, str]] = []
            for n, path in enumerate(files, 1):
                if JOB["stop"]:
                    break
                JOB.update(done=n - 1, current=path.name, elapsed=time.monotonic() - began)
                try:
                    items.append(analyse_file(lib, man, cfg, http, keys, path, body.online, known))
                    done = items[-1]
                    if body.live:
                        JOB["step"] = "import du livre"
                        try:
                            outcome, detail = apply_item(inbox, done)
                        except Exception as exc:  # noqa: BLE001 - one book in trouble must not stop the whole run
                            log_failure(path)
                            outcome, detail = "error", f"{exc.__class__.__name__} : {exc}"
                        moved.append((done, outcome, detail))
                        if outcome == "done":
                            done["applied"] = True
                            JOB["moved"] += 1
                        else:
                            done["reason"] += f" [{detail}]"
                    counts[done["decision"]] += 1
                    JOB["counts"] = dict(counts)
                    if "autre fichier du dossier" in done["reason"]:
                        JOB["dups_inbox"] += 1
                    JOB["recent"] = [
                        {
                            "name": path.name,
                            "title": done["title"],
                            "decision": done["decision"],
                            "reason": done["reason"],
                        },
                        *JOB["recent"],
                    ][:12]
                except Exception as exc:  # noqa: BLE001 - the book is set aside with the reason, the run goes on
                    log_failure(path)
                    items.append({"path": str(path), "name": path.name, "ext": manual_zip.ext_of(path), "size": 0, "sha1": "", "title": path.stem,
                                  "author": None, "meta": None, "decision": "verifier", "reason": f"erreur pendant l'analyse : {exc.__class__.__name__} {exc}", "category": "",
                                  "existing": None, "attach_to": None})  # fmt: skip
            JOB.update(done=len(items), stage="Recherche des copies entre les livres du dossier", step="", current="")
            JOB["dups_inbox"] += settle_inbox_duplicates([i for i in items if not i.get("applied")])
            JOB.update(stage="Écriture du rapport")
            PLAN.update(
                ignored=ignored,
                unpacked=unpacked,
                items=[i for i in items if not i.get("applied")],
                made_at=datetime.now().isoformat(timespec="seconds"),
                inbox=str(inbox),
            )
            PLAN["report"] = write_report(
                inbox,
                "analyse",
                analysis_report(inbox, items, body.online, time.monotonic() - began, ignored, unpacked, len(moved)),
            )
            if moved:
                prune_empty(inbox)
                write_report(inbox, "applique", apply_report(inbox, moved, time.monotonic() - began))
            save_plan()
        except Exception as exc:  # noqa: BLE001 - the page shows the reason instead of a silent stop
            JOB["error"] = f"{exc.__class__.__name__} : {exc}"
            log_failure(inbox)
        finally:
            man.close()
            JOB.update(
                running=False, stopping=False, elapsed=time.monotonic() - began, stage="Terminé", step="", current=""
            )

    start("analyse", work)
    return {"started": True}


@router.post("/cancel")
def cancel() -> dict:
    JOB["stop"] = True
    JOB["stopping"] = JOB["running"]
    return {"stopping": JOB["running"]}


@router.get("/status")
def status() -> dict:
    counts = Counter(i["decision"] for i in PLAN["items"])
    return {
        **JOB,
        "elapsed": time.monotonic() - JOB["started"] if JOB["running"] else JOB["elapsed"],
        "plan_counts": dict(counts),
        "plan": len(PLAN["items"]),
        "made_at": PLAN["made_at"],
        "report": PLAN["report"],
    }


@router.get("/plan")
def plan() -> dict:
    return {"items": PLAN["items"], "decisions": DECISIONS, "report": PLAN["report"]}


@router.get("/report")
def report() -> dict:
    path = Path(PLAN["report"]) if PLAN["report"] else None
    if path is None or not path.is_file():
        raise HTTPException(404, "Pas encore de rapport")
    return {"path": str(path), "markdown": path.read_text(encoding="utf-8")}


class Decide(BaseModel):
    path: str
    decision: str


@router.post("/decide")
def decide(body: Decide) -> dict:
    """Change the decision of one file before applying (importer, poubelle, or leave it in the folder)."""
    if body.decision not in DECISIONS:
        raise HTTPException(422, "Décision inconnue")
    for it in PLAN["items"]:
        if it["path"] == body.path:
            it["decision"] = body.decision
            it["reason"] = (it["reason"] + " ").split(" [")[0] + " [choix manuel]"
            save_plan()
            return {"ok": True}
    raise HTTPException(404, "Fichier absent du plan")


# ------------------------------------------------------------------------------------------------ applying
def discard_audio(inbox: Path, src: Path) -> tuple[str, str]:
    """Audiobooks are not wanted: they go to the Mac's trash (still recoverable there)."""
    where = park(inbox, src, "audio")
    if mac_trash() in where.parents:
        return "done", "livre audio mis à la corbeille du Mac"
    return "done", "livre audio rangé dans _traites/audio (la corbeille n'est pas accessible)"


def apply_item(inbox: Path, it: dict) -> tuple[str, str]:
    """Do one decision. Returns (outcome, detail); outcome is done, left or error."""
    src = Path(it["path"])
    if not src.is_file():
        return "error", "fichier disparu du dossier"
    if it["decision"] == "verifier":
        shelve(inbox, src, it["reason"])
        return "done", "rangé dans le dossier « à vérifier »"
    if it["decision"] == "audio":
        return discard_audio(inbox, src)
    if it["decision"] == "poubelle":
        if (
            it["existing"]
            and it["existing"].get("path")
            and "identique" in it["reason"]
            and not Path(it["existing"]["path"]).is_file()
        ):
            return "left", "la copie de la bibliothèque est introuvable : le fichier reste dans le dossier"
        where = park(inbox, src, "poubelle")
        return "done", "mis à la corbeille du Mac" if mac_trash() in where.parents else "rangé dans _traites/poubelle"
    if sha1_of(src) != it["sha1"]:
        return "error", "le fichier a changé depuis l'analyse"
    category = it["category"] or "_A-classer"
    item = ImportItem(
        path=it["path"],
        sha1=it["sha1"],
        category=category,
        title=it["title"],
        author=it["author"],
        attach_to=it["attach_to"],
    )
    result = commit(ImportRequest(items=[item]))["results"][0]
    if result["status"] == "error":
        return "error", result["detail"]
    if result["status"] == "skipped":  # already there under the same hash: the original just leaves the inbox
        if src.is_file():
            park(inbox, src, "poubelle")
        return "done", result["detail"]
    if it["decision"] == "remplacer" and it["existing"] and it["existing"].get("file_id"):
        hide(HideBody(file_id=it["existing"]["file_id"]))  # the old file stays on the disk, back in /doublons
    if it.get("meta") and it["meta"]["confidence"] >= enrich.SURE_ENOUGH:
        enrich_api.decide_sha1s([it["sha1"]], "accepted")
    return "done", "importé" if it["decision"] != "remplacer" else "importé, l'ancienne version est masquée"


def apply_report(inbox: Path, rows: list[tuple[dict, str, str]], seconds: float) -> str:
    counts = Counter((it["decision"], outcome) for it, outcome, _ in rows)
    out = [
        f"# Import : résultat pour {inbox.name}",
        "",
        f"*{datetime.now():%d/%m/%Y %H:%M}, {len(rows)} livre(s) traité(s) en {seconds / 60:.1f} min.*",
        "",
        "| Décision | Fait | Laissé | Erreur |",
        "|---|---|---|---|",
    ]
    out += [
        f"| {DECISIONS[k]} | {counts.get((k, 'done'), 0)} | {counts.get((k, 'left'), 0)} | {counts.get((k, 'error'), 0)} |"
        for k in DECISIONS
    ]
    out += [
        "",
        "Les fichiers traités ont quitté le dossier : les originaux sont dans la **corbeille du Mac** (récupérables",
        "tant que vous ne la videz pas), les livres importés dans la bibliothèque. Une version remplacée reste sur le",
        "disque, masquée de la bibliothèque (page Doublons pour la rétablir).",
        "",
    ]
    for outcome, title in (("error", "Erreurs"), ("left", "Laissés dans le dossier"), ("done", "Faits")):
        sel = [r for r in rows if r[1] == outcome]
        if sel:
            out += [f"## {title} ({len(sel)})", ""]
            out += [
                f"- **{it['title']}** · `{it['name']}` · {DECISIONS[it['decision']]} : {detail}"
                for it, _, detail in sel
            ]
            out.append("")
    return "\n".join(out)


@router.post("/apply")
def apply() -> dict:
    inbox = inbox_dir()
    if not PLAN["items"]:
        raise HTTPException(409, "Aucune analyse à appliquer : lancez d'abord l'analyse")
    if not library_dir().parent.is_dir():
        raise HTTPException(503, f"Disque de la bibliothèque absent : {library_dir().parent}")

    def work() -> None:
        began = time.monotonic()
        rows: list[tuple[dict, str, str]] = []
        try:
            todo = list(PLAN["items"])
            JOB.update(total=len(todo), stage="Déplacement des livres")
            counts: Counter = Counter()
            for n, it in enumerate(todo, 1):
                if JOB["stop"]:
                    break
                JOB.update(
                    done=n - 1,
                    current=it["name"],
                    step=DECISIONS.get(it["decision"], ""),
                    elapsed=time.monotonic() - began,
                )
                try:
                    outcome, detail = apply_item(inbox, it)
                except (OSError, sqlite3.Error, ValueError) as exc:
                    outcome, detail = "error", str(exc)
                rows.append((it, outcome, detail))
                counts[it["decision"] if outcome == "done" else "error"] += 1
                JOB["counts"] = dict(counts)
                JOB["recent"] = [
                    {"name": it["name"], "title": it["title"], "decision": it["decision"], "reason": detail},
                    *JOB["recent"],
                ][:12]
                if outcome == "done":
                    it["applied"] = True
            JOB["done"] = len(rows)
            PLAN["items"] = [i for i in PLAN["items"] if not i.get("applied")]
            prune_empty(inbox)
            PLAN["report"] = write_report(inbox, "applique", apply_report(inbox, rows, time.monotonic() - began))
            save_plan()
        except Exception as exc:  # noqa: BLE001
            JOB["error"] = f"{exc.__class__.__name__} : {exc}"
            log_failure(inbox)
        finally:
            JOB.update(
                running=False, stopping=False, elapsed=time.monotonic() - began, stage="Terminé", step="", current=""
            )

    start("apply", work)
    return {"started": True}
