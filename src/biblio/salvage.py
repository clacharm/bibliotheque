"""Repair tools for book archives, each writing a NEW file (never over the original):
`salvage_zip` keeps every member of a cut or damaged zip that can still be read, `rar_to_cbz` turns a RAR comic into a
real CBZ, `drop_pages` writes a CBZ without some pages."""

import mmap
import shutil
import struct
import subprocess
import tempfile
import zipfile
import zlib
from pathlib import Path

from biblio.comicfile import page_names
from biblio.covers import natural_key

LOCAL = struct.Struct("<4sHHHHHIIIHH")
CHUNK = 1 << 20
MIMETYPE = b"application/epub+zip"


class RepairError(ValueError):
    pass


def inflate(view: mmap.mmap, start: int) -> tuple[bytes, int] | None:
    """The bytes of a deflate stream beginning at `start` and its compressed length; None if the stream is cut."""
    unpack = zlib.decompressobj(-15)
    out, pos = [], start
    try:
        while not unpack.eof:
            block = view[pos : pos + CHUNK]
            if not block:
                return None
            out.append(unpack.decompress(block))
            pos += len(block)
    except zlib.error:
        return None
    return b"".join(out), pos - start - len(unpack.unused_data)


def salvage_zip(src: Path, dst: Path, *, epub: bool = False) -> tuple[int, int]:
    """Copy into `dst` every member of `src` that is complete (found by its local header, so a missing index is no
    obstacle). Returns (kept, lost). For an EPUB the standard `mimetype` is written first."""
    kept = lost = 0
    dst.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dst.parent, suffix=".partial", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        with (
            src.open("rb") as fh,
            mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as view,
            zipfile.ZipFile(tmp_path, "w") as out,
        ):
            if epub:
                out.writestr("mimetype", MIMETYPE, compress_type=zipfile.ZIP_STORED)
            seen = {"mimetype"} if epub else set()
            pos = 0
            while (at := view.find(b"PK\x03\x04", pos)) >= 0:
                if at + LOCAL.size > len(view):
                    lost += 1
                    break
                _, _, flag, method, _, _, crc, csize, _, nlen, xlen = LOCAL.unpack(view[at : at + LOCAL.size])
                name = bytes(view[at + LOCAL.size : at + LOCAL.size + nlen]).decode(
                    "utf-8" if flag & 0x800 else "cp437", "replace"
                )
                start = at + LOCAL.size + nlen + xlen
                pos = at + 4
                if name.endswith("/") or name in seen:
                    continue
                if method == 8:
                    got = inflate(view, start)
                    if got is None:
                        lost += 1
                        continue
                    data, used = got
                elif method == 0 and not flag & 8:
                    data, used = bytes(view[start : start + csize]), csize
                    if len(data) < csize:
                        lost += 1
                        continue
                else:
                    lost += 1
                    continue
                if not flag & 8 and zlib.crc32(data) != crc:
                    lost += 1
                    continue
                out.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)
                seen.add(name)
                kept += 1
                pos = start + used
        if not kept:
            raise RepairError("Rien de lisible n'a pu être récupéré dans ce fichier.")
        tmp_path.replace(dst)
    finally:
        tmp_path.unlink(missing_ok=True)
    return kept, lost


def rar_to_cbz(src: Path, dst: Path) -> int:
    """A RAR comic (or a .cbz that really is a RAR) as a CBZ, pages renumbered in reading order. Returns the page count."""
    if not shutil.which("bsdtar"):
        raise RepairError("L'outil bsdtar est absent : impossible de lire l'archive RAR.")
    with tempfile.TemporaryDirectory() as work:
        done = subprocess.run(
            ["bsdtar", "-xf", str(src), "-C", work], capture_output=True, text=True, timeout=600, check=False
        )
        root = Path(work)
        files = [p for p in root.rglob("*") if p.is_file()]
        names = {str(p.relative_to(root)): p for p in files}
        pages = sorted(page_names(list(names)), key=natural_key)
        if not pages:
            raise RepairError(
                "Aucune page lue dans l'archive" + (f" ({done.stderr.strip()[:120]})" if done.stderr else "") + "."
            )
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dst.with_name(dst.name + ".partial")
        try:
            with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_STORED) as out:
                for i, name in enumerate(pages, 1):
                    out.write(names[name], f"{i:04d}{Path(name).suffix.lower()}")
            tmp_path.replace(dst)
        finally:
            tmp_path.unlink(missing_ok=True)
    return len(pages)


def drop_pages(src: Path, dst: Path, drop: set[int]) -> int:
    """`src` (a CBZ) written to `dst` without the pages whose 0-based numbers are in `drop`. Returns the pages left."""
    try:
        with zipfile.ZipFile(src) as zf:
            pages = page_names(zf.namelist())
            gone = {pages[i] for i in drop if 0 <= i < len(pages)}
            if not gone:
                raise RepairError("Aucune page à retirer.")
            if len(gone) >= len(pages):
                raise RepairError("Il ne resterait plus aucune page.")
            tmp_path = dst.with_name(dst.name + ".partial")
            try:
                with zipfile.ZipFile(tmp_path, "w") as out:
                    for info in zf.infolist():
                        if info.filename not in gone:
                            out.writestr(info, zf.read(info), compress_type=info.compress_type)
                tmp_path.replace(dst)
            finally:
                tmp_path.unlink(missing_ok=True)
            return len(pages) - len(gone)
    except zipfile.BadZipFile as exc:
        raise RepairError(f"Archive illisible : {exc}") from exc
