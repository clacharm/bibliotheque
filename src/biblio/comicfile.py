"""What can be told about a comic archive (.cbz, .cbr) to compare two copies: page count and page size.

A .cbz is a zip; a .cbr is a rar (sometimes a zip in disguise), read through `bsdtar` like for the covers.
"""

import io
import shutil
import subprocess
import zipfile
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from biblio.covers import IMAGE_SUFFIXES, natural_key

TIMEOUT = 120


@dataclass
class ComicPack:
    pages: int = 0  # image files in the archive; 0: unreadable, empty or not a comic
    pixels: int = 0  # width x height of a page in the middle of the book (0: not measured)


def page_names(names: list[str]) -> list[str]:
    pages = [n for n in names if n.lower().endswith(IMAGE_SUFFIXES) and "__MACOSX" not in n and "/." not in n]
    return sorted(pages, key=natural_key)


def measure(raw: bytes) -> int:
    try:
        with Image.open(io.BytesIO(raw)) as img:
            return img.width * img.height  # the header only: the page is not decoded
    except (UnidentifiedImageError, OSError, ValueError):
        return 0


def read(path: Path) -> ComicPack:
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as zf:
                pages = page_names(zf.namelist())
                return ComicPack(len(pages), measure(zf.read(pages[len(pages) // 2])) if pages else 0)
        if not shutil.which("bsdtar"):
            return ComicPack()
        listing = subprocess.run(
            ["bsdtar", "-tf", str(path)], capture_output=True, text=True, timeout=TIMEOUT, check=False
        ).stdout.splitlines()
        pages = page_names(listing)
        if not pages:
            return ComicPack()
        raw = subprocess.run(
            ["bsdtar", "-xOf", str(path), pages[len(pages) // 2]], capture_output=True, timeout=TIMEOUT, check=False
        ).stdout
        return ComicPack(len(pages), measure(raw))
    except (OSError, zipfile.BadZipFile, subprocess.TimeoutExpired, KeyError, IndexError):
        return ComicPack()
