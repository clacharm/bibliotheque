"""EPUB workshop: clean up an EPUB's text, markup and style sheets, with grep-like search and replace.

An EPUB is held as {name: bytes}. Every change is an *operation* (a small dict); the working copy is always the
original with the operations replayed in order, so any operation can be dropped later and the original is never touched.

Operations:
  {"op": "clean",   "ids": [...], "files": [...] | None}           named cleaners (see CLEANERS)
  {"op": "replace", "pattern", "replace", "regex", "ignore_case", "whole_word", "dotall", "scope", "files"}
  {"op": "file",    "name", "content"}                            a file replaced as a whole (CSS, HTML, OPF...)
  {"op": "css",     "mode": "replace" | "append", "preset": id}   a ready-made style sheet

Search scopes: "text" (the text of the chapters, tags left alone), "html" (the chapters' markup), "css", "meta"
(OPF/NCX/nav), "all" (every text file). `files` narrows a search to names or globs such as "OPS/chap*.xhtml".
"""

import base64
import fnmatch
import hashlib
import html
import io
import posixpath
import re
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from xml.etree import ElementTree as ET

HTML_SUFFIXES = (".xhtml", ".html", ".htm")
META_SUFFIXES = (".opf", ".ncx")
TEXT_SUFFIXES = (*HTML_SUFFIXES, *META_SUFFIXES, ".css", ".xml", ".svg", ".txt", ".smil")
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg")
MAX_SHOWN = 300
COVER_FILE = "cover-web.jpg"
COVER_PAGE = "cover-web.xhtml"
CONTEXT = 60
TAGS = re.compile(r"<!--.*?-->|<!\[CDATA\[.*?\]\]>|<[!?][^>]*>|<[^>]+>", re.DOTALL)
TAG_NAME = re.compile(r"<(/?)\s*([A-Za-z][\w:-]*)")
NO_TEXT = frozenset({"script", "style"})

Files = dict[str, bytes]


class WorkError(ValueError):
    """A request the workshop cannot honour (bad regular expression, unknown file...)."""


# ----------------------------------------------------------------------------------------------- reading and writing
def load(path: Path) -> Files:
    with zipfile.ZipFile(path) as z:
        return {i.filename: z.read(i.filename) for i in z.infolist() if not i.is_dir()}


def dump(files: Files, target: Path) -> None:
    """Write a valid EPUB: `mimetype` first and stored, everything else compressed."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".partial")
    with zipfile.ZipFile(tmp, "w") as z:
        z.writestr("mimetype", files.get("mimetype", b"application/epub+zip"), compress_type=zipfile.ZIP_STORED)
        for name, data in files.items():
            if name != "mimetype":
                z.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)
    tmp.replace(target)


def fingerprint(files: Files) -> str:
    digest = hashlib.sha1()
    for name in sorted(files):
        digest.update(name.encode() + b"\0" + hashlib.sha1(files[name]).digest())
    return digest.hexdigest()


def kind(name: str) -> str:
    low = name.lower()
    if low.endswith(HTML_SUFFIXES):
        return "html"
    if low.endswith(".css"):
        return "css"
    if low.endswith(META_SUFFIXES):
        return "meta"
    if low.endswith(IMAGE_SUFFIXES):
        return "image"
    if low.endswith((".ttf", ".otf", ".woff", ".woff2")):
        return "font"
    return "text" if low.endswith(TEXT_SUFFIXES) else "other"


def decode(data: bytes) -> str | None:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def opf_of(files: Files) -> str | None:
    try:
        container = ET.fromstring(files["META-INF/container.xml"])
        return next(e.get("full-path") for e in container.iter() if e.tag.endswith("rootfile"))
    except (KeyError, StopIteration, ET.ParseError):
        return next((n for n in files if n.lower().endswith(".opf")), None)


def spine(files: Files) -> list[str]:
    """Content documents in reading order (the chapters), then any other HTML file."""
    ordered: list[str] = []
    opf_path = opf_of(files)
    if opf_path and opf_path in files:
        try:
            opf = ET.fromstring(files[opf_path])
            base = posixpath.dirname(opf_path)
            items = {e.get("id"): e for e in opf.iter() if e.tag.rsplit("}", 1)[-1] == "item"}
            for ref in (e.get("idref") for e in opf.iter() if e.tag.rsplit("}", 1)[-1] == "itemref"):
                item = items.get(ref)
                if item is not None and item.get("href"):
                    name = posixpath.normpath(posixpath.join(base, item.get("href").split("#")[0]))
                    if name in files and kind(name) == "html" and name not in ordered:
                        ordered.append(name)
        except ET.ParseError:
            pass
    return ordered + [n for n in files if kind(n) == "html" and n not in ordered]


def listing(files: Files, original: Files | None = None) -> list[dict]:
    """The files for the tree: chapters first in reading order, then style sheets, metadata and the rest."""
    chapters = spine(files)
    rank = {"html": 0, "css": 1, "meta": 2, "text": 3, "image": 4, "font": 5, "other": 6}
    names = sorted((n for n in files if n not in chapters), key=lambda n: (rank[kind(n)], n))
    out = []
    for position, name in enumerate([*chapters, *names]):
        entry = {"name": name, "kind": kind(name), "size": len(files[name]), "chapter": name in chapters}
        if name in chapters:
            entry["order"] = position + 1
        if original is not None:
            entry["changed"] = original.get(name) != files[name]
        out.append(entry)
    if original is not None:
        out += [
            {"name": n, "kind": kind(n), "size": 0, "chapter": False, "removed": True}
            for n in original
            if n not in files
        ]
    return out


# ----------------------------------------------------------------------------------------------- text nodes
def text_nodes(markup: str) -> Iterator[tuple[int, int, str]]:
    """(start, end, text) of every piece of text between tags, leaving <script> and <style> contents alone."""
    position, hidden = 0, None
    for tag in TAGS.finditer(markup):
        if position < tag.start() and hidden is None:
            yield position, tag.start(), markup[position : tag.start()]
        name = TAG_NAME.match(tag.group())
        if name and name.group(2).lower() in NO_TEXT:
            if not name.group(1) and not tag.group().endswith("/>"):
                hidden = name.group(2).lower()
            elif name.group(1) and hidden == name.group(2).lower():
                hidden = None
        position = tag.end()
    if position < len(markup) and hidden is None:
        yield position, len(markup), markup[position:]


def map_text(markup: str, fn: Callable[[str], str]) -> str:
    out, last = [], 0
    for start, end, text in text_nodes(markup):
        new = fn(text)
        if new != text:
            out += [markup[last:start], new]
            last = end
    out.append(markup[last:])
    return "".join(out)


# ----------------------------------------------------------------------------------------------- search and replace
def compile_pattern(
    pattern: str, regex: bool = True, ignore_case: bool = False, whole_word: bool = False, dotall: bool = False
) -> re.Pattern:
    if not pattern:
        raise WorkError("Motif vide")
    body = pattern if regex else re.escape(pattern)
    if whole_word:
        body = rf"(?<![^\W_]){body}(?![^\W_])" if not regex else rf"\b(?:{body})\b"
    flags = re.MULTILINE | (re.IGNORECASE if ignore_case else 0) | (re.DOTALL if dotall else 0)
    try:
        return re.compile(body, flags)
    except re.error as exc:
        raise WorkError(f"Expression régulière invalide : {exc}") from exc


REFERENCE = re.compile(r"\$(\d+)|\$\{(\w+)\}|\\(\d+)|\\g<(\w+)>")


def replacement(template: str, regex: bool) -> Callable[[re.Match], str]:
    """`$1`, `${1}` and `\\1` all mean "group 1"; `\\n` and `\\t` are a newline and a tab; `$$` is a dollar."""
    if not regex:
        return lambda _m: template

    def expand(match: re.Match) -> str:
        out, i = [], 0
        while i < len(template):
            ref = REFERENCE.match(template, i)
            if ref:
                name = next(g for g in ref.groups() if g is not None)
                try:
                    out.append(match.group(int(name) if name.isdigit() else name) or "")
                except IndexError as exc:
                    raise WorkError(f"Groupe inexistant dans le remplacement : {name}") from exc
                i = ref.end()
            elif template.startswith("$$", i):
                out.append("$")
                i += 2
            elif template[i] == "\\" and template[i + 1 : i + 2] in ("n", "t", "\\"):
                out.append({"n": "\n", "t": "\t", "\\": "\\"}[template[i + 1]])
                i += 2
            else:
                out.append(template[i])
                i += 1
        return "".join(out)

    return expand


def in_scope(name: str, scope: str, only: list[str] | None, chapters: set[str]) -> bool:
    k = kind(name)
    ok = {
        "text": name in chapters or k == "html",
        "html": k == "html",
        "css": k == "css",
        "meta": k == "meta",
        "all": k in ("html", "css", "meta", "text"),
    }.get(scope)
    if ok is None:
        raise WorkError(f"Portée inconnue : {scope}")
    if not ok:
        return False
    return not only or any(name == pat or fnmatch.fnmatch(name, pat) or posixpath.basename(name) == pat for pat in only)


def segments(raw: str, scope: str) -> Iterator[tuple[int, str]]:
    if scope == "text":
        for start, _, text in text_nodes(raw):
            yield start, text
    else:
        yield 0, raw


def search(files: Files, spec: dict) -> dict:
    """Matches grouped by file, grep style: line number, text around, and what the replacement would give."""
    pat = compile_pattern(
        spec["pattern"],
        spec.get("regex", True),
        spec.get("ignore_case", False),
        spec.get("whole_word", False),
        spec.get("dotall", False),
    )
    scope = spec.get("scope", "text")
    chapters = set(spine(files))
    expand = replacement(spec["replace"], spec.get("regex", True)) if spec.get("replace") is not None else None
    total, shown, found = 0, 0, []
    for name in files:
        if not in_scope(name, scope, spec.get("files"), chapters):
            continue
        raw = decode(files[name])
        if raw is None:
            continue
        hits, count = [], 0
        for offset, text in segments(raw, scope):
            for m in pat.finditer(text):
                if m.end() == m.start() and not pat.pattern:
                    continue
                count += 1
                if shown + len(hits) >= MAX_SHOWN:
                    continue
                at = offset + m.start()
                end = offset + m.end()
                hit = {
                    "line": raw.count("\n", 0, at) + 1,
                    "before": raw[max(0, at - CONTEXT) : at].split("\n")[-1],
                    "match": raw[at:end][:300],
                    "after": raw[end : end + CONTEXT].split("\n")[0],
                }
                if expand is not None:
                    hit["becomes"] = expand(m)[:300]
                hits.append(hit)
        if count:
            total += count
            shown += len(hits)
            found.append({"name": name, "count": count, "matches": hits})
    return {"total": total, "files": found, "truncated": total > shown}


def replace(files: Files, spec: dict) -> tuple[Files, int]:
    pat = compile_pattern(
        spec["pattern"],
        spec.get("regex", True),
        spec.get("ignore_case", False),
        spec.get("whole_word", False),
        spec.get("dotall", False),
    )
    scope = spec.get("scope", "text")
    chapters = set(spine(files))
    expand = replacement(spec.get("replace", ""), spec.get("regex", True))
    out, count = dict(files), 0
    for name in files:
        if not in_scope(name, scope, spec.get("files"), chapters):
            continue
        raw = decode(files[name])
        if raw is None:
            continue
        done = 0

        def sub(text: str) -> str:
            nonlocal done
            new, n = pat.subn(expand, text)
            done += n
            return new

        new_raw = map_text(raw, sub) if scope == "text" else sub(raw)
        if new_raw != raw:
            out[name] = new_raw.encode("utf-8")
            count += done
    return out, count


# ----------------------------------------------------------------------------------------------- cleaners
BLOCKS = r"(?:p|h[1-6]|li|div|blockquote|td|th|dd|dt)"
SPACES = r"(?:[ \t\r\n ]|&nbsp;|&#160;|&#xA0;)"
LOWER = "a-zàâäçéèêëîïôöùûüÿœæ"
TERMINAL = '.!?…:;»"”)]'


class Cleaner:
    def __init__(
        self, id: str, label: str, help: str, scope: str, fn: Callable[[str], tuple[str, int]], default: bool = False
    ):
        self.id, self.label, self.help, self.scope, self.fn, self.default = id, label, help, scope, fn, default

    def run(self, raw: str) -> tuple[str, int]:
        if self.scope == "text":
            total = 0

            def part(text: str) -> str:
                nonlocal total
                new, n = self.fn(text)
                total += n
                return new

            return map_text(raw, part), total
        return self.fn(raw)


def sub(pattern: str, repl: str | Callable, flags: int = 0) -> Callable[[str], tuple[str, int]]:
    compiled = re.compile(pattern, flags)
    return lambda text: compiled.subn(repl, text)


def join_after_open_sentence(raw: str) -> tuple[str, int]:
    """A paragraph that stops without punctuation and whose successor starts in lower case is one sentence."""
    boundary = re.compile(rf"</p>\s*<p\b[^>]*>\s*(?=[{LOWER}])")
    count = 0

    def fix(m: re.Match) -> str:
        nonlocal count
        before = re.sub(r"(?:</[^>]+>)+$", "", raw[max(0, m.start() - 200) : m.start()]).rstrip()
        if not before or before[-1] in TERMINAL or before[-1] in "-‐":
            return m.group()
        count += 1
        return " "

    return boundary.sub(fix, raw), count


def join_hyphenated(raw: str) -> tuple[str, int]:
    """'inter-' at the end of a paragraph and 'national' at the start of the next: one word again."""
    boundary = re.compile(rf"(?<=[^\W\d_])[-‐]\s*</p>\s*<p\b[^>]*>\s*(?=[{LOWER}])")
    return boundary.subn("", raw)


def nbsp_french(text: str) -> tuple[str, int]:
    # Text nodes still contain entities. Their semicolon is XML syntax, never French punctuation.
    pieces = re.split(r"(&(?:#[0-9]+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]+);)", text)
    total = 0
    for i in range(0, len(pieces), 2):
        pieces[i], count = nbsp_french_text(pieces[i])
        total += count
    return "".join(pieces), total


def nbsp_french_text(text: str) -> tuple[str, int]:
    total = 0
    for pattern, repl in (
        (r"[ \t]+(?=[;:!?»])", " "),
        (r"(?<=«)[ \t]+", " "),
        (r"(?<=[^\W\d_])(?=[!?;](?:\s|$|[»”]))", " "),
        (r"(?<=[^\W\d_])(?=»)", " "),
        (r"(?<=«)(?=[^\W_ ])", " "),
    ):
        text, n = re.subn(pattern, repl, text)
        total += n
    return text, total


CLEANERS: list[Cleaner] = [
    Cleaner(
        "double_spaces",
        "Espaces multiples",
        "Plusieurs espaces ou tabulations de suite deviennent une seule espace.",
        "text",
        sub(r"[ \t]{2,}", " "),
        True,
    ),
    Cleaner(
        "edge_spaces",
        "Espaces en début et fin de paragraphe",
        "Retire les espaces juste après <p> et juste avant </p> (titres et listes aussi).",
        "html",
        lambda raw: sum_subs(
            raw,
            (
                (rf"(<{BLOCKS}\b[^>]*>){SPACES}+", r"\1"),
                (rf"{SPACES}+(</{BLOCKS}>)", r"\1"),
            ),
        ),
        True,
    ),
    Cleaner(
        "empty_paragraphs",
        "Paragraphes vides",
        "Supprime les <p> qui ne contiennent que des espaces ou des sauts de ligne (pas ceux qui portent une image).",
        "html",
        sub(rf"[ \t]*<p\b[^>]*>(?:{SPACES}|<br\s*/?>)*</p>[ \t]*\n?", "", re.IGNORECASE),
        True,
    ),
    Cleaner(
        "repeated_br",
        "Sauts de ligne multiples",
        "Plusieurs <br/> de suite deviennent un seul.",
        "html",
        sub(r"(?:<br\s*/?>\s*){2,}", "<br/>", re.IGNORECASE),
        True,
    ),
    Cleaner(
        "invisible_chars",
        "Césures et caractères invisibles",
        "Retire les traits d'union conditionnels (&shy;), les espaces de largeur nulle et les marques d'ordre d'octets.",
        "text",
        sub("[\u00ad\u200b\u200c\u200d\ufeff]|&shy;", ""),
        True,
    ),
    Cleaner(
        "join_broken_paragraphs",
        "Paragraphes coupés au milieu d'une phrase",
        "Un paragraphe sans ponctuation finale suivi d'un paragraphe qui commence par une minuscule est recollé (marques de paragraphe en trop).",
        "html",
        join_after_open_sentence,
    ),
    Cleaner(
        "join_hyphenated",
        "Mots coupés par un tiret en fin de paragraphe",
        "« inter- » + « national » redevient « international ».",
        "html",
        join_hyphenated,
    ),
    Cleaner(
        "page_numbers",
        "Numéros de page isolés",
        "Supprime les paragraphes qui ne contiennent qu'un nombre de 1 à 4 chiffres (éventuellement entre tirets).",
        "html",
        sub(r"[ \t]*<p\b[^>]*>\s*[-–—]?\s*\d{1,4}\s*[-–—]?\s*</p>[ \t]*\n?", "", re.IGNORECASE),
    ),
    Cleaner(
        "apostrophes",
        "Apostrophes typographiques",
        "L'apostrophe droite entre deux lettres devient ’ (l'homme → l’homme).",
        "text",
        sub(r"(?<=[^\W\d_])'(?=[^\W\d_])", "’"),
    ),
    Cleaner(
        "ellipsis",
        "Points de suspension",
        "Trois points de suite deviennent le caractère … .",
        "text",
        sub(r"(?<!\.)\.{3}(?!\.)", "…"),
    ),
    Cleaner(
        "space_before_comma",
        "Espace avant virgule ou point",
        "« mot , mot » devient « mot, mot ».",
        "text",
        sub(r"(?<=[^\W_])[ \t]+(?=[,.](?![\d.]))", ""),
    ),
    Cleaner(
        "nbsp_french",
        "Espaces insécables à la française",
        "Espace insécable avant ; : ! ? » et après «, pour qu'elles ne passent pas à la ligne.",
        "text",
        nbsp_french,
    ),
    Cleaner(
        "style_attributes",
        'Styles incorporés (style="…")',
        "Retire les attributs style des balises : la mise en forme vient de la feuille de style.",
        "html",
        sub(r"\s+style\s*=\s*(?:\"[^\"]*\"|'[^']*')", "", re.IGNORECASE),
    ),
    Cleaner(
        "font_tags",
        "Balises <font>",
        "Retire les balises <font> en gardant leur texte.",
        "html",
        sub(r"</?font\b[^>]*>", "", re.IGNORECASE),
    ),
    Cleaner(
        "empty_spans",
        "Balises <span> vides",
        "Retire les <span> sans contenu.",
        "html",
        sub(r"<span\b[^>]*>\s*</span>", "", re.IGNORECASE),
    ),
]
CLEANER_BY_ID = {c.id: c for c in CLEANERS}


def sum_subs(raw: str, rules: tuple[tuple[str, str], ...]) -> tuple[str, int]:
    total = 0
    for pattern, repl in rules:
        raw, n = re.subn(pattern, repl, raw, flags=re.IGNORECASE)
        total += n
    return raw, total


def catalog() -> list[dict]:
    return [{"id": c.id, "label": c.label, "help": c.help, "scope": c.scope, "default": c.default} for c in CLEANERS]


def clean(files: Files, ids: list[str], only: list[str] | None = None) -> tuple[Files, dict[str, int]]:
    unknown = [i for i in ids if i not in CLEANER_BY_ID]
    if unknown:
        raise WorkError(f"Nettoyage inconnu : {', '.join(unknown)}")
    chapters = set(spine(files))
    out, counts = dict(files), dict.fromkeys(ids, 0)
    for name in files:
        if kind(name) != "html" or not in_scope(name, "html", only, chapters):
            continue
        raw = decode(files[name])
        if raw is None:
            continue
        current = raw
        for cid in ids:
            current, n = CLEANER_BY_ID[cid].run(current)
            counts[cid] += n
        if current != raw:
            out[name] = current.encode("utf-8")
    return out, counts


# ----------------------------------------------------------------------------------------------- style sheets
CSS_PRESETS = {
    "roman": (
        "Roman lisible",
        """body { margin: 0 4%; line-height: 1.5; }
p { margin: 0; text-indent: 1.3em; text-align: justify; hyphens: auto; -webkit-hyphens: auto; }
h1, h2, h3, h4 { text-align: center; text-indent: 0; margin: 2em 0 1em; page-break-after: avoid; }
h1 + p, h2 + p, h3 + p, hr + p, p.noindent { text-indent: 0; }
blockquote { margin: 1em 8%; }
hr { border: 0; text-align: center; margin: 1.5em 0; }
img { max-width: 100%; height: auto; }
""",
    ),
    "aere": (
        "Texte aéré, sans retrait",
        """body { margin: 0 4%; line-height: 1.6; }
p { margin: 0 0 0.8em; text-indent: 0; text-align: left; }
h1, h2, h3, h4 { margin: 1.6em 0 0.8em; page-break-after: avoid; }
img { max-width: 100%; height: auto; }
""",
    ),
    "neutre": ("Neutre (images seulement)", "img { max-width: 100%; height: auto; }\n"),
}
EDITOR_SHEET = "Styles/atelier.css"


def css_presets() -> list[dict]:
    return [{"id": k, "label": label, "css": css} for k, (label, css) in CSS_PRESETS.items()]


def add_stylesheet(files: Files, name: str, css: str) -> Files:
    """A new style sheet, listed in the OPF manifest and linked from every chapter."""
    out = dict(files)
    opf_path = opf_of(files)
    if not opf_path or opf_path not in files:
        raise WorkError("Fichier OPF introuvable")
    base = posixpath.dirname(opf_path)
    href = posixpath.relpath(posixpath.join(base, name), base) if base else name
    path = posixpath.normpath(posixpath.join(base, name))
    out[path] = css.encode("utf-8")
    opf = files[opf_path].decode("utf-8")
    item = f'<item id="atelier-css" href="{href}" media-type="text/css"/>'
    if "</manifest>" in opf:
        opf = opf.replace("</manifest>", f"  {item}\n  </manifest>", 1)
    out[opf_path] = opf.encode("utf-8")
    for chapter in spine(files):
        raw = decode(files[chapter])
        if raw is None or "</head>" not in raw:
            continue
        rel = posixpath.relpath(path, posixpath.dirname(chapter))
        out[chapter] = raw.replace(
            "</head>", f'<link rel="stylesheet" type="text/css" href="{rel}"/>\n</head>', 1
        ).encode("utf-8")
    return out


def apply_css(files: Files, mode: str, css: str) -> Files:
    sheets = [n for n in files if kind(n) == "css"]
    if not sheets:
        return add_stylesheet(files, EDITOR_SHEET, css)
    out = dict(files)
    for name in sheets:
        current = decode(files[name]) or ""
        out[name] = (css if mode == "replace" else current.rstrip() + "\n\n" + css).encode("utf-8")
    return out


def cover_page(image: str, data: bytes) -> str:
    """An upscaling, aspect-preserving cover viewport, understood by EPUB 2 and EPUB 3 readers."""
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as picture:
            width, height = picture.size
    except (OSError, ValueError):
        width, height = 600, 900
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Couverture</title>'
        "<style>html,body{margin:0!important;padding:0!important;width:100%;height:100%;overflow:hidden;}"
        "svg{display:block;position:absolute;top:0;left:0;width:100%;height:100%;}</style></head><body>"
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
        f'width="100%" height="100%" viewBox="0 0 {width} {height}" preserveAspectRatio="xMidYMid meet" '
        'role="img" aria-label="Couverture"><title>Couverture</title>'
        f'<image width="{width}" height="{height}" xlink:href="{html.escape(image, quote=True)}"/>'
        "</svg></body></html>\n"
    )


def set_cover(files: Files, jpeg: bytes) -> Files:
    """The picture becomes the cover: a new image listed in the OPF manifest (EPUB 3 `cover-image` property and the
    EPUB 2 `<meta name="cover">`), in place of the cover the book declared before. The old image file is left alone."""
    opf_path = opf_of(files)
    if not opf_path or opf_path not in files:
        raise WorkError("Fichier OPF introuvable")
    opf = decode(files[opf_path])
    if opf is None or "</manifest>" not in opf:
        raise WorkError("Le fichier OPF de ce livre est illisible")
    if "</metadata>" not in opf:  # some books declare none
        opf = re.sub(r"(<manifest\b)", r"<metadata></metadata>\n\1", opf, count=1)
    path = posixpath.normpath(posixpath.join(posixpath.dirname(opf_path), COVER_FILE))

    def drop_cover_property(m: re.Match) -> str:
        left = " ".join(t for t in m.group(2).split() if t != "cover-image")
        return m.group(1) + (f' properties="{left}"' if left else "") + m.group(3)

    opf = re.sub(r'(<item\b[^>]*?)\s+properties="([^"]*)"([^>]*>)', drop_cover_property, opf)
    opf = re.sub(r'\s*<item\b[^>]*\bid="cover-web"[^>]*/>', "", opf)  # a cover put here before
    opf = re.sub(r'\s*<meta\b[^>]*\bname="cover"[^>]*/>', "", opf)
    item = f'<item id="cover-web" href="{COVER_FILE}" media-type="image/jpeg" properties="cover-image"/>'
    opf = opf.replace("</manifest>", f"  {item}\n  </manifest>", 1)
    opf = opf.replace("</metadata>", '  <meta name="cover" content="cover-web"/>\n  </metadata>', 1)
    out = dict(files)
    out[path] = jpeg
    if not show_on_first_page(out, opf_path, path):  # readers show the pages, not the declared cover: give the book one
        cover_href = COVER_PAGE
        page = posixpath.join(posixpath.dirname(opf_path), COVER_PAGE)
        out[posixpath.normpath(page)] = cover_page(COVER_FILE, jpeg).encode("utf-8")
        opf = opf.replace(
            "</manifest>",
            f'  <item id="cover-web-page" href="{COVER_PAGE}" media-type="application/xhtml+xml" properties="svg"/>\n  </manifest>',
            1,
        )
        ref = '<itemref idref="cover-web-page"/>'
        opf = (
            re.sub(r"<spine\b([^>]*?)\s*/>", rf"<spine\1>{ref}</spine>", opf, count=1)
            if re.search(r"<spine\b[^>]*/>", opf)
            else re.sub(r"(<spine\b[^>]*>)", rf"\1{ref}", opf, count=1)
        )
    else:
        first = spine(out)[0]
        rel = posixpath.relpath(first, posixpath.dirname(opf_path))
        cover_href = rel

        def svg_property(match: re.Match) -> str:
            item = match.group()
            if not re.search(r'\bhref="' + re.escape(rel) + r'"', item):
                return item
            if 'properties="' in item:
                return re.sub(
                    r'properties="([^"]*)"',
                    lambda m: 'properties="' + " ".join(dict.fromkeys(m[1].split() + ["svg"])) + '"',
                    item,
                )
            return item.replace("/>", ' properties="svg"/>')

        opf = re.sub(r"<item\b[^>]*>", svg_property, opf)
    reference = f'<reference type="cover" title="Couverture" href="{html.escape(cover_href, quote=True)}"/>'
    cover_reference = r'<reference\b(?=[^>]*\btype=["\']cover["\'])[^>]*/>'
    if re.search(cover_reference, opf):
        opf = re.sub(cover_reference, lambda _: reference, opf)
    elif "</guide>" in opf:
        opf = opf.replace("</guide>", reference + "</guide>", 1)
    else:
        opf = opf.replace("</package>", "<guide>" + reference + "</guide></package>", 1)
    out[opf_path] = opf.encode("utf-8")
    out[path] = jpeg
    return out


def show_on_first_page(files: Files, opf_path: str, image_path: str) -> bool:
    """When the first page of the book is only a picture (the old cover page), point it at the new image."""
    pages = spine(files)
    raw = decode(files[pages[0]]) if pages else None
    if raw is None or not re.search(r"<img\b|<image\b", raw) or len("".join(plain_text(raw).split())) > 30:
        return False
    rel = posixpath.relpath(image_path, posixpath.dirname(pages[0]))
    files[pages[0]] = cover_page(rel, files[image_path]).encode("utf-8")
    return True


def plain_text(markup: str) -> str:
    return re.sub(r"<style\b.*?</style>|<[^>]+>", " ", markup, flags=re.DOTALL)


# ----------------------------------------------------------------------------------------------- operations
def apply_op(files: Files, op: dict) -> tuple[Files, int]:
    """One operation; returns the new files and how many changes it made."""
    kind_of = op.get("op")
    if kind_of == "clean":
        out, counts = clean(files, op.get("ids", []), op.get("files"))
        return out, sum(counts.values())
    if kind_of == "replace":
        return replace(files, op)
    if kind_of == "file":
        out = dict(files)
        existed = op["name"] in files
        out[op["name"]] = op["content"].encode("utf-8")
        return out, int(existed and files[op["name"]] != out[op["name"]])
    if kind_of == "css":
        preset = CSS_PRESETS.get(op.get("preset", ""))
        if preset is None:
            raise WorkError("Feuille de style inconnue")
        out = apply_css(files, op.get("mode", "replace"), preset[1])
        return out, sum(out.get(n) != files.get(n) for n in out)
    if kind_of == "cover":
        try:
            jpeg = base64.b64decode(op["data"], validate=True)
        except (KeyError, ValueError) as exc:
            raise WorkError("Image de couverture illisible") from exc
        return set_cover(files, jpeg), 1
    raise WorkError(f"Opération inconnue : {kind_of}")


def replay(original: Files, ops: list[dict]) -> tuple[Files, list[int]]:
    files, counts = original, []
    for op in ops:
        files, n = apply_op(files, op)
        counts.append(n)
    return files, counts


# ----------------------------------------------------------------------------------------------- well-formedness
def malformed(files: Files) -> dict[str, str]:
    """XML documents that do not parse (an EPUB reader may refuse them), with the parser's message."""
    bad = {}
    for name, data in files.items():
        if kind(name) in ("html", "meta") or name.lower().endswith((".xml", ".svg")):
            try:
                ET.fromstring(data)
            except ET.ParseError as exc:
                bad[name] = str(exc)
    return bad


def broken_by_work(original: Files, files: Files) -> dict[str, str]:
    """Documents that parsed in the original and no longer do: the damage done by the operations."""
    before = malformed({n: d for n, d in original.items() if n in files})
    return {n: msg for n, msg in malformed(files).items() if n not in before}
