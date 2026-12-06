"""Read DJVU books page by page with djvulibre (`djvused` counts the pages, `ddjvu` draws one of them).

Nothing is converted or cached as a whole: a page is drawn when the reader asks for it, so opening a 600-page scan is
instant. djvulibre is a separate tool (`brew install djvulibre`, `dnf install djvulibre`).
"""

import io
import re
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

from PIL import Image

TIMEOUT = 120
PAGE_BOX = "1800x2400"  # a page is drawn to fit this box: a 300 dpi scan would be far too heavy for a screen
MISSING = "djvulibre n'est pas installé (brew install djvulibre ; sous Fedora : dnf install djvulibre)."


class DjvuError(Exception):
    """The book cannot be read; the message is meant for the reader."""


def available() -> bool:
    return bool(shutil.which("ddjvu") and shutil.which("djvused"))


def _run(args: list[str]) -> bytes:
    if not available():
        raise DjvuError(MISSING)
    try:
        done = subprocess.run(args, capture_output=True, timeout=TIMEOUT, check=False)  # noqa: S603
    except subprocess.TimeoutExpired as exc:
        raise DjvuError("Ce livre met trop de temps à s'afficher.") from exc
    if done.returncode != 0:
        raise DjvuError("Ce fichier DJVU est illisible.")
    return done.stdout


@lru_cache(maxsize=64)
def page_count(path: str, mtime: float) -> int:
    """Number of pages; `mtime` only makes the cache notice a changed file."""
    out = _run(["djvused", "-e", "n", path]).decode(errors="replace").strip()
    if not re.fullmatch(r"\d+", out) or int(out) < 1:
        raise DjvuError("Ce fichier DJVU est illisible.")
    return int(out)


def render_page(path: Path, n: int) -> tuple[bytes, str]:
    """Page `n` (from 0) as (image bytes, media type): PNG for black-and-white scans, JPEG for colour."""
    raw = _run(["ddjvu", "-format=pnm", f"-page={n + 1}", f"-size={PAGE_BOX}", str(path)])
    try:
        image = Image.open(io.BytesIO(raw))
        image.load()
    except OSError as exc:
        raise DjvuError("Cette page ne peut pas être dessinée.") from exc
    out = io.BytesIO()
    if image.mode in ("1", "L"):
        image.save(out, "PNG", optimize=True)
        return out.getvalue(), "image/png"
    image.convert("RGB").save(out, "JPEG", quality=85)
    return out.getvalue(), "image/jpeg"
