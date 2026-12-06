"""Say what is wrong with a book file that does not open: empty, zeros, a web page saved instead of the book,
a zip cut short, damaged members, an EPUB without its container... Reads little: heads, tails and tables of contents."""

import posixpath
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from biblio.comicfile import page_names
from biblio.manual_zip import ext_of

CRC_LIMIT = 300 * 1000**2  # the members of bigger archives are not all read back
ZIP_END = b"PK\x05\x06"
AUDIO = (".mp3", ".m4a", ".m4b", ".ogg", ".opus", ".flac", ".wav", ".aac")
KINDS = {b"PK\x03\x04": "zip", b"Rar!": "rar", b"%PDF": "pdf", b"7z\xbc\xaf": "7z", b"AT&T": "djvu"}
EXPECTED = {
    ".epub": {"zip"},
    ".cbz": {"zip"},
    ".manuel.zip": {"zip"},
    ".cbr": {"rar", "zip"},
    ".pdf": {"pdf"},
    ".djvu": {"djvu"},
    ".mobi": {"mobi"},
    ".azw3": {"mobi"},
}
KIND_LABEL = {"zip": "une archive ZIP", "rar": "une archive RAR", "pdf": "un PDF", "7z": "une archive 7z", "djvu": "un DJVU",
              "mobi": "un livre Kindle", "html": "une page web (HTML)", "text": "du texte"}  # fmt: skip


def kind_of(head: bytes) -> str:
    for magic, kind in KINDS.items():
        if head.startswith(magic):
            return kind
    if head[60:68] == b"BOOKMOBI":
        return "mobi"
    low = head[:2048].lstrip().lower()
    if low.startswith((b"<!doctype html", b"<html")) or b"<html" in low or b"<head" in low:
        return "html"
    return ""


def html_title(head: bytes) -> str:
    found = re.search(rb"<title[^>]*>(.*?)</title>", head, re.IGNORECASE | re.DOTALL)
    return " ".join(found.group(1).decode("utf-8", "replace").split())[:80] if found else ""


def zip_problems(path: Path, ext: str, deep: bool = True) -> tuple[list[str], list[str]]:
    problems: list[str] = []
    facts: list[str] = []
    size = path.stat().st_size
    try:
        zf = zipfile.ZipFile(path)
    except zipfile.BadZipFile as exc:
        with path.open("rb") as fh:
            fh.seek(max(0, size - 70_000))
            if ZIP_END not in fh.read():
                problems.append(
                    "L'archive est coupée : la fin du fichier (son index) est absente. "
                    "Le téléchargement ou la copie s'est arrêté avant la fin."
                )
            else:
                problems.append(f"L'index de l'archive est illisible ({exc}).")
        problems.append("« Réparer » peut récupérer les pages encore lisibles dans une nouvelle copie.")
        return problems, facts
    with zf:
        names = zf.namelist()
        facts.append(f"{len(names)} fichiers dans l'archive")
        if deep and size <= CRC_LIMIT:
            damaged = []
            for info in zf.infolist():
                try:
                    with zf.open(info) as member:
                        while member.read(1 << 20):
                            pass
                except (zipfile.BadZipFile, OSError, EOFError, NotImplementedError, RuntimeError) as exc:
                    damaged.append(f"{info.filename} ({exc.__class__.__name__})")
            if damaged:
                shown = ", ".join(damaged[:4]) + (" …" if len(damaged) > 4 else "")
                problems.append(
                    f"{len(damaged)} fichier(s) abîmé(s) dans l'archive (données incomplètes ou corrompues) : {shown}"
                )
        if ext == ".epub":
            more, info = epub_problems(zf, names)
            problems += more
            facts += info
        elif ext in (".cbz", ".cbr"):
            pages = page_names(names)
            facts.append(f"{len(pages)} pages")
            if not pages:
                problems.append("Aucune image dans l'archive : ce n'est pas une BD (ou elle est vide).")
    return problems, facts


def epub_problems(zf: zipfile.ZipFile, names: list[str]) -> tuple[list[str], list[str]]:
    problems: list[str] = []
    low = {n.lower(): n for n in names}
    pages = [n for n in names if n.lower().endswith((".xhtml", ".html", ".htm"))]
    facts = [
        f"{len(pages)} pages de texte, {sum(n.lower().endswith(('.jpg', '.jpeg', '.png', '.gif', '.webp')) for n in names)} images"
    ]
    if "mimetype" not in low:
        facts.append("fichier « mimetype » absent (sans gravité pour la plupart des lecteurs)")
    elif zf.read(low["mimetype"]).strip() != b"application/epub+zip":
        facts.append("fichier « mimetype » inattendu")
    if "meta-inf/container.xml" not in low:
        problems.append(
            "Pas de META-INF/container.xml : ce n'est pas un EPUB complet (c'est peut-être un autre type d'archive)."
        )
        return problems, facts
    try:
        root = ET.fromstring(zf.read(low["meta-inf/container.xml"]))
        rootfile = next(e for e in root.iter() if e.tag.endswith("rootfile")).get("full-path") or ""
    except (ET.ParseError, StopIteration, KeyError):
        return [*problems, "META-INF/container.xml est illisible : l'EPUB ne dit pas où est son contenu."], facts
    if rootfile.lower() not in low:
        return [
            *problems,
            f"Le fichier de description « {rootfile} » annoncé par l'EPUB est absent de l'archive.",
        ], facts
    try:
        opf = ET.fromstring(zf.read(low[rootfile.lower()]))
    except ET.ParseError as exc:
        return [*problems, f"Le fichier de description {rootfile} est illisible (XML invalide : {exc})."], facts
    base = posixpath.dirname(rootfile)
    hrefs = [e.get("href") for e in opf.iter() if e.tag.endswith("}item") or e.tag == "item"]
    missing = [h for h in hrefs if h and posixpath.normpath(posixpath.join(base, h.split("#")[0])).lower() not in low
               and "%" not in h]  # fmt: skip
    if missing:
        shown = ", ".join(missing[:3]) + (" …" if len(missing) > 3 else "")
        problems.append(
            f"{len(missing)} fichier(s) annoncé(s) par l'EPUB manquent dans l'archive (livre incomplet) : {shown}"
        )
    audio = sum(n.lower().endswith(AUDIO) for n in names)
    if audio >= 3 and audio * 2 >= len(names) and not pages:
        problems.append(f"Livre audio déguisé en EPUB : {audio} fichiers audio et aucun texte.")
    elif not pages:
        problems.append("Aucune page de texte dans l'EPUB.")
    return problems, facts


def pdf_problems(path: Path) -> list[str]:
    with path.open("rb") as fh:
        fh.seek(max(0, path.stat().st_size - 2048))
        tail = fh.read()
    if b"%%EOF" not in tail:
        return [
            "La fin du PDF est absente (« %%EOF » manquant) : le fichier est coupé, le téléchargement est incomplet."
        ]
    return []


def diagnose(path: Path, deep: bool = True) -> dict:
    """`deep=False` skips reading every member back (fast pass over a whole library).
    {'ok', 'problems': [what is wrong, in French], 'facts': [neutral findings], 'kind': real content type}."""
    problems: list[str] = []
    facts: list[str] = []
    ext = ext_of(path)
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            head = fh.read(1 << 20)
    except OSError as exc:
        return {"ok": False, "problems": [f"Fichier illisible : {exc}"], "facts": [], "kind": ""}
    kind = kind_of(head)
    if size == 0:
        problems.append("Fichier vide (0 octet) : le téléchargement ou la synchronisation (Dropbox ?) a échoué.")
    elif head.count(0) == len(head):
        problems.append(
            "Le fichier ne contient que des zéros : la copie est vide (synchronisation Dropbox ou téléchargement raté)."
        )
    elif kind == "html":
        title = html_title(head)
        problems.append(
            f"Ce n'est pas un livre mais une page web enregistrée sous le nom {ext}"
            + (f" (« {title} »)" if title else "")
            + " : le site a renvoyé une erreur, une page de connexion ou un refus au lieu du fichier."
        )
    elif kind and kind not in EXPECTED.get(ext, {kind}):
        problems.append(
            f"L'extension dit {ext} mais le contenu est {KIND_LABEL.get(kind, kind)} : le fichier est mal nommé."
        )
        if kind == "rar" and ext == ".cbz":
            problems.append("« Convertir en CBZ » en fait une vraie BD CBZ.")
    elif not kind and ext in EXPECTED:
        problems.append(
            f"Le début du fichier ne ressemble à aucun format connu (attendu : {ext}) : contenu corrompu ou incomplet."
        )
    elif kind == "zip" and ext in (".epub", ".cbz", ".cbr"):
        problems, facts = zip_problems(path, ext, deep)
    elif kind == "pdf":
        problems = pdf_problems(path)
    elif kind == "rar":
        facts.append("archive RAR (lue avec bsdtar)")
    return {"ok": not problems, "problems": problems, "facts": facts, "kind": kind}


def short_reason(path: Path) -> str | None:
    """The first thing wrong with the file, or None when it looks fine."""
    found = diagnose(path)["problems"]
    return found[0] if found else None
