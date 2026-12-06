"""Cover thumbnails: the image embedded in an EPUB, the first page of a PDF (or of a manual's first section).

Covers are generated on demand and cached as small JPEGs (data/covers/<sha1>.jpg), so the
first display of a book costs a fraction of a second and every later one is a file read.
A file with no usable cover gets a `.none` marker so it is not re-examined on each request.
"""

import io
import posixpath
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import pypdfium2
from pdfbundle import Bundle, BundleError, is_bundle_name
from PIL import Image, ImageStat, UnidentifiedImageError

WIDTH, MAX_HEIGHT = 360, 540
NS_CONTAINER = {"c": "urn:oasis:names:tc:opendocument:xmlns:container"}
NS_OPF = "{http://www.idpf.org/2007/opf}"


def to_thumbnail(raw: bytes) -> bytes | None:
    try:
        img = Image.open(io.BytesIO(raw))
        img = img.convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError):
        return None
    if img.width < 60 or img.height < 60:  # a logo or spacer, not a cover
        return None
    if ImageStat.Stat(img.convert("L")).stddev[0] < 5:  # a blank page: the typographic cover looks better
        return None
    img.thumbnail((WIDTH, MAX_HEIGHT))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=82, optimize=True)
    return out.getvalue()


def epub_cover(path: Path) -> bytes | None:
    try:
        with zipfile.ZipFile(path) as zf:
            container = ElementTree.fromstring(zf.read("META-INF/container.xml"))
            root_file = container.find(".//c:rootfile", NS_CONTAINER)
            if root_file is None:
                return None
            opf_path = root_file.get("full-path", "")
            opf = ElementTree.fromstring(zf.read(opf_path))
            base = posixpath.dirname(opf_path)
            items = {i.get("id", ""): i for i in opf.iter(f"{NS_OPF}item")}
            href = None
            for item in items.values():  # EPUB 3: properties="cover-image"
                if "cover-image" in (item.get("properties") or ""):
                    href = item.get("href")
            if not href:  # EPUB 2: <meta name="cover" content="item-id">
                for meta in opf.iter(f"{NS_OPF}meta"):
                    if meta.get("name") == "cover" and meta.get("content") in items:
                        href = items[meta.get("content", "")].get("href")
            if not href:  # last resort: an image whose name says "cover"
                for item in items.values():
                    if (item.get("media-type") or "").startswith("image/") and "cover" in (
                        item.get("href") or ""
                    ).lower():
                        href = item.get("href")
                        break
            if not href:
                return None
            name = posixpath.normpath(posixpath.join(base, href.split("#")[0]))
            return to_thumbnail(zf.read(name))
    except (OSError, KeyError, zipfile.BadZipFile, ElementTree.ParseError, ValueError):
        return None


def pdf_cover(path: Path) -> bytes | None:
    with tempfile.TemporaryDirectory() as tmp:
        try:
            if shutil.which("pdftoppm"):
                subprocess.run(  # noqa: S603
                    ["pdftoppm", "-jpeg", "-f", "1", "-l", "1", "-scale-to", str(MAX_HEIGHT), str(path), f"{tmp}/p"],
                    capture_output=True, timeout=30, check=False,
                )  # fmt: skip
            elif shutil.which("qlmanage"):
                subprocess.run(  # noqa: S603
                    ["qlmanage", "-t", "-s", str(MAX_HEIGHT), "-o", tmp, str(path)],
                    capture_output=True, timeout=30, check=False,
                )  # fmt: skip
        except (subprocess.TimeoutExpired, OSError):
            return None
        pages = sorted(Path(tmp).iterdir())
        return to_thumbnail(pages[0].read_bytes()) if pages else None


IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".gif")


def natural_key(name: str) -> list:
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def first_image(names: list[str]) -> str | None:
    images = [n for n in names if n.lower().endswith(IMAGE_SUFFIXES) and "__MACOSX" not in n and "/." not in n]
    return min(images, key=natural_key) if images else None


def comic_cover(path: Path) -> bytes | None:
    """First page of a .cbz (zip) or .cbr (rar) archive; some .cbr files are really zips."""
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as zf:
                name = first_image(zf.namelist())
                return to_thumbnail(zf.read(name)) if name else None
        if not shutil.which("bsdtar"):
            return None
        listing = subprocess.run(  # noqa: S603
            ["bsdtar", "-tf", str(path)], capture_output=True, text=True, timeout=60, check=False
        ).stdout.splitlines()
        name = first_image(listing)
        if not name:
            return None
        raw = subprocess.run(  # noqa: S603
            ["bsdtar", "-xOf", str(path), name], capture_output=True, timeout=60, check=False
        ).stdout
        return to_thumbnail(raw)
    except (OSError, zipfile.BadZipFile, subprocess.TimeoutExpired, KeyError):
        return None


def bundle_cover(path: Path) -> bytes | None:
    """First page of the first section of a `.manuel.zip`, drawn from memory (the section is not written to disk)."""
    try:
        with Bundle(path) as bundle:
            if not bundle.parts:
                return None
            raw = bundle.read(bundle.parts[0].file)
        pdf = pypdfium2.PdfDocument(raw)
        try:
            page = pdf[0]
            image = page.render(scale=MAX_HEIGHT / max(page.get_size())).to_pil().convert("RGB")
        finally:
            pdf.close()
    except (BundleError, OSError, zipfile.BadZipFile, KeyError, ValueError, IndexError, pypdfium2.PdfiumError):
        return None
    out = io.BytesIO()
    image.save(out, "PNG")
    return to_thumbnail(out.getvalue())


def make_cover(path: Path, ext: str) -> bytes | None:
    if is_bundle_name(ext):
        return bundle_cover(path)
    if ext in (".cbz", ".cbr"):
        return comic_cover(path)
    if ext == ".epub":
        return epub_cover(path)
    if ext == ".pdf":
        return pdf_cover(path)
    return None


def cached_cover(cache: Path, sha1: str, path: Path, ext: str) -> Path | None:
    """Return the cached JPEG for a file, generating it if needed; None if it has no cover."""
    jpg, none = cache / sha1[:2] / f"{sha1}.jpg", cache / sha1[:2] / f"{sha1}.none"
    if jpg.exists():
        return jpg
    if none.exists() or not path.is_file():  # missing source (disk unplugged) is not cached as "no cover"
        return None
    data = make_cover(path, ext)
    jpg.parent.mkdir(parents=True, exist_ok=True)
    if data is None:
        none.touch()
        return None
    jpg.write_bytes(data)
    return jpg
