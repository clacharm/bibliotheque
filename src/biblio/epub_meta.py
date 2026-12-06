"""Read and write the metadata of an EPUB (its OPF file), and tell how the library's record differs from the book's own.

Writing rebuilds the zip with only the OPF changed: every other entry keeps its bytes, `mimetype` stays first and stored,
the result is re-read before it replaces anything. Fields: title, authors, year, publisher, language, ISBN, summary,
subjects and series (Calibre's `calibre:series` / `calibre:series_index`, understood by most readers).
"""

import re
import tempfile
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

from biblio.build_db import author_key, normalize
from biblio.people import split_people
from biblio.series import number as volume_number

OPF = "http://www.idpf.org/2007/opf"
DC = "http://purl.org/dc/elements/1.1/"
CONTAINER = "urn:oasis:names:tc:opendocument:xmlns:container"
FIELDS = (
    "title",
    "author",
    "year",
    "publisher",
    "language",
    "isbn",
    "series",
    "series_index",
)  # compared by differences()
ISBN = re.compile(r"(?:97[89][\d\- ]{10,14}|\b\d[\d\- ]{8,12}[\dXx])\b")
TAGS = re.compile(r"<[^>]+>")


class MetaError(ValueError):
    """The book cannot be read or written (damaged, no OPF)."""


def q(ns: str, name: str) -> str:
    return f"{{{ns}}}{name}"


def opf_path(zf: zipfile.ZipFile) -> str:
    try:
        container = ET.fromstring(zf.read("META-INF/container.xml"))
        for e in container.iter(q(CONTAINER, "rootfile")):
            if e.get("full-path"):
                return e.get("full-path", "")
    except (KeyError, ET.ParseError):
        pass
    found = next((n for n in zf.namelist() if n.lower().endswith(".opf")), None)
    if found is None:
        raise MetaError("pas de fichier OPF dans cet EPUB")
    return found


def clean_isbn(text: str | None) -> str | None:
    digits = re.sub(r"[^0-9Xx]", "", text or "")
    return digits.upper() if len(digits) in (10, 13) else None


def isbn_of(identifier: ET.Element) -> str | None:
    scheme = (identifier.get(q(OPF, "scheme")) or identifier.get("scheme") or "").lower()
    text = (identifier.text or "").strip()
    if scheme == "isbn" or text.lower().startswith("urn:isbn:") or ISBN.fullmatch(text):
        return clean_isbn(text.split(":")[-1])
    return None


def parse(opf_bytes: bytes) -> tuple[ET.Element, ET.Element]:
    try:
        root = ET.fromstring(opf_bytes)
    except ET.ParseError as exc:
        raise MetaError(f"OPF illisible : {exc}") from exc
    metadata = next((e for e in root.iter() if e.tag.rsplit("}", 1)[-1] == "metadata"), None)
    if metadata is None:
        raise MetaError("pas de bloc metadata dans l'OPF")
    return root, metadata


def read_meta(path: Path) -> dict:
    """The metadata an EPUB carries: title, author ('A ; B'), year, publisher, language, isbn, summary, subjects, series."""
    try:
        with zipfile.ZipFile(path) as zf:
            _root, metadata = parse(zf.read(opf_path(zf)))
    except (OSError, zipfile.BadZipFile, KeyError) as exc:
        raise MetaError(f"EPUB illisible : {exc}") from exc
    return read_from(metadata)


def read_from(metadata: ET.Element) -> dict:
    def texts(name: str) -> list[str]:
        return [" ".join((e.text or "").split()) for e in metadata.iter(q(DC, name)) if (e.text or "").strip()]

    date = next(iter(texts("date")), "")
    year = re.search(r"(1[5-9]\d{2}|20\d{2})", date)
    metas = {
        (e.get("name") or ""): e.get("content")
        for e in metadata.iter()
        if e.tag.rsplit("}", 1)[-1] == "meta" and e.get("name")
    }
    index = (metas.get("calibre:series_index") or "").strip()
    language = next(iter(texts("language")), "")
    return {
        "title": next(iter(texts("title")), None),
        "author": " ; ".join(texts("creator")) or None,
        "year": int(year.group(1)) if year else None,
        "publisher": next(iter(texts("publisher")), None),
        "language": language[:2].lower() or None,
        "isbn": next((i for e in metadata.iter(q(DC, "identifier")) if (i := isbn_of(e))), None),
        "summary": TAGS.sub(" ", next(iter(texts("description")), "")).strip() or None,
        "subjects": texts("subject"),
        "series": (metas.get("calibre:series") or "").strip() or None,
        "series_index": volume_number(index) if re.fullmatch(r"\d+(\.\d+)?", index) else None,
    }


BLOCK = re.compile(r"(<(?:\w+:)?metadata\b[^>]*?)(/>|>(.*?)(</(?:\w+:)?metadata>))", re.DOTALL)


def element_pattern(prefix: str, name: str) -> re.Pattern:
    return re.compile(
        rf"[ \t]*<{re.escape(prefix)}:{name}\b[^>]*?(?:/>|>.*?</{re.escape(prefix)}:{name}>)[ \t]*\n?", re.DOTALL
    )


def new_element(prefix: str, name: str, text: str, attrs: str = "") -> str:
    return f"    <{prefix}:{name}{attrs}>{escape(text)}</{prefix}:{name}>\n"


def edit_opf(opf: str, values: dict) -> str:
    """The OPF text with the values put in. Only the metadata block is touched, by text edits: the rest of the file,
    its prefixes, comments and layout stay as they were."""
    block = BLOCK.search(opf)
    if block is None:
        raise MetaError("pas de bloc metadata dans l'OPF")
    head, inner = block.group(1), block.group(3) or ""
    prefix = "dc"
    if m := re.search(r"<(\w+):(?:title|creator|identifier)\b", inner):
        prefix = m.group(1)
    if f"xmlns:{prefix}=" not in opf:
        head += f' xmlns:{prefix}="{DC}"'
    root_tag = re.search(r"<(?:\w+:)?package\b[^>]*>", opf)
    root_text = root_tag.group(0) if root_tag else ""
    # Only a prefix declared on the package or the metadata block is in scope for the elements added below (Calibre
    # files declare ns0, ns1... on single elements): then "opf" is declared on the block. A book that uses no
    # OPF attribute at all (EPUB 3) gets none.
    pattern = r'xmlns:(\w+)="' + re.escape(OPF) + '"'
    opf_prefix = re.search(pattern, root_text + head)
    opf_name = opf_prefix.group(1) if opf_prefix else ""
    if not opf_prefix and re.search(pattern, opf):
        opf_name = "opf"
        head += f' xmlns:opf="{OPF}"'
    scheme = f' {opf_name}:scheme="ISBN"' if opf_name else ""
    role = f' {opf_name}:role="aut"' if opf_name else ""
    meta_tag = "meta" if f'xmlns="{OPF}"' in root_text else (f"{opf_name}:meta" if opf_name else "meta")
    unique = re.search(r'unique-identifier="([^"]*)"', root_text)

    def replace_all(name: str, items: list[str], attrs: str = "") -> None:
        nonlocal inner
        inner = element_pattern(prefix, name).sub("", inner)
        inner = inner.rstrip() + "\n" + "".join(new_element(prefix, name, t, attrs) for t in items)

    if values.get("title"):
        replace_all("title", [values["title"]])
    if values.get("author"):
        replace_all("creator", split_people(values["author"]) or [values["author"]], role)
    if values.get("publisher"):
        replace_all("publisher", [values["publisher"]])
    if values.get("year"):
        date = re.search(rf"<{prefix}:date\b[^>]*>([^<]*)</{prefix}:date>", inner)
        if not date or not date.group(1).strip().startswith(str(values["year"])):  # a full date of the same year stays
            replace_all("date", [str(values["year"])])
    if values.get("language"):
        replace_all("language", [values["language"]])
    if values.get("summary"):
        replace_all("description", [values["summary"]])
    if values.get("subjects"):
        replace_all("subject", list(values["subjects"]))
    isbn = clean_isbn(values.get("isbn"))
    if isbn:
        pattern = element_pattern(prefix, "identifier")
        found = [
            (m, ET.fromstring(f'<r xmlns:{prefix}="{DC}" xmlns:opf="{OPF}">{m.group(0)}</r>')[0])
            for m in pattern.finditer(inner)
        ]
        isbns = [(m, e) for m, e in found if isbn_of(e)]
        if not (isbns and isbn_of(isbns[0][1]) == isbn):
            if (
                isbns and unique and isbns[0][1].get("id") == unique.group(1)
            ):  # the book's own identifier: kept in place
                m = isbns[0][0]
                fresh = re.sub(r">[^<]*</", f">{isbn}</", m.group(0), count=1)
                inner = inner[: m.start()] + fresh + inner[m.end() :]
            else:
                for m, e in reversed(isbns):
                    if not unique or e.get("id") != unique.group(1):
                        inner = inner[: m.start()] + inner[m.end() :]
                inner = inner.rstrip() + "\n" + new_element(prefix, "identifier", isbn, scheme if scheme else "")
    if values.get("series"):
        inner = re.sub(r"[ \t]*<(?:\w+:)?meta\b[^>]*\bname=\"calibre:series[^\"]*\"[^>]*/>[ \t]*\n?", "", inner)
        extra = f'    <{meta_tag} name="calibre:series" content="{escape(values["series"], {chr(34): "&quot;"})}"/>\n'
        if values.get("series_index") is not None:
            extra += f'    <{meta_tag} name="calibre:series_index" content="{values["series_index"]}"/>\n'
        inner = inner.rstrip() + "\n" + extra
    closing = block.group(4) or "</metadata>"
    close_prefix = re.match(r"</(\w+:)?", closing).group(0)
    new_block = f"{head}>{inner.rstrip()}\n  {closing if block.group(4) else close_prefix + 'metadata>'}"
    return opf[: block.start()] + new_block + opf[block.end() :]


def apply_meta(opf_bytes: bytes, values: dict) -> tuple[bytes, list[str]]:
    """The OPF with the values put in, and the names of the fields that changed."""
    _, metadata = parse(opf_bytes)
    before = read_from(metadata)
    text = opf_bytes.decode("utf-8-sig", "replace")
    edited = edit_opf(text, values)
    _, metadata = parse(edited.encode("utf-8"))
    after = read_from(metadata)
    changed = [f for f in (*FIELDS, "summary", "subjects") if before.get(f) != after.get(f)]
    return (edited.encode("utf-8") if changed else opf_bytes), changed


def write_meta(src: Path, dst: Path, values: dict) -> list[str]:
    """Write the values into a copy of the EPUB at `dst`; returns the fields that changed ([] : nothing to write, no file made)."""
    try:
        with zipfile.ZipFile(src) as zf:
            path = opf_path(zf)
            opf, changed = apply_meta(zf.read(path), values)
            if not changed:
                return []
            dst.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=dst.parent, suffix=".partial", delete=False) as tmp:
                tmp_path = Path(tmp.name)
            try:
                with zipfile.ZipFile(tmp_path, "w") as out:
                    names = zf.namelist()
                    ordered = (["mimetype"] if "mimetype" in names else []) + [n for n in names if n != "mimetype"]
                    for name in ordered:
                        info = zf.getinfo(name)
                        data = opf if name == path else zf.read(name)
                        stored = name == "mimetype" or info.compress_type == zipfile.ZIP_STORED
                        out.writestr(name, data, compress_type=zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED)
                check(tmp_path, values, changed)
                tmp_path.replace(dst)
            finally:
                tmp_path.unlink(missing_ok=True)
    except (OSError, zipfile.BadZipFile, KeyError) as exc:
        raise MetaError(f"EPUB illisible : {exc}") from exc
    return changed


def check(path: Path, values: dict, changed: list[str]) -> None:
    """The rebuilt file must open and carry what was written: otherwise it never replaces the original."""
    with zipfile.ZipFile(path) as zf:
        if zf.testzip() is not None:
            raise MetaError("archive abîmée après écriture")
    now = read_meta(path)
    if values.get("title") and "title" in changed and now["title"] != values["title"]:
        raise MetaError("le titre n'a pas été écrit correctement")
    if values.get("isbn") and "isbn" in changed and now["isbn"] != clean_isbn(values["isbn"]):
        raise MetaError("l'ISBN n'a pas été écrit correctement")


# ------------------------------------------------------------------------------------------------ comparison
def fold_people(author: str | None) -> set[str]:
    return {author_key(p) for p in (split_people(author or "") or ([author] if author else [])) if author_key(p)}


def differences(base: dict, epub: dict) -> list[str]:
    """Fields the library knows that the EPUB does not say the same way (a field the library leaves empty is not compared)."""
    out = []
    if base.get("title") and normalize(base["title"]) != normalize(epub.get("title") or ""):
        out.append("title")
    if base.get("author") and fold_people(base["author"]) != fold_people(epub.get("author")):
        out.append("author")
    if base.get("year") and base["year"] != epub.get("year"):
        out.append("year")
    if base.get("publisher") and normalize(base["publisher"]) != normalize(epub.get("publisher") or ""):
        out.append("publisher")
    if base.get("language") and (base["language"] or "")[:2].lower() != (epub.get("language") or ""):
        out.append("language")
    if base.get("isbn") and clean_isbn(base["isbn"]) != epub.get("isbn"):
        out.append("isbn")
    if base.get("series") and normalize(base["series"]) != normalize(epub.get("series") or ""):
        out.append("series")
    elif (
        base.get("series") and base.get("series_index") is not None and base["series_index"] != epub.get("series_index")
    ):
        out.append("series_index")
    return out
