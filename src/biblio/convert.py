"""Prepare a book for a device that does not read its format (converted once, kept in the cache by SHA1).

MOBI/AZW3 become EPUB (the reMarkable reads no MOBI, the Kobo no AZW3), DJVU becomes PDF (neither reads DJVU) and a
manual in sections (.manuel.zip) becomes one PDF with a bookmark per section.
"""

import shutil
import subprocess
from pathlib import Path

from biblio import manual_zip
from biblio.mobi_reader import cache_path, to_epub

CONVERSIONS = {
    (".mobi", "remarkable"): ".epub",
    (".azw3", "remarkable"): ".epub",
    (".azw3", "kobo"): ".epub",
    (".djvu", "remarkable"): ".pdf",
    (".djvu", "kobo"): ".pdf",
    (manual_zip.EXT, "remarkable"): ".pdf",
    (manual_zip.EXT, "kobo"): ".pdf",
}
DJVU_TIMEOUT = 900  # a 600-page scan takes a few minutes to turn into a PDF


class ConvertError(Exception):
    """The conversion failed; the message is meant for the user."""


def target_for(ext: str, kind: str) -> str | None:
    """The format a device of this kind can read instead of `ext`, if a conversion exists."""
    return CONVERSIONS.get((ext, kind))


def djvu_to_pdf(source: Path, target: Path) -> Path:
    if target.is_file():
        return target
    if not shutil.which("ddjvu"):
        raise ConvertError(
            "djvulibre n'est pas installé (brew install djvulibre ; sous Fedora : dnf install djvulibre)."
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".part")
    try:
        done = subprocess.run(  # noqa: S603
            ["ddjvu", "-format=pdf", str(source), str(tmp)], capture_output=True, timeout=DJVU_TIMEOUT, check=False
        )
    except subprocess.TimeoutExpired as exc:
        tmp.unlink(missing_ok=True)
        raise ConvertError("Ce livre DJVU met trop de temps à être converti en PDF.") from exc
    if done.returncode != 0 or not tmp.is_file():
        tmp.unlink(missing_ok=True)
        raise ConvertError("Ce livre DJVU est illisible : conversion en PDF impossible.")
    tmp.replace(target)
    return target


def prepare(source: Path, sha1: str, title: str, target_ext: str, data: Path) -> Path:
    """Path of the book in `target_ext` (converted if needed, then reused)."""
    ext = manual_zip.ext_of(source)
    if ext == target_ext:
        return source
    try:
        if target_ext == ".epub" and ext in (".mobi", ".azw3"):
            return to_epub(source, title, cache_path(data, sha1))
        if target_ext == ".pdf" and ext == ".djvu":
            return djvu_to_pdf(source, manual_zip.convert_target(data, sha1))
        if target_ext == ".pdf" and ext == manual_zip.EXT:
            return manual_zip.to_pdf(source, manual_zip.convert_target(data, sha1))
    except ConvertError:
        raise
    except Exception as exc:  # noqa: BLE001 - protected or damaged books must give a readable message
        raise ConvertError(f"Conversion impossible ({exc.__class__.__name__}).") from exc
    raise ConvertError(f"Pas de conversion de {ext} vers {target_ext}.")
