"""Translate an EPUB into French with Claude, part by part, for private reading.

A book is cut into parts (about 1 500 words, at paragraph boundaries); each part is cleaned down to its paragraphs
(italic and bold kept) and kept in a project folder next to the library data:

    traductions/<name>/source.json         the parts of the original
    traductions/<name>/<variant>.json      one translation per variant (a model, or an attempt), part by part
    traductions/<name>/glossary.toml       special terms: how to translate them, or which ones to keep as they are

Nothing is sent to Claude without an estimate shown first (`run` only prints it until `--yes` is given) and a ceiling
in dollars. A translation is saved after each part: an interrupted run picks up where it stopped. A model run on this
computer by Ollama (free, nothing leaves the machine) translates one paragraph at a time instead of a whole part.

Consistency over a whole book is carried by the application, not by the model's memory: each request gets, in this
order of priority, the glossary, the style sheet (editorial decisions: tenses, tu or vous, the characters' voices),
earlier translations of passages naming the same people and places (validated parts first), and only then is the
model free to choose.

    traductions/<name>/style.md            the style sheet (else traductions/style.md, shared by every project)

Command line, from the project folder:
    uv run python -m biblio.translate split book.epub --name drive
    uv run python -m biblio.translate estimate drive --model sonnet
    uv run python -m biblio.translate run drive --model sonnet --parts 1-3 --max-usd 2 --yes
    uv run python -m biblio.translate run drive --model hy-mt2-q4 --parts 1-3 --yes      (local, with Ollama)
    uv run python -m biblio.translate show drive 1 --variant sonnet
    uv run python -m biblio.translate export drive --variant sonnet --bilingual
"""

import argparse
import html
import json
import math
import os
import posixpath
import re
import sys
import tomllib
import uuid
import zipfile
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree as ET

import anthropic

from biblio import ai, epub_meta, epubwork, ollama, settings, textdiff

# alias: (model id, US dollars per million tokens in, out) - Anthropic price list for prompts up to 100K tokens
MODELS = {
    "haiku": ("claude-haiku-5-5", 0.10, 0.50),
    "sonnet": ("claude-sonnet-5-5", 2.00, 10.00),
    "opus": ("claude-opus-5-5", 4.00, 20.00),
    "fable": ("claude-fable-5-2", 8.00, 40.00),
}
# When a model declines a passage, the cheaper models the page offers instead (their safety filters are narrower)
FALLBACKS = {"fable": ["sonnet", "haiku"], "opus": ["sonnet", "haiku"], "sonnet": ["haiku"]}
CLAUDE_ID = re.compile(r"claude-([a-z]+)-(\d+)(?:-(\d+))?")


def claude_label(model_id: str) -> str:
    """'claude-opus-5-5' -> 'Claude Opus 5.5'; anything else is returned as is."""
    m = CLAUDE_ID.fullmatch(model_id)
    if not m:
        return model_id
    return f"Claude {m.group(1).capitalize()} {m.group(2)}" + (f".{m.group(3)}" if m.group(3) else "")


HYMT_OPTIONS = {"temperature": 0.7, "top_p": 0.6, "top_k": 20, "repeat_penalty": 1.05}  # Tencent's advice for 7B


@dataclass(frozen=True)
class Engine:
    """A model a book can be translated with: Claude (paid, by API) or a model run on this computer by Ollama."""

    alias: str
    model_id: str
    price_in: float = 0.0  # US dollars per million tokens
    price_out: float = 0.0
    local: bool = False
    prompt: str = "claude"  # claude: a whole part per request; hymt, translategemma, plain: one paragraph per request
    label: str = ""
    size_gb: float = 0.0
    speed: float = 15.0  # tokens written per second on an Apple M2 Pro: only for the time estimate
    options: dict = field(default_factory=dict)


LOCAL_MODELS = {
    "hy-mt2-q4": Engine(
        "hy-mt2-q4",
        "hf.co/tencent/Hy-MT2-7B-GGUF:Q4_K_M",
        local=True,
        prompt="hymt",
        label="Hy-MT2 7B (Tencent) Q4_K_M",
        size_gb=4.6,
        speed=14,
        options=HYMT_OPTIONS,
    ),
    "hy-mt2-q6": Engine(
        "hy-mt2-q6",
        "hf.co/tencent/Hy-MT2-7B-GGUF:Q6_K",
        local=True,
        prompt="hymt",
        label="Hy-MT2 7B (Tencent) Q6_K",
        size_gb=6.2,
        speed=11,
        options=HYMT_OPTIONS,
    ),
    "translategemma-12b": Engine(
        "translategemma-12b",
        "translategemma:12b",
        local=True,
        prompt="translategemma",
        label="TranslateGemma 12B (Google)",
        size_gb=8.1,
        speed=10,
    ),
}


def engine(alias: str) -> Engine:
    """'opus', 'hy-mt2-q4'… or 'ollama:<any installed model>'."""
    if alias in MODELS:
        model_id, price_in, price_out = MODELS[alias]
        return Engine(alias, model_id, price_in, price_out, label=claude_label(model_id))
    if alias in LOCAL_MODELS:
        return LOCAL_MODELS[alias]
    if alias.startswith("ollama:") and len(alias) > 7:
        return Engine(alias, alias[7:], local=True, prompt="plain", label=alias[7:])
    raise TranslateError(f"Modèle inconnu : {alias}")


PART_WORDS = 1500
CHARS_PER_TOKEN = 3.5  # English text; rounded down so the estimate errs on the high side
OUTPUT_TOKENS_PER_WORD = 3.3  # measured: French costs more tokens per word than English, and the model may think first
OVERHEAD_TOKENS = 700  # instructions, book and part names
TIMEOUT = 600.0
MAX_OUTPUT = 21000  # tokens; above about 21 000 the SDK refuses a request that is not streamed
MEMORY_MIN_WORDS = 5  # shorter paragraphs ("Yes.") depend on their context: never reused
CONTEXT_PARAGRAPHS = 3  # the end of the previous part is given back for continuity
LOCAL_CONTEXT = 2  # a local model gets the paragraphs just before the one it translates
REFERENCES = 6  # earlier translations of paragraphs naming the same people and places, per part
REFERENCE_WORDS = 80  # longer paragraphs are not used as references
REFERENCE_TOKENS = 1500  # what the references add to a request, at most (for the estimate)
BLOCKS = frozenset({"p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "dt", "dd", "pre", "td", "th"})
SKIPPED = frozenset({"script", "style", "head", "title"})
HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")
TAG = re.compile(r"</?[a-z][^>]*>")
NUMBERED = re.compile(r"^\[\[(\d+)\]\][ \t]*(.*?)(?=^\[\[\d+\]\]|\Z)", re.DOTALL | re.MULTILINE)

SYSTEM = """Tu es traducteur littéraire de l'anglais vers le français (France). Tu traduis un roman pour un lecteur \
adulte : le texte doit se lire comme s'il avait été écrit en français.

- Respecte le ton, le rythme, l'humour et le niveau de langue de chaque personnage ; ne résume rien, n'omets rien, \
n'ajoute aucune note.
- Dialogues à la française, comme dans les romans publiés : chaque réplique commence par un tiret cadratin suivi d'une espace (« — Bonjour, dit-il. »), \
sans guillemets, et l'incise (« dit-il ») suit sans rien fermer. Les guillemets « » ne servent que pour une citation \
insérée dans une phrase. Apostrophes typographiques (’). Points de suspension (…).
- Conserve les balises <i>, </i>, <b>, </b> et <br/> à leur place dans la phrase traduite.
- Les termes de la liste « À garder tels quels » restent en anglais, sans changement ; ceux de la liste « Traductions \
imposées » sont rendus exactement comme indiqué (avec l'accord en genre et en nombre qui convient).
- Ordre de priorité quand les consignes se contredisent : 1) le glossaire ; 2) les décisions éditoriales de la fiche de \
style ; 3) les traductions précédentes données en référence ; 4) seulement ensuite, ton propre choix. Les références \
servent à garder les mêmes choix (noms, tutoiement, ton) : n'en reprends jamais le contenu dans le passage à traduire.
- Les paragraphes sont numérotés [[1]], [[2]]… Certains sont marqués « déjà traduit » : ils servent de contexte, ne les \
rends pas. Réponds uniquement avec la traduction des autres, chacun précédé de son numéro, dans le même ordre, sans \
commentaire."""


STYLE_DEFAULT = """# Fiche de style : les décisions éditoriales du livre, appliquées après le glossaire.
# Une décision par ligne ; les lignes qui commencent par # sont ignorées.
Genre : roman de science-fiction pour adultes.
Temps du récit : passé simple et imparfait, comme dans les romans publiés en français.
Dialogues : chaque réplique commence par un tiret cadratin, sans guillemets.
# Tutoiement, par exemple : les membres d'un même équipage se tutoient ; on vouvoie un supérieur ou un inconnu.
# Voix des personnages, par exemple : Amos parle par phrases courtes, familier, avec des jurons.
"""

LOCAL_SYSTEM = """Tu es traducteur littéraire de l'anglais vers le français (France). Tu traduis un seul paragraphe \
d'un roman, pour un lecteur adulte. Respecte le ton et le niveau de langue ; n'omets rien, n'ajoute rien. Dialogues à la \
française : tiret cadratin en tête de réplique, sans guillemets. Conserve les balises <i>, </i>, <b>, </b> et <br/>. \
Priorité : le glossaire, puis la fiche de style, puis les traductions précédentes, puis ton propre choix. Réponds \
uniquement avec la traduction du paragraphe, sans commentaire."""


class TranslateError(Exception):
    """Something the user can act on (message in French, shown as is)."""


class Refused(TranslateError):
    """The model declined the passage (its safety filters): the request is billed all the same."""

    def __init__(self, model: str, spent: "Spent") -> None:
        super().__init__(f"{claude_label(MODELS[model][0])} a refusé de traduire ce passage.")
        self.model, self.spent = model, spent


@dataclass
class Spent:
    input_tokens: int = 0
    output_tokens: int = 0
    model: str = "sonnet"

    @property
    def usd(self) -> float:
        e = engine(self.model)
        return (self.input_tokens * e.price_in + self.output_tokens * e.price_out) / 1e6

    def __add__(self, other: "Spent") -> "Spent":
        return Spent(self.input_tokens + other.input_tokens, self.output_tokens + other.output_tokens, self.model)


# ----------------------------------------------------------------------------------------------- reading the book
class BlockReader(HTMLParser):
    """The paragraphs of an XHTML page as (tag, text) with only <i>, <b> and <br/> kept and the text escaped."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[tuple[str, str]] = []
        self.tag: str | None = None
        self.buf: list[str] = []
        self.skip = 0

    def flush(self) -> None:
        text = re.sub(r"\s+", " ", "".join(self.buf)).strip()
        text = re.sub(r"<(i|b)>\s*</\1>", "", text)
        if TAG.sub("", text).strip():
            self.out.append((self.tag or "p", balanced(text)))
        self.tag, self.buf = None, []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in SKIPPED:
            self.skip += 1
        elif tag in BLOCKS:
            self.flush()
            self.tag = tag
        elif tag in ("i", "em"):
            self.buf.append("<i>")
        elif tag in ("b", "strong"):
            self.buf.append("<b>")
        elif tag == "br":
            self.buf.append("<br/>")
        elif tag == "hr":
            self.flush()
            self.out.append(("hr", ""))
        elif tag == "div":
            self.flush()

    def handle_endtag(self, tag: str) -> None:
        if tag in SKIPPED:
            self.skip = max(0, self.skip - 1)
        elif tag in BLOCKS or tag == "div":
            self.flush()
        elif tag in ("i", "em"):
            self.buf.append("</i>")
        elif tag in ("b", "strong"):
            self.buf.append("</b>")

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.buf.append(html.escape(data, quote=False))


def line_breaks(text: str) -> str:
    """A line break inside a paragraph (a model puts each reply of a dialogue on its own line) kept as <br/>."""
    return re.sub(r"[ \t]*\n\s*", "<br/>", text.strip())


def balanced(text: str) -> str:
    """The text with every <i> / <b> closed, and no closing tag without its opening one."""
    out, stack = [], []
    for piece in re.split(r"(</?[ib]>)", text):
        if piece in ("<i>", "<b>"):
            stack.append(piece[1])
            out.append(piece)
        elif piece in ("</i>", "</b>"):
            if piece[2] in stack:
                while stack and stack[-1] != piece[2]:
                    out.append(f"</{stack.pop()}>")
                stack.pop()
                out.append(piece)
        else:
            out.append(piece)
    return "".join(out) + "".join(f"</{t}>" for t in reversed(stack))


def words_of(text: str) -> int:
    return len(TAG.sub("", text).split())


def plain(text: str) -> str:
    return html.unescape(TAG.sub("", text)).strip()


def read_blocks(markup: str) -> list[tuple[str, str]]:
    reader = BlockReader()
    reader.feed(markup)
    reader.close()
    reader.flush()
    return reader.out


def chunk(blocks: list[tuple[str, str]], max_words: int) -> list[list[tuple[str, str]]]:
    """Parts of about `max_words` words, cut after a paragraph (earlier, after a scene break, once half full)."""
    parts: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] = []
    count = 0
    for tag, text in blocks:
        current.append((tag, text))
        count += words_of(text)
        if count >= max_words or (tag == "hr" and count >= max_words // 2):
            parts.append(current)
            current, count = [], 0
    if current:
        if parts and count < max_words // 8 and not any(t in HEADINGS for t, _ in current):
            parts[-1].extend(current)  # a few lines left over join the part before
        else:
            parts.append(current)
    return parts


def split_book(path: Path, max_words: int = PART_WORDS) -> dict:
    files = epubwork.load(path)
    parts = []
    for name in epubwork.spine(files):
        blocks = read_blocks(epubwork.decode(files[name]) or "")
        if not blocks:
            continue
        head = next((t for tag, t in blocks if tag in HEADINGS), blocks[0][1])
        for group in chunk(blocks, max_words):
            parts.append(
                {
                    "id": len(parts) + 1,
                    "section": name,
                    "title": plain(head)[:70],
                    "words": sum(words_of(t) for _, t in group),
                    "blocks": [[tag, text] for tag, text in group],
                }
            )
    try:
        meta = epub_meta.read_meta(path)
    except epub_meta.MetaError:
        meta = {}
    return {
        "source": str(path),
        "title": meta.get("title") or path.stem,
        "author": meta.get("author") or "",
        "language": meta.get("language") or "en",
        "created": datetime.now().isoformat(timespec="seconds"),
        "parts": parts,
        "structural_sections": structural_sections(files),
    }


def structural_sections(files: dict[str, bytes]) -> dict[str, list[str]]:
    """Source navigation/cover pages are replaced, rather than exported as text without links/images."""
    opf = epubwork.opf_of(files)
    found: dict[str, list[str]] = {"toc": [], "cover": []}
    if not opf:
        return found
    try:
        root = ET.fromstring(files[opf])
    except (KeyError, ET.ParseError):
        return found
    for element in root.iter():
        tag = element.tag.rsplit("}", 1)[-1]
        kind = "toc" if tag == "item" and "nav" in element.get("properties", "").split() else None
        if tag == "reference" and element.get("type") in found:
            kind = element.get("type")
        if kind and (href := element.get("href")):
            path = posixpath.normpath(posixpath.join(posixpath.dirname(opf), unquote(href.split("#")[0])))
            if path in files and path not in found[kind]:
                found[kind].append(path)
    return found


def find_cover(files: dict[str, bytes]) -> tuple[str, bytes] | None:
    """The cover image of an EPUB (EPUB 3 property or EPUB 2 meta), as (file name, bytes)."""
    opf = epubwork.opf_of(files)
    if not opf or opf not in files:
        return None
    try:
        root = ET.fromstring(files[opf])
    except ET.ParseError:
        return None
    base = opf.rsplit("/", 1)[0] + "/" if "/" in opf else ""
    items = {e.get("id"): e for e in root.iter() if e.tag.rsplit("}", 1)[-1] == "item"}
    wanted = next(
        (e.get("content") for e in root.iter() if e.tag.rsplit("}", 1)[-1] == "meta" and e.get("name") == "cover"), None
    )
    candidates = [e for e in items.values() if "cover-image" in (e.get("properties") or "")]
    if wanted in items:
        candidates.append(items[wanted])
    for item in candidates:
        name = posixpath.normpath(base + unquote(item.get("href") or ""))
        if name in files and name.lower().endswith((".jpg", ".jpeg", ".png")):
            return name.rsplit("/", 1)[-1], files[name]
    # Some EPUB 2 books declare only a cover page in the guide, rather than the image in metadata.
    for page in structural_sections(files)["cover"]:
        try:
            document = ET.fromstring(files[page])
        except ET.ParseError:
            continue
        for element in document.iter():
            href = element.get("src") or element.get("{http://www.w3.org/1999/xlink}href") or element.get("href")
            if href and element.tag.rsplit("}", 1)[-1] in ("img", "image"):
                name = posixpath.normpath(posixpath.join(posixpath.dirname(page), unquote(href)))
                if name in files and name.lower().endswith((".jpg", ".jpeg", ".png")):
                    return posixpath.basename(name), files[name]
    return None


# ----------------------------------------------------------------------------------------------- the project folder
def data_dir() -> Path:
    from biblio.desktop import default_data_dir

    return Path(os.environ.get("BIBLIO_DATA") or default_data_dir())


RESERVED = frozenset({"source", "library"})  # project files that are not translations: never a version's name


def project_dir(name: str) -> Path:
    if not re.fullmatch(r"[\w.-]+", name):
        raise TranslateError("Nom de projet : lettres, chiffres, tirets et points seulement.")
    return data_dir() / "traductions" / name


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".partial")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def create_project(epub: Path, name: str, max_words: int = PART_WORDS) -> Path:
    folder = project_dir(name)
    if (folder / "source.json").exists():
        raise TranslateError(f"Le projet « {name} » existe déjà : choisissez un autre nom ou supprimez son dossier.")
    book = split_book(epub, max_words)
    folder.mkdir(parents=True, exist_ok=True)
    write_json(folder / "source.json", book)
    if cover := find_cover(epubwork.load(epub)):
        (folder / ("cover" + Path(cover[0]).suffix.lower())).write_bytes(cover[1])
    return folder


def load_book(name: str) -> dict:
    path = project_dir(name) / "source.json"
    if not path.exists():
        raise TranslateError(f"Projet « {name} » introuvable : commencez par `split`.")
    return read_json(path)


def load_variant(name: str, variant: str, model: str | None = None) -> dict:
    path = project_dir(name) / f"{variant}.json"
    if path.exists():
        return read_json(path)
    return {"model": model or variant, "parts": {}}


def default_glossary(name: str) -> Path:
    """The project's own glossary, else the one shared by every project (traductions/glossary.toml)."""
    own = project_dir(name) / "glossary.toml"
    return own if own.exists() else data_dir() / "traductions" / "glossary.toml"


def parse_parts(spec: str | None, total: int) -> list[int]:
    """'1-3,7' -> [1, 2, 3, 7]; None -> every part."""
    if not spec:
        return list(range(1, total + 1))
    chosen: list[int] = []
    for piece in spec.split(","):
        low, _, high = piece.strip().partition("-")
        try:
            chosen += range(int(low), int(high or low) + 1)
        except ValueError as exc:
            raise TranslateError(f"Parties illisibles : « {spec} » (exemple : 1-3,7).") from exc
    return [n for n in dict.fromkeys(chosen) if 1 <= n <= total]


# ----------------------------------------------------------------------------------------------- glossary
def load_glossary(path: Path | None) -> dict:
    """{'terms': {English: French}, 'keep': [terms left in English]} from a TOML file ({} when there is none)."""
    if path is None or not path.exists():
        return {"terms": {}, "keep": []}
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return {
        "terms": {str(k): str(v) for k, v in data.get("terms", {}).items()},
        "keep": [str(k) for k in data.get("keep", [])],
    }


def term_pattern(term: str) -> re.Pattern:
    return re.compile(rf"(?<!\w){re.escape(term)}(?:s|es)?(?!\w)", re.IGNORECASE)


def relevant(glossary: dict, text: str) -> tuple[dict[str, str], list[str]]:
    """The terms of the glossary that occur in this text (only those are sent to the model)."""
    terms = {en: fr for en, fr in glossary["terms"].items() if term_pattern(en).search(text)}
    return terms, [k for k in glossary["keep"] if term_pattern(k).search(text)]


def glossary_text(terms: dict[str, str], keep: list[str]) -> str:
    lines = []
    if keep:
        lines.append("À garder tels quels : " + ", ".join(keep))
    if terms:
        lines.append("Traductions imposées :\n" + "\n".join(f"- {en} → {fr}" for en, fr in terms.items()))
    return "\n".join(lines)


TABLE = re.compile(r"^\s*\[")
KEEP_LINE = re.compile(r"^(keep\s*=\s*\[)(.*?)(\])", re.MULTILINE | re.DOTALL)


def with_term(text: str, line: str) -> str:
    """The glossary text with `line` added at the end of its [terms] table (created when missing)."""
    lines = text.splitlines()
    start = next((i for i, x in enumerate(lines) if re.fullmatch(r"\s*\[terms\]\s*(#.*)?", x)), None)
    if start is None:
        return text.rstrip("\n") + ("\n\n" if text.strip() else "") + f"[terms]\n{line}\n"
    end = next((j for j in range(start + 1, len(lines)) if TABLE.match(lines[j])), len(lines))
    while end - 1 > start and not lines[end - 1].strip():
        end -= 1
    return "\n".join([*lines[:end], line, *lines[end:]]) + "\n"


def with_kept(text: str, quoted: str) -> str:
    """The glossary text with one more term in its `keep` list (created, before the first table, when missing)."""
    if m := KEEP_LINE.search(text):
        inner = m.group(2).rstrip()
        inner = f"{inner}{'' if inner.endswith(',') else ','} {quoted}" if inner.strip() else quoted
        return text[: m.start(2)] + inner + text[m.end(2) :]
    lines = text.splitlines()
    first = next((i for i, x in enumerate(lines) if TABLE.match(x)), len(lines))
    return "\n".join([*lines[:first], f"keep = [{quoted}]", *lines[first:]]) + "\n"


def add_to_glossary(name: str, en: str, fr: str) -> Path:
    """One term added to the glossary the project uses (its own, else the shared one), `fr` empty to keep it in
    English. The line is added to the file as it is: comments and order are kept. Returns the file changed."""
    en, fr = " ".join(en.split()), " ".join(fr.split())
    if not en:
        raise TranslateError("Terme vide.")
    path = default_glossary(name)
    glossary = load_glossary(path)
    if en.lower() in {t.lower() for t in [*glossary["terms"], *glossary["keep"]]}:
        raise TranslateError(f"« {en} » est déjà dans le glossaire.")
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    quoted = json.dumps(en, ensure_ascii=False)
    text = with_term(text, f"{quoted} = {json.dumps(fr, ensure_ascii=False)}") if fr else with_kept(text, quoted)
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise TranslateError(f"Le glossaire n'a pas pu être complété ({exc}) : ajoutez la ligne à la main.") from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ----------------------------------------------------------------------------------------------- style sheet
def default_style(name: str) -> Path:
    """The project's own style sheet, else the one shared by every project (traductions/style.md)."""
    own = project_dir(name) / "style.md"
    return own if own.exists() else data_dir() / "traductions" / "style.md"


def load_style(path: Path | None) -> list[str]:
    """The editorial decisions, one per line (comments and blank lines left out); the default sheet when none is saved."""
    text = path.read_text(encoding="utf-8") if path and path.exists() else STYLE_DEFAULT
    lines = (line.strip() for line in text.splitlines())
    return [re.sub(r"^[-•*]\s*", "", line) for line in lines if line and not line.startswith("#")]


def same_decision(line: str) -> str:
    return " ".join(line.lower().split()).rstrip(" .;")


def add_to_style(name: str, line: str) -> Path:
    """One decision added at the end of the style sheet the project uses (the default sheet is written out first
    when none is saved yet). Returns the file changed."""
    line = " ".join(line.split())
    if not line:
        raise TranslateError("Décision vide.")
    path = default_style(name)
    if same_decision(line) in {same_decision(d) for d in load_style(path)}:
        raise TranslateError("Cette décision est déjà dans la fiche de style.")
    text = path.read_text(encoding="utf-8") if path.exists() else STYLE_DEFAULT
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.rstrip("\n") + f"\n{line}\n", encoding="utf-8")
    return path


# ----------------------------------------------------------------------------------------------- earlier translations
NAME = re.compile(r"(?<![\w’'])[A-Z][a-z]+(?:-[A-Z][a-z]+)*")
OPENERS = '.!?“"‘(—:…'


def names_in(text: str) -> set[str]:
    """Proper nouns of an English paragraph: capitalised words that do not open a sentence."""
    flat = plain(text)
    found = set()
    for m in NAME.finditer(flat):
        before = flat[: m.start()].rstrip()
        if before and before[-1] not in OPENERS:
            found.add(m.group())
    return found


def naming(text: str, names: set[str]) -> set[str]:
    """Which of these names the paragraph contains, wherever they stand (opening a sentence too)."""
    flat = plain(text)
    return {n for n in names if re.search(rf"(?<!\w){re.escape(n)}(?!\w)", flat)}


def wanted_names(part: dict, glossary: dict) -> set[str]:
    """The names of a part that the glossary does not already settle."""
    settled = {t.lower() for t in [*glossary["terms"], *glossary["keep"]]}
    return {n for t in sendable(part) for n in names_in(t) if n.lower() not in settled}


def references(book: dict, done: dict, n: int, wanted: set[str], limit: int = REFERENCES) -> list[tuple[str, str]]:
    """Earlier translations of paragraphs naming the same people and places (validated parts first, then the nearest),
    so that the model keeps the choices already made."""
    earlier = [p for p in book["parts"] if p["id"] < n and str(p["id"]) in done]
    earlier.sort(key=lambda p: (not done[str(p["id"])].get("validated"), n - p["id"]))
    remaining, found = set(wanted), []
    for p in earlier:
        for en, fr in zip(sendable(p), done[str(p["id"])]["paragraphs"], strict=False):
            if len(found) >= limit or not remaining:
                return found
            if fr and words_of(en) <= REFERENCE_WORDS and (shared := naming(en, remaining)):
                found.append((en, fr))
                remaining -= shared
    return found


# ----------------------------------------------------------------------------------------------- one request
def numbered(texts: list[str], fixed: dict[int, str] | None = None) -> str:
    """The paragraphs as [[n]] lines; those already translated (translation memory) are shown as context only."""
    fixed = fixed or {}
    return "\n\n".join(
        f"[[{i}]] déjà traduit : {fixed[i]}" if i in fixed else f"[[{i}]] {t}" for i, t in enumerate(texts, 1)
    )


def parse_answer(answer: str, wanted: list[int]) -> list[str] | None:
    """The translations of the wanted paragraph numbers, or None when one is missing or empty (extra ones are ignored)."""
    found = {int(m.group(1)): m.group(2).strip() for m in NUMBERED.finditer(answer)}
    if not all(found.get(i) for i in wanted):
        return None
    return [found[i] for i in wanted]


def memory_key(text: str) -> str:
    return textdiff.fold(plain(text))


def build_memory(variant: str, exclude: str | None = None) -> dict[str, str]:
    """Translation memory: every paragraph already translated in another project under the same variant (same model)."""
    memory: dict[str, str] = {}
    for folder in sorted((data_dir() / "traductions").glob("*/")):
        done_path, source_path = folder / f"{variant}.json", folder / "source.json"
        if folder.name == exclude or not (done_path.exists() and source_path.exists()):
            continue
        done = read_json(done_path)["parts"]
        for part in read_json(source_path)["parts"]:
            got = done.get(str(part["id"]))
            for en, fr in zip(sendable(part), got["paragraphs"] if got else [], strict=False):
                if fr and words_of(en) >= MEMORY_MIN_WORDS:
                    memory.setdefault(memory_key(en), fr)
    return memory


def reusable(part: dict, memory: dict[str, str] | None) -> dict[int, str]:
    """{paragraph number: translation} of the paragraphs of this part found in the translation memory."""
    if not memory:
        return {}
    return {
        i: memory[key]
        for i, text in enumerate(sendable(part), 1)
        if words_of(text) >= MEMORY_MIN_WORDS and (key := memory_key(text)) in memory
    }


def sendable(part: dict) -> list[str]:
    return [text for tag, text in part["blocks"] if tag != "hr"]


def estimate_part(
    part: dict,
    model: str,
    glossary: dict | None = None,
    memory: dict[str, str] | None = None,
    done: dict[int, str] | None = None,
) -> Spent:
    """What translating the part costs; `done`: paragraphs already translated (an unfinished part), not sent again."""
    source = sendable(part)
    fixed = reusable(part, memory) | (done or {})
    todo_words = sum(words_of(t) for i, t in enumerate(source, 1) if i not in fixed)
    if not todo_words:
        return Spent(model=model)
    chars = sum(len(t) for t in source)
    extra = 0
    if glossary:
        terms, keep = relevant(glossary, " ".join(source))
        extra = len(glossary_text(terms, keep))
    e = engine(model)
    if e.local:  # one request per paragraph, each with its own instructions and context; no reasoning
        paragraphs = len(source) - len(fixed)
        context = 3 * chars // max(1, len(source))
        return Spent(
            input_tokens=math.ceil((chars + extra) / CHARS_PER_TOKEN) + paragraphs * (300 + context // 3),
            output_tokens=math.ceil(todo_words * 1.8),
            model=model,
        )
    return Spent(
        input_tokens=math.ceil((chars + extra) / CHARS_PER_TOKEN)
        + OVERHEAD_TOKENS
        + REFERENCE_TOKENS
        + len(SYSTEM) // 3,
        output_tokens=math.ceil(todo_words * OUTPUT_TOKENS_PER_WORD),
        model=model,
    )


def minutes(total: Spent) -> float:
    """How long a local model takes, roughly (writing dominates; reading the prompt is about ten times faster)."""
    e = engine(total.model)
    return (total.output_tokens / e.speed + total.input_tokens / (e.speed * 10)) / 60


def make_client(key: str) -> anthropic.Anthropic:  # replaced in tests
    return anthropic.Anthropic(api_key=key, timeout=TIMEOUT, max_retries=2)


def make_local_client() -> ollama.Client:  # replaced in tests
    return ollama.Client()


def call(
    client: anthropic.Anthropic, model: str, system: str, messages: list[dict], max_tokens: int, config: dict
) -> tuple[object, Spent]:
    """One request to Claude and what it cost; a refusal raises `Refused` (its cost with it)."""
    try:
        response = client.messages.create(
            model=MODELS[model][0],
            max_tokens=max_tokens,
            system=system,
            messages=messages,
            **({"output_config": config} if config else {}),
        )
    except anthropic.AuthenticationError as exc:
        raise TranslateError("Clé Anthropic refusée : vérifiez-la dans Réglages.") from exc
    except anthropic.RateLimitError as exc:
        raise TranslateError("Trop de demandes envoyées à Anthropic : réessayez dans une minute.") from exc
    except anthropic.APIConnectionError as exc:
        raise TranslateError("Anthropic est injoignable : le réseau est-il connecté ?") from exc
    except anthropic.APIStatusError as exc:
        raise TranslateError(f"Anthropic a répondu une erreur ({exc.status_code}) : {exc.message}") from exc
    spent = Spent(response.usage.input_tokens, response.usage.output_tokens, model)
    if response.stop_reason == "refusal":
        raise Refused(model, spent)
    return response, spent


def effort_config(effort: str) -> dict:
    return {"effort": effort} if effort != "default" else {}


def ask(client: anthropic.Anthropic, model: str, user: str, max_tokens: int, effort: str = "low") -> tuple[str, Spent]:
    """One request. `effort` sets how long the model reasons before answering: that reasoning is billed as output tokens."""
    messages = [{"role": "user", "content": user}]
    response, spent = call(client, model, SYSTEM, messages, max_tokens, effort_config(effort))
    if response.stop_reason == "max_tokens":
        raise TranslateError("La traduction a été coupée (trop longue) : réduisez la taille des parties.")
    return "".join(b.text for b in response.content if b.type == "text"), spent


def request_text(
    book: dict,
    part: dict,
    glossary: dict,
    before: tuple[list[str], list[str]] | None,
    fixed: dict[int, str] | None = None,
    style: list[str] | None = None,
    refs: list[tuple[str, str]] | None = None,
) -> str:
    source = sendable(part)
    terms, keep = relevant(glossary, " ".join(source))
    lines = [f"Livre : « {book['title']} », de {book['author'] or 'auteur inconnu'}. Partie : {part['title']}."]
    if listing := glossary_text(terms, keep):
        lines.append("1. Glossaire\n" + listing)
    if style:
        lines.append("2. Décisions éditoriales (fiche de style) :\n" + "\n".join(f"- {d}" for d in style))
    if refs:
        lines.append(
            "3. Traductions précédentes de passages qui nomment les mêmes personnages ou lieux (références pour la "
            "cohérence, à ne pas retraduire ni recopier) :\n" + "\n".join(f"EN : {en}\nFR : {fr}" for en, fr in refs)
        )
    if before:
        lines.append(
            "Fin de la partie précédente, déjà traduite (pour la continuité seulement, ne la retraduis pas) :\n"
            + "\n".join(f"EN : {en}\nFR : {fr}" for en, fr in zip(*before, strict=True))
        )
    lines.append("Paragraphes à traduire :\n\n" + numbered(source, fixed))
    return "\n\n".join(lines)


def french_dialogue(text: str) -> str:
    """Dialogue written the English way by a local model, put the French way: a reply opening the paragraph, or
    following a sentence of narration, starts with a dash on its own line, without guillemets; ' becomes ’."""
    text = text.replace("“", "« ").replace("”", " »")
    quotes = iter(range(text.count('"')))
    text = re.sub(r'"', lambda m: "« " if next(quotes) % 2 == 0 else " »", text)
    text = re.sub(r"(?<=\w)'(?=\w)", "’", text)
    text = re.sub(r"«\s+", "« ", re.sub(r"\s+»", " »", text))
    if "«" not in text:
        return text
    stripped = text.lstrip()
    if stripped.startswith("«"):
        text = "— " + stripped[1:].lstrip()
    else:
        match = re.search(r"(?<=[.!?…])\s+«\s*", text)
        if not match:
            return text
        text = text[: match.start()] + "<br/>— " + text[match.end() :]
    text = re.sub(r"\s*»\s*([,.!?…])", r"\1", text)  # « Merci », dit-il -> Merci, dit-il
    text = re.sub(r"\s*[«»]\s*", " ", text)
    return re.sub(r" {2,}", " ", text).strip()


def tidy_dialogue(text: str) -> str:
    """A line of dialogue opened with a dash has no guillemets: those the model left in it are removed."""
    if text.lstrip().startswith("—") and "»" in text:
        text = re.sub(r"«\s*", "", re.sub(r"\s*»", "", text))
    return text


ENGLISH_WORDS = frozenset(
    {"the", "and", "of", "to", "was", "that", "with", "his", "her", "it", "you", "is", "for", "had", "they", "not"}
    | {"be", "at", "have", "this", "what", "there", "were", "would"}
)
NUMBER = re.compile(r"\d{1,3}(?:[,\u00a0\u202f ]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?")


def rendered(french: str, text: str) -> bool:
    """The imposed French term is in the text, give or take an agreement ending (Ceinturien, Ceinturiennes)."""
    words = textdiff.fold(french).split()
    if not words:
        return True
    pattern = r"\W+".join(re.escape(w[:-1] if len(w) > 4 else w) + r"\w{0,4}" for w in words)
    return re.search(rf"(?<!\w){pattern}(?!\w)", textdiff.fold(plain(text))) is not None


def numbers_of(text: str) -> Counter:
    """The figures of a text, separators left out: 1,200 and 1 200 are the same, so are 3.5 and 3,5."""
    return Counter(re.sub(r"\D", "", m) for m in NUMBER.findall(plain(text)))


def still_english(text: str) -> bool:
    words = re.findall(r"[a-z]+", plain(text).lower())
    return len(words) >= 6 and sum(w in ENGLISH_WORDS for w in words) / len(words) >= 0.2


def check(source: list[str], translated: list[str], glossary: dict) -> list[str]:
    """Problems worth a look, each tied to its paragraph (§n): a term of the glossary not respected, lost formatting,
    a paragraph far shorter or longer than expected or left in English, a figure that changed, a name that vanished."""
    issues = []
    terms, keep = relevant(glossary, " ".join(source))
    settled = {t.lower() for t in [*terms, *keep]}
    everything = " ".join(plain(t) for t in translated)
    for i, (a, b) in enumerate(zip(source, translated, strict=True), 1):
        if not b:  # not translated yet (a part translated by hand, paragraph by paragraph)
            continue
        issues += [
            f"§{i} : « {k} » devait rester tel quel"
            for k in keep
            if term_pattern(k).search(a) and not term_pattern(k).search(b)
        ]
        issues += [
            f"§{i} : « {en} » devait être rendu par « {fr} »"
            for en, fr in terms.items()
            if term_pattern(en).search(a) and not rendered(fr, b)
        ]
        if a.count("<i>") != b.count("<i>") or a.count("<b>") != b.count("<b>"):
            issues.append(f"§{i} : italique ou gras perdu")
        if b.lstrip().startswith("—") and "»" in b:
            issues.append(f"§{i} : dialogue mélangeant tiret et guillemets")
        la, lb = len(plain(a)), len(plain(b))
        if la > 40 and not 0.6 <= lb / la <= 2.2:
            issues.append(f"§{i} : longueur inhabituelle ({la} → {lb} caractères)")
        if still_english(b) or (la > 20 and plain(a) == plain(b)):
            issues.append(f"§{i} : semble resté en anglais")
        if missing := sorted((numbers_of(a) - numbers_of(b)).elements()):
            issues.append(f"§{i} : nombre absent ou changé ({', '.join(missing)})")
        flat = plain(b)
        for name in sorted(names_in(a)):
            if name.lower() not in settled and name not in flat and re.search(rf"(?<!\w){name}(?!\w)", everything):
                issues.append(f"§{i} : « {name} » absent de la traduction")
    return issues


LETTER = "A-Za-z0-9À-ÖØ-öø-ÿ"  # \w of the page's JavaScript is ASCII only: the letters are spelt out


def word_regex(term: str, endings: bool = True) -> str:
    """A regular expression (read by Python and by JavaScript) finding the term as a whole word."""
    tail = "(?:s|es)?" if endings else ""
    return rf"(?<![{LETTER}]){re.escape(term)}{tail}(?![{LETTER}])"


def number_regex(digits: str) -> str:
    """The figure written with or without separators: 1200 finds 1,200, 1 200 and 1.200."""
    return r"(?<![0-9])" + r"[,.   ]?".join(digits) + r"(?![0-9])"


ISSUE = re.compile(r"^§(\d+) : (.*)$", re.DOTALL)


def issue_marks(issue: str) -> dict:
    """Where an issue lies: its paragraph, and what to underline in the original (en) and in the translation (fr).
    Each mark is {"side", "pattern" (a regular expression), "flags"} or {"side", "tags": True} for italic and bold."""
    m = ISSUE.match(issue)
    paragraph, what = (int(m.group(1)), m.group(2)) if m else (None, issue)
    marks: list[dict] = []
    if g := re.fullmatch(r"« (.+?) » devait (?:rester tel quel|être rendu par « (.+) »)", what):
        marks.append({"side": "en", "pattern": word_regex(g.group(1)), "flags": "gi"})
    elif g := re.fullmatch(r"« (.+?) » absent de la traduction", what):
        marks.append({"side": "en", "pattern": word_regex(g.group(1), endings=False), "flags": "g"})
    elif g := re.fullmatch(r"nombre absent ou changé \((.+)\)", what):
        marks += [
            {"side": "en", "pattern": number_regex(d), "flags": "g"}
            for d in dict.fromkeys(x.strip() for x in g.group(1).split(","))
            if d.isdigit()
        ]
    elif what == "italique ou gras perdu":
        marks += [{"side": "en", "tags": True}, {"side": "fr", "tags": True}]
    elif what == "dialogue mélangeant tiret et guillemets":
        marks.append({"side": "fr", "pattern": "[«»]", "flags": "g"})
    elif what == "semble resté en anglais":
        words = "|".join(sorted(ENGLISH_WORDS))
        marks.append({"side": "fr", "pattern": rf"(?<![{LETTER}])(?:{words})(?![{LETTER}])", "flags": "gi"})
    return {"issue": issue, "paragraph": paragraph, "what": what, "marks": marks}


def complete(got: dict | None) -> bool:
    """Every paragraph of the part is translated (a part translated by hand may have some left empty)."""
    return bool(got) and all(got["paragraphs"])


def kept(got: dict | None) -> dict[int, str]:
    """{paragraph number: translation} of the paragraphs of an unfinished part already translated: they are kept."""
    return {i: fr for i, fr in enumerate(got["paragraphs"], 1) if fr} if got else {}


def recheck(source: list[str], got: dict, k: int | set[int], glossary: dict) -> list[str]:
    """The issues of the part once paragraph k (or several) changed: those of k computed again (the part checked once),
    but for the ones acknowledged."""
    ks = {k} if isinstance(k, int) else k

    def at(issue: str) -> int:
        return int(m.group(1)) if (m := ISSUE.match(issue)) else 0

    seen = set(got.get("acknowledged", []))
    fresh = [i for i in check(source, got["paragraphs"], glossary) if at(i) in ks and i not in seen]
    return sorted([i for i in got["issues"] if at(i) not in ks] + fresh, key=at)


# ----------------------------------------------------------------------------------------------- a local model
def to_model(text: str) -> str:
    """Stored text (escaped, with <i>, <b>, <br/>) as a local model should read it: plain characters, tags kept."""
    return html.unescape(text)


def from_model(text: str) -> str:
    """A local model's answer back to stored text: its reasoning dropped, escaped again but for <i>, <b>, <br/>."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    text = re.sub(r"^(?:FR|Français|French|Traduction)\s*:\s*", "", text, flags=re.IGNORECASE)
    escaped = html.escape(text, quote=False)
    return line_breaks(
        re.sub(
            r"&lt;(/?[ib]|br\s*/?)&gt;",
            lambda m: "<br/>" if m.group(1).startswith("br") else f"<{m.group(1)}>",
            escaped,
        )
    )


def local_prompt(
    e: Engine,
    text: str,
    glossary: dict,
    style: list[str],
    context: list[tuple[str, str]],
    refs: list[tuple[str, str]],
) -> tuple[str | None, str]:
    """(system, user) for one paragraph, in the form each family of local models was trained on."""
    source = to_model(text)
    if e.prompt == "translategemma":  # the only form it knows: no room for a glossary or a style sheet
        return None, (
            "You are a professional English (en) to French (fr) translator. Your goal is to accurately convey the "
            "meaning and nuances of the original English text while adhering to French grammar, vocabulary, and "
            "cultural sensitivities.\nProduce only the French translation, without any additional explanations or "
            f"commentary. Please translate the following English text into French:\n\n\n{source}"
        )
    terms, keep = relevant(glossary, text)
    pairs = [*((k, k) for k in keep), *terms.items()]
    background = []
    if refs:
        background.append(
            "Earlier translations naming the same people and places (follow their choices, do not copy them):\n"
            + "\n".join(f"EN: {to_model(en)}\nFR: {to_model(fr)}" for en, fr in refs)
        )
    if context:
        background.append(
            "The paragraphs just before, already translated (for continuity only):\n"
            + "\n".join(f"EN: {to_model(en)}\nFR: {to_model(fr)}" for en, fr in context)
        )
    if e.prompt == "hymt":
        lines = []
        if background:
            lines.append("[Background Information]\n" + "\n\n".join(background) + "\n")
        if pairs:
            lines.append(
                "Reference the following translations:\n" + "\n".join(f"{a} translates to {b}" for a, b in pairs) + "\n"
            )
        tasks = [
            *(f"Editorial decision: {d}" for d in style),
            (
                "Priority when instructions conflict: the reference translations first, then the editorial decisions, "
                "then the earlier translations."
            ),
            *(["Keep the tags <i>, </i>, <b>, </b> and <br/> at their place."] if TAG.search(text) else []),
            (
                "Translate the [Source Text] into French. Only output the translated result without any additional "
                "explanation."
            ),
        ]
        lines.append(f"[Source Text]\n{source}\n")
        lines.append("[Translation Tasks]\n" + "\n".join(f"{i}. {t}" for i, t in enumerate(tasks, 1)))
        return None, "\n".join(lines)
    parts = []
    if pairs:
        parts.append("Glossaire (prioritaire) :\n" + "\n".join(f"- {a} → {b}" for a, b in pairs))
    if style:
        parts.append("Fiche de style :\n" + "\n".join(f"- {d}" for d in style))
    parts += background
    parts.append(f"Paragraphe à traduire :\n{source}")
    return LOCAL_SYSTEM, "\n\n".join(parts)


def translate_local(
    client: ollama.Client,
    e: Engine,
    part: dict,
    glossary: dict,
    style: list[str],
    before: tuple[list[str], list[str]] | None,
    refs: list[tuple[str, str]],
    fixed: dict[int, str],
    wanted: set[str] | None = None,
) -> tuple[list[str], int, int]:
    """One request per paragraph, each with the paragraphs just before it as context: (translations, tokens in, out)."""
    context = list(zip(*before, strict=True))[-LOCAL_CONTEXT:] if before else []
    out, tokens_in, tokens_out = [], 0, 0
    for i, text in enumerate(sendable(part), 1):
        if i in fixed:
            french = fixed[i]
        else:
            names = naming(text, wanted or set()) | names_in(text)
            own_refs = [r for r in refs if naming(r[0], names)][:2]
            system, user = local_prompt(e, text, glossary, style, context, own_refs)
            options = {"num_ctx": 8192, "num_predict": words_of(text) * 8 + 200, **e.options}
            french = ""
            for _ in range(2):
                try:
                    answer, got_in, got_out = client.chat(e.model_id, user, system, options)
                except ollama.OllamaError as exc:
                    raise TranslateError(str(exc)) from exc
                tokens_in, tokens_out = tokens_in + got_in, tokens_out + got_out
                french = balanced("<br/>".join(french_dialogue(line) for line in from_model(answer).split("<br/>")))
                if not re.search(r"</?[ib]>", text):
                    french = re.sub(r"</?[ib]>", "", french)  # formatting the original does not have
                if context and (echo := context[-1][1]) and french.startswith(echo) and len(french) > len(echo):
                    french = french[len(echo) :].lstrip()  # the paragraph before, copied again
                if french:
                    break
            if not french:
                raise TranslateError(f"Partie {part['id']}, §{i} : le modèle local n'a rien rendu.")
        out.append(french)
        context = [*context, (text, french)][-LOCAL_CONTEXT:]
    return out, tokens_in, tokens_out


def translate_part(
    client: anthropic.Anthropic | ollama.Client,
    book: dict,
    part: dict,
    model: str,
    glossary: dict,
    before: tuple[list[str], list[str]] | None,
    memory: dict[str, str] | None = None,
    effort: str = "low",
    style: list[str] | None = None,
    refs: list[tuple[str, str]] | None = None,
    wanted: set[str] | None = None,
    done: dict[int, str] | None = None,
) -> dict:
    """The part translated; `done`: its paragraphs already translated (by hand, or on a web site), kept as they are."""
    source = sendable(part)
    if not source:
        return {"paragraphs": [], "issues": [], "input_tokens": 0, "output_tokens": 0, "usd": 0.0, "reused": 0}
    fixed = reusable(part, memory) | (done or {})
    e = engine(model)
    if e.local:
        merged, tokens_in, tokens_out = translate_local(
            client, e, part, glossary, style or [], before, refs or [], fixed, wanted
        )
        return {
            "paragraphs": merged,
            "issues": check(source, merged, glossary),
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
            "usd": 0.0,
            "reused": len(fixed),
            "model_id": e.model_id,
            "at": datetime.now().isoformat(timespec="seconds"),
        }
    wanted = [i for i in range(1, len(source) + 1) if i not in fixed]
    total, answer = Spent(model=model), []
    if wanted:
        user = request_text(book, part, glossary, before, fixed, style, refs)
        todo_words = sum(words_of(source[i - 1]) for i in wanted)
        for attempt in range(2):
            try:
                text, spent = ask(client, model, user, min(MAX_OUTPUT, int(todo_words * 6) + 2000), effort)
            except Refused as exc:
                exc.spent = total + exc.spent
                raise
            total += spent
            if answer := parse_answer(text, wanted):
                break
            if attempt == 0:
                user += (
                    f"\n\nRappel : une traduction pour chacun des paragraphes {wanted}, chacune précédée de son numéro."
                )
        if not answer:
            raise TranslateError(
                f"Partie {part['id']} : le modèle n'a pas rendu les {len(wanted)} paragraphes attendus."
            )
    new = dict(zip(wanted, (balanced(line_breaks(a)) for a in answer), strict=True))
    merged = [fixed[i] if i in fixed else new[i] for i in range(1, len(source) + 1)]
    return {
        "paragraphs": merged,
        "issues": check(source, merged, glossary),
        "input_tokens": total.input_tokens,
        "output_tokens": total.output_tokens,
        "usd": round(total.usd, 4),
        "reused": len(fixed),
        "model_id": e.model_id,
        "at": datetime.now().isoformat(timespec="seconds"),
    }


def run(
    name: str,
    model: str,
    variant: str,
    selection: list[int],
    max_usd: float,
    redo: bool,
    log: Callable[[str], None] = print,
    glossary_path: Path | None = None,
    memory: dict[str, str] | None = None,
    effort: str = "low",
    should_stop: Callable[[], bool] = lambda: False,
    on_cost: Callable[[float], None] = lambda usd: None,
    style_path: Path | None = None,
    on_refused: Callable[[int], None] = lambda n: None,
) -> Spent:
    """Translate the chosen parts one after the other, saving after each; stops before the ceiling is crossed
    (or as soon as `should_stop()` says so, between two parts). Validated parts are never translated again.
    A part the model declines is left as it was, reported to `on_refused`, and the run goes on with the next one."""
    book = load_book(name)
    e = engine(model)
    client = local_client(e) if e.local else make_client(anthropic_key())
    folder = project_dir(name)
    glossary = load_glossary(glossary_path or default_glossary(name))
    style = load_style(style_path or default_style(name))
    result = load_variant(name, variant, model)
    result.setdefault("model", model)  # a part translated by another model (after a refusal) keeps its own model_id
    done, spent = result["parts"], Spent(model=model)
    by_id = {p["id"]: p for p in book["parts"]}
    for n in selection:
        part = by_id[n]
        if complete(done.get(str(n))) and (not redo or done[str(n)].get("validated")):
            continue
        own = {} if complete(done.get(str(n))) else kept(done.get(str(n)))  # an unfinished part keeps what it has
        if should_stop():
            log("Arrêt demandé.")
            break
        projected = spent.usd + estimate_part(part, model, glossary, memory, own).usd
        if projected > max_usd:
            log(f"Arrêt avant la partie {n} : le plafond de {max_usd:.2f} $ serait dépassé.")
            break
        previous = done.get(str(n - 1))
        before = None
        if previous and (src := sendable(by_id.get(n - 1, {"blocks": []}))):
            pairs = [(en, fr) for en, fr in zip(src, previous["paragraphs"], strict=False) if fr][-CONTEXT_PARAGRAPHS:]
            before = ([en for en, _ in pairs], [fr for _, fr in pairs]) if pairs else None
        wanted = wanted_names(part, glossary)
        refs = references(book, done, n, wanted)
        began = datetime.now()
        try:
            got = translate_part(client, book, part, model, glossary, before, memory, effort, style, refs, wanted, own)
        except Refused as exc:
            spent += exc.spent
            on_cost(spent.usd)
            on_refused(n)
            log(
                f"Partie {n}/{len(book['parts'])} : refusée par {e.label}, laissée telle quelle ({exc.spent.usd:.3f} $)"
            )
            continue
        if own and str(n) in done:  # what was said about the paragraphs kept still holds
            old = done[str(n)]
            got["acknowledged"] = old.get("acknowledged", [])
            got["origins"] = old.get("origins", {})
            got["issues"] = [i for i in got["issues"] if i not in got["acknowledged"]]
        done[str(n)] = got
        write_json(folder / f"{variant}.json", result)
        spent += Spent(got["input_tokens"], got["output_tokens"], model)
        on_cost(spent.usd)
        flag = f"  ⚠ {len(got['issues'])} point(s) à vérifier" if got["issues"] else ""
        flag += f"  ({got['reused']} paragraphe(s) repris de la mémoire)" if got.get("reused") else ""
        cost = (
            f"{(datetime.now() - began).total_seconds():.0f} s, en local"
            if e.local
            else f"{got['usd']:.3f} $ (total {spent.usd:.3f} $)"
        )
        log(f"Partie {n}/{len(book['parts'])} : {part['words']} mots, {cost}{flag}")
    return spent


ONE_AROUND = 3  # a paragraph sent again alone comes with the translated paragraphs around it, as context


def paragraph_request(
    name: str, variant: str, n: int, k: int, model: str
) -> tuple[dict, dict, dict, list[str], dict | None, list[str], dict]:
    """What translating again paragraph k of part n needs: (book, part, glossary, style, the part's translation,
    the source paragraphs, the window around k: {"part", "fixed", "target"})."""
    book = load_book(name)
    if not 1 <= n <= len(book["parts"]):
        raise TranslateError("Partie inconnue.")
    part = book["parts"][n - 1]
    source = sendable(part)
    if not 1 <= k <= len(source):
        raise TranslateError("Paragraphe inconnu.")
    engine(model)
    got = load_variant(name, variant)["parts"].get(str(n))
    french = got["paragraphs"] if got else [""] * len(source)
    around = [
        i for i in range(max(1, k - ONE_AROUND), min(len(source), k + ONE_AROUND - 1) + 1) if i == k or french[i - 1]
    ]
    window = {
        "part": {
            "id": n,
            "title": part["title"],
            "words": words_of(source[k - 1]),
            "blocks": [["p", source[i - 1]] for i in around],
        },
        "fixed": {j: french[i - 1] for j, i in enumerate(around, 1) if i != k},
        "target": around.index(k) + 1,
    }
    glossary = load_glossary(default_glossary(name))
    return book, part, glossary, load_style(default_style(name)), got, source, window


def estimate_paragraph(name: str, variant: str, n: int, k: int, model: str) -> Spent:
    _, _, glossary, _, _, _, window = paragraph_request(name, variant, n, k, model)
    one = {"blocks": [["p", window["part"]["blocks"][window["target"] - 1][1]]]}
    cost = estimate_part(one, model, glossary)
    context = sum(len(t) for _, t in window["part"]["blocks"]) + sum(len(t) for t in window["fixed"].values())
    return cost + Spent(math.ceil(context / CHARS_PER_TOKEN), 0, model)


BRIEF = ("book", "part", "glossary", "style", "got", "source", "window")


def paragraph_brief(name: str, variant: str, n: int, k: int, model: str) -> dict:
    """Paragraph k of part n with all a model needs to work on it again: the window around it, its current
    translation and points to check, and earlier translations naming the same people and places."""
    book, part, glossary, style, got, source, window = paragraph_request(name, variant, n, k, model)
    wanted = wanted_names(part, glossary)
    done = load_variant(name, variant)["parts"]
    refs = [
        r
        for r in references(book, done, n + 1, naming(source[k - 1], wanted) | names_in(source[k - 1]))
        if r[0] != source[k - 1]
    ]
    return dict(zip(BRIEF, (book, part, glossary, style, got, source, window), strict=True)) | {
        "current": got["paragraphs"][k - 1] if got else "",
        "flagged": [i.split(" : ", 1)[1] for i in (got or {}).get("issues", []) if i.startswith(f"§{k} ")],
        "wanted": wanted,
        "refs": refs,
    }


def claude_context(b: dict) -> str:
    """The request text that puts the paragraph in its context, its current translation and points to check after."""
    w, t = b["window"], b["window"]["target"]
    user = request_text(b["book"], w["part"], b["glossary"], None, w["fixed"], b["style"], b["refs"][:REFERENCES])
    if b["current"]:
        user += f"\n\nTraduction actuelle de [[{t}]], à améliorer : {b['current']}"
    if b["flagged"]:
        user += "\nPoints signalés par la vérification : " + " ; ".join(b["flagged"])
    return user


def translate_paragraph(
    name: str, variant: str, n: int, k: int, model: str, effort: str = "low", note: str = ""
) -> dict:
    """Paragraph k of part n translated again, alone, with the paragraphs around it as context, the current
    translation and its points to check (the model is asked to do better), and an instruction of the user's.
    Nothing is saved: the page shows the proposal, which replaces the current text only if the user wants it."""
    b = paragraph_brief(name, variant, n, k, model)
    glossary, style, got, source, window = (b[x] for x in BRIEF[2:])
    wanted, refs = b["wanted"], b["refs"]
    e = engine(model)
    if e.local:
        client = local_client(e)
        context = [(source[i - 1], fr) for i, fr in enumerate(got["paragraphs"] if got else [], 1) if fr and i < k]
        context = context[-LOCAL_CONTEXT:]
        before = ([en for en, _ in context], [fr for _, fr in context]) if context else None
        extra = [f"Consigne pour ce paragraphe : {note.strip()}"] if note.strip() else []
        one = {"id": n, "blocks": [["p", source[k - 1]]]}
        merged, tokens_in, tokens_out = translate_local(
            client, e, one, glossary, [*style, *extra], before, refs[:2], {}, wanted
        )
        text, spent = merged[0], Spent(tokens_in, tokens_out, model)
    else:
        client = make_client(anthropic_key())
        user, t = claude_context(b), window["target"]
        if note.strip():
            user += f"\nConsigne du lecteur pour ce paragraphe : {note.strip()}"
        user += f"\n\nRéponds uniquement avec [[{t}]] suivi de sa nouvelle traduction."
        spent, answer = Spent(model=model), None
        for attempt in range(2):
            try:
                text, cost = ask(client, model, user, min(MAX_OUTPUT, words_of(source[k - 1]) * 6 + 2000), effort)
            except Refused as exc:
                exc.spent = spent + exc.spent
                raise
            spent += cost
            if answer := parse_answer(text, [t]):
                break
            if attempt == 0:
                user += f"\n\nRappel : la traduction du paragraphe [[{t}]], précédée de son numéro."
        if not answer:
            raise TranslateError("Le modèle n'a pas rendu le paragraphe demandé.")
        text = balanced(line_breaks(answer[0]))
    paragraphs = list(got["paragraphs"]) if got else [""] * len(source)
    paragraphs[k - 1] = text
    issues = [i for i in check(source, paragraphs, glossary) if i.startswith(f"§{k} ")]
    return {
        "text": text,
        "issues": issues,
        "usd": round(spent.usd, 4) if not e.local else 0.0,
        "input_tokens": spent.input_tokens,
        "output_tokens": spent.output_tokens,
        "model": model,
    }


CHAT_SYSTEM = (
    SYSTEM.rsplit("\n- Les paragraphes sont numérotés", 1)[0]
    + """

Ici, tu discutes avec le lecteur d'un seul paragraphe, marqué [[n]] dans le passage qu'on te donne (les autres \
servent de contexte). Il pose une question, conteste un choix ou demande une retouche. Ta réponse suit le schéma JSON :
- reply : ce que tu lui réponds, en français, en quelques phrases ; explique tes choix s'il le demande.
- translation : la nouvelle traduction complète du paragraphe si tu en proposes une, selon les règles ci-dessus ; \
une chaîne vide sinon.
- glossary : seulement quand la discussion fixe la traduction d'un nom, d'un lieu ou d'un terme propre au livre qui \
doit rester la même partout et n'est pas déjà dans le glossaire : {en, fr}, fr vide pour garder le terme anglais tel \
quel. Une liste vide sinon.
- style : seulement quand la discussion fixe une décision valable pour tout le livre (tutoiement entre deux \
personnages, voix d'un personnage, temps du récit…) absente de la fiche de style : une ligne courte par décision. Une \
liste vide sinon.
Le lecteur décide seul d'ajouter ou non ces lignes : n'en propose que si le choix doit vraiment valoir pour tout le livre."""
)
CHAT_SCHEMA = {
    "type": "object",
    "properties": {
        "reply": {"type": "string"},
        "translation": {"type": "string"},
        "glossary": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"en": {"type": "string"}, "fr": {"type": "string"}},
                "required": ["en", "fr"],
                "additionalProperties": False,
            },
        },
        "style": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["reply", "translation", "glossary", "style"],
    "additionalProperties": False,
}
CHAT_OVERHEAD = 600  # the conversation's own instructions, in tokens
CHAT_REPLY = 800  # what the answer adds to a new translation of the paragraph, in tokens


def estimate_chat(name: str, variant: str, n: int, k: int, model: str, messages: list[dict]) -> Spent:
    base = estimate_paragraph(name, variant, n, k, model)
    said = sum(len(m["content"]) for m in messages)
    return Spent(
        base.input_tokens + CHAT_OVERHEAD + math.ceil(said / CHARS_PER_TOKEN), base.output_tokens + CHAT_REPLY, model
    )


def chat_paragraph(
    name: str, variant: str, n: int, k: int, model: str, messages: list[dict], effort: str = "low"
) -> dict:
    """The model's answer in a conversation about paragraph k of part n. `messages`: the conversation so far, the
    reader's and the model's turns (as `turn` gave them back), ending with the reader's. The first one is sent after
    the paragraph in its context. The answer may carry a new translation and lines for the glossary or the style
    sheet: nothing is saved, the page offers each of them."""
    if engine(model).local:
        raise TranslateError("La discussion se fait avec un modèle Claude.")
    b = paragraph_brief(name, variant, n, k, model)
    t, source = b["window"]["target"], b["source"]
    opening = claude_context(b) + f"\n\nOn discute du paragraphe [[{t}]]. Message du lecteur : "
    sent = [{"role": m["role"], "content": (opening if i == 0 else "") + m["content"]} for i, m in enumerate(messages)]
    config = effort_config(effort) | {"format": {"type": "json_schema", "schema": CHAT_SCHEMA}}
    tokens = min(MAX_OUTPUT, words_of(source[k - 1]) * 6 + 4000)
    response, spent = call(make_client(anthropic_key()), model, CHAT_SYSTEM, sent, tokens, config)
    if response.stop_reason == "max_tokens":
        raise TranslateError("La réponse a été coupée : posez une question plus courte, ou baissez la réflexion.")
    turn = "".join(x.text for x in response.content if x.type == "text")
    try:
        data = json.loads(turn)
    except json.JSONDecodeError as exc:
        raise TranslateError("La réponse du modèle n'est pas lisible : réessayez.") from exc
    translation = re.sub(r"^\s*\[\[\d+\]\]\s*", "", data["translation"]).strip()
    translation = balanced(line_breaks(translation)) if translation else ""
    issues = []
    if translation:
        paragraphs = list(b["got"]["paragraphs"]) if b["got"] else [""] * len(source)
        paragraphs[k - 1] = translation
        issues = [i for i in check(source, paragraphs, b["glossary"]) if i.startswith(f"§{k} ")]
    known = {x.lower() for x in [*b["glossary"]["terms"], *b["glossary"]["keep"]]}
    terms = {}
    for g in data["glossary"]:
        en = " ".join(g["en"].split())
        if en and en.lower() not in known:
            terms.setdefault(en.lower(), {"en": en, "fr": " ".join(g["fr"].split())})
    decided = {same_decision(d) for d in b["style"]}
    style = [
        x for x in dict.fromkeys(" ".join(d.split()) for d in data["style"]) if x and same_decision(x) not in decided
    ]
    return {
        "reply": data["reply"].strip(),
        "translation": translation,
        "issues": issues,
        "glossary": list(terms.values()),
        "style": style,
        "turn": turn,
        "usd": round(spent.usd, 4),
        "input_tokens": spent.input_tokens,
        "output_tokens": spent.output_tokens,
        "model": model,
    }


def anthropic_key() -> str:
    key = settings.load_keys().get("anthropic", "")
    if not key:
        raise TranslateError("Aucune clé Anthropic : ajoutez-la dans Réglages.")
    return key


def local_client(e: Engine) -> ollama.Client:
    """A client for Ollama, once it is known to be running with this model installed."""
    try:
        models = ollama.installed()
    except ollama.OllamaError as exc:
        raise TranslateError(str(exc)) from exc
    if not any(ollama.same_model(m["name"], e.model_id) for m in models):
        raise TranslateError(f"{e.label or e.model_id} n'est pas installé dans Ollama : téléchargez-le d'abord.")
    return make_local_client()


# ----------------------------------------------------------------------------------------------- glossary from a published translation
TERMS_SCHEMA = {
    "type": "object",
    "properties": {
        "terms": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"en": {"type": "string"}, "fr": {"type": "string"}},
                "required": ["en", "fr"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["terms"],
    "additionalProperties": False,
}
TERMS_SYSTEM = (
    "On te donne le même chapitre d'un roman en anglais puis dans sa traduction française publiée. Relève les termes "
    "spéciaux du livre qui reviennent : noms de personnages, de lieux, de vaisseaux, d'organisations, de peuples, "
    "grades, objets et jargon inventé. Pour chacun, donne la forme anglaise exacte et la forme française exacte "
    "employée par la traduction (la même si le nom n'est pas traduit). Ignore les mots courants et ce qui n'apparaît "
    "pas dans les deux textes. Au plus 40 termes, les plus caractéristiques d'abord."
)


def section_texts(path: Path, min_words: int = 800) -> list[tuple[str, int]]:
    files = epubwork.load(path)
    out = []
    for name in epubwork.spine(files):
        paras = [plain(t) for tag, t in read_blocks(epubwork.decode(files[name]) or "") if tag != "hr"]
        words = sum(len(p.split()) for p in paras)
        if words >= min_words:
            out.append(("\n".join(paras), words))
    return out


def aligned_chapters(en: list[tuple[str, int]], fr: list[tuple[str, int]]) -> list[tuple[str, str]]:
    """Chapters of the two editions matched by their place in the book (the share of the words read before them)."""

    def spans(items: list[tuple[str, int]]) -> list[tuple[float, float]]:
        total, seen, out = sum(w for _, w in items) or 1, 0, []
        for _, w in items:
            out.append((seen / total, (seen + w) / total))
            seen += w
        return out

    pairs = []
    fr_spans = spans(fr)
    for (text, words), (a0, a1) in zip(en, spans(en), strict=True):
        best = max(range(len(fr)), key=lambda j: min(a1, fr_spans[j][1]) - max(a0, fr_spans[j][0]))
        overlap = min(a1, fr_spans[best][1]) - max(a0, fr_spans[best][0])
        union = max(a1, fr_spans[best][1]) - min(a0, fr_spans[best][0])
        ratio = fr[best][1] / words
        if overlap / union >= 0.6 and 0.95 <= ratio <= 1.45:
            pairs.append((text, fr[best][0]))
    return pairs


def learn_terms(en_epub: Path, fr_epub: Path, store: Path, max_usd: float, log: Callable[[str], None] = print) -> float:
    """Ask a small model which special terms the French edition uses, chapter by chapter; counts are kept in `store`."""
    key = settings.load_keys().get("anthropic", "")
    if not key:
        raise TranslateError("Aucune clé Anthropic : ajoutez-la dans Réglages.")
    data = read_json(store) if store.exists() else {"terms": {}, "done": []}
    pairs = aligned_chapters(section_texts(en_epub), section_texts(fr_epub))
    log(f"{len(pairs)} chapitres alignés entre {en_epub.name} et {fr_epub.name}")
    spent = 0.0
    for i, (en_text, fr_text) in enumerate(pairs):
        tag = f"{en_epub.name}|{i}"
        if tag in data["done"]:
            continue
        if spent >= max_usd:
            log(f"Arrêt : plafond de {max_usd:.2f} $ atteint.")
            break
        user = f"ANGLAIS :\n{en_text}\n\nFRANÇAIS :\n{fr_text}"
        answer, cost = ai.ask(key, TERMS_SYSTEM, [ai.text_block(user)], TERMS_SCHEMA, max_tokens=3000)
        spent += cost.usd
        for term in answer["terms"]:
            en, fr = term["en"].strip(), term["fr"].strip()
            if en and fr:
                slot = data["terms"].setdefault(en.lower(), {"en": en, "fr": {}})
                slot["fr"][fr] = slot["fr"].get(fr, 0) + 1
        data["done"].append(tag)
        write_json(store, data)
    log(f"{spent:.3f} $ dépensés.")
    return spent


def propose_glossary(store: Path, min_count: int = 3, share: float = 0.6) -> tuple[dict[str, str], list[str]]:
    """(terms to translate, terms to keep) from the counts: seen in `min_count` chapters, one rendering in `share` of them."""
    terms, keep = {}, []
    for slot in read_json(store)["terms"].values():
        total = sum(slot["fr"].values())
        fr, count = max(slot["fr"].items(), key=lambda kv: kv[1])
        if total < min_count or count / total < share:
            continue
        if fr.lower() == slot["en"].lower():
            keep.append(slot["en"])
        else:
            terms[slot["en"]] = fr
    return terms, sorted(keep, key=str.lower)


# ----------------------------------------------------------------------------------------------- the translated EPUB
CSS = """body { font-family: serif; line-height: 1.4; margin: 5%; }
p { margin: 0 0 .6em; text-indent: 0; text-align: justify; hyphens: auto; -webkit-hyphens: auto; orphans: 2; widows: 2; }
h1, h2, h3 { text-align: center; margin: 1.2em 0 .8em; }
hr { border: 0; text-align: center; margin: 1em 0; }
.en { color: #666; font-size: .88em; }
.pair { margin: 0 0 1em; }
table.pair { width: 100%; table-layout: fixed; border-collapse: collapse; }
table.pair td { vertical-align: top; padding: 0 .6em 0 0; width: 50%; }
"""


def xhtml(title: str, body: str, lang: str = "fr") -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
        f'<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="{lang}" lang="{lang}"><head><title>{html.escape(title)}</title>'
        f'<link rel="stylesheet" type="text/css" href="style.css"/></head><body>\n{body}\n</body></html>\n'
    )


def render(tag: str, text: str, css: str = "", lang: str = "") -> str:
    attrs = (f' class="{css}"' if css else "") + (f' lang="{lang}"' if lang else "")
    if tag == "hr":
        return "<hr/>"
    if tag in HEADINGS:
        return f"<{tag}{attrs}>{text}</{tag}>"
    if tag == "blockquote":
        return f"<blockquote><p{attrs}>{text}</p></blockquote>"
    return f"<p{attrs}>{text}</p>"


class EpubText(HTMLParser):
    """Normalize saved/model HTML to XML, applying typography to decoded text only."""

    def __init__(self, french: bool) -> None:
        super().__init__(convert_charrefs=True)
        self.french = french
        self.out: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in ("i", "b", "em", "strong"):
            self.out.append("<" + {"em": "i", "strong": "b"}.get(tag, tag) + ">")
        elif tag == "br":
            self.out.append("<br/>")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("i", "b", "em", "strong"):
            self.out.append("</" + {"em": "i", "strong": "b"}.get(tag, tag) + ">")

    def handle_data(self, text: str) -> None:
        if self.french:
            text = epubwork.nbsp_french(text)[0]
        self.out.append(html.escape(text, quote=False))


def epub_text(text: str, french: bool = False) -> str:
    reader = EpubText(french)
    reader.feed(text)
    reader.close()
    return balanced("".join(reader.out))


def section_body(rows: list[tuple[str, str, str | None]], layout: str | None) -> str:
    """The page of one section: translation only, or each paragraph with its original (one under the other, or two columns)."""
    out = []
    for tag, source, french in rows:
        if tag == "hr":
            out.append("<hr/>")
        elif layout is None or french is None:
            out.append(render(tag, french if french is not None else source, lang="" if french is not None else "en"))
        elif layout == "columns":
            out.append(
                f'<table class="pair"><tr><td class="en" lang="en">{render("p", source)}</td>'
                f"<td>{render('p', french)}</td></tr></table>"
                if tag not in HEADINGS
                else render(tag, french)
            )
        else:
            out.append(f'<div class="pair">{render(tag, source, "en", "en")}{render(tag, french)}</div>')
    return "\n".join(out)


SITE_NAMES = {"google": "Google Traduction", "deepl": "DeepL", "bing": "Bing Traducteur"}


def default_title(book: dict, original: dict | None, layout: str | None) -> str:
    """The original's title (the library's, without a series in brackets) and what this book is. A dash, not
    brackets: the library groups a title in brackets with the original as one work."""
    base = (original or {}).get("title") or book["title"]
    return f"{base} — {'bilingue' if layout else 'traduction'}"


def translators(data: dict) -> list[str]:
    """Who translated: the models (most parts first), then the web sites pasted from and the hand corrections."""
    models = Counter(p.get("model_id") or data.get("model") or "" for p in data["parts"].values())
    names = []
    for model, _ in models.most_common():
        if model and model != "web":
            names.append(claude_label(model))
    origins = {o for p in data["parts"].values() for o in p.get("origins", {}).values()}
    names += [SITE_NAMES[o] for o in SITE_NAMES if o in origins]
    if "main" in origins:
        names.append("corrections à la main")
    return list(dict.fromkeys(names))


def metadata_of(book: dict, data: dict, original: dict | None, layout: str | None, included: int, flagged: int) -> str:
    """The OPF metadata after the title: authors, translators, languages, the original as the source (its ISBN is not
    this book's), the series, the year, a description and the subjects."""
    original = original or {}
    esc = html.escape
    author = original.get("author") or book["author"]
    people = [p.strip() for p in re.split(r"\s*;\s*|\s+&\s+", author) if p.strip()] if author else []
    out = "".join(
        f'<dc:creator id="aut{i}">{esc(p)}</dc:creator>'
        f'<meta refines="#aut{i}" property="role" scheme="marc:relators">aut</meta>'
        for i, p in enumerate(people, 1)
    )
    who = translators(data)
    out += "".join(
        f'<dc:contributor id="trl{i}">{esc(t)}</dc:contributor>'
        f'<meta refines="#trl{i}" property="role" scheme="marc:relators">trl</meta>'
        for i, t in enumerate(who, 1)
    )
    out += "<dc:language>fr</dc:language>" + ("<dc:language>en</dc:language>" if layout else "")
    source_title = original.get("title") or book["title"]
    isbn = epub_meta.clean_isbn(original.get("isbn"))
    out += f"<dc:source>{esc(f'urn:isbn:{isbn}' if isbn else source_title)}</dc:source>"
    if original.get("year"):
        out += f"<dc:date>{int(original['year'])}</dc:date>"
    kind = "bilingue anglais-français" if layout else "française"
    text = (
        f"Traduction personnelle {kind} de « {source_title} »{f' ({author})' if author else ''}"
        f"{', par ' + ', '.join(who) if who else ''}, faite avec Bibliothèque le {datetime.now():%d/%m/%Y}. "
        f"{included} parties sur {len(book['parts'])}"
        f"{f', dont {flagged} avec des points à vérifier' if flagged else ''}."
    )
    if original.get("summary"):
        text += f"\n\nL'original : {original['summary']}"
    out += f"<dc:description>{esc(text)}</dc:description>"
    subjects = original.get("subjects") or []
    if isinstance(subjects, str):
        try:
            subjects = json.loads(subjects)
        except ValueError:
            subjects = [subjects]
    for subject in dict.fromkeys([*subjects, "Traduction automatique"]):
        out += f"<dc:subject>{esc(str(subject))}</dc:subject>"
    if series := original.get("series"):
        index = original.get("series_index")
        number = f"{index:g}" if isinstance(index, int | float) else ""
        out += f'<meta name="calibre:series" content="{esc(series)}"/>'
        out += f'<meta property="belongs-to-collection" id="series">{esc(series)}</meta>'
        out += '<meta refines="#series" property="collection-type">series</meta>'
        if number:
            out += f'<meta name="calibre:series_index" content="{number}"/>'
            out += f'<meta refines="#series" property="group-position">{number}</meta>'
    return out


def export(
    name: str,
    variant: str,
    out: Path,
    layout: str | None = None,
    title: str | None = None,
    only_translated: bool = False,
    original: dict | None = None,
) -> dict:
    """Write the translation as an EPUB: French only, or bilingual (layout 'interleaved' or 'columns').
    `original` is the library's record of the original book (title, author, series, year, isbn, summary, subjects):
    the translation goes in the same series, and names the original as its source."""
    book = load_book(name)
    data = load_variant(name, variant)
    done = data["parts"]
    if not done:
        raise TranslateError("Rien à exporter : aucune partie n'est traduite.")
    structural = book.get("structural_sections")
    source_files = None
    source_path = Path(book.get("source") or "")
    if structural is None and source_path.is_file():
        try:
            source_files = epubwork.load(source_path)
            structural = structural_sections(source_files)
        except (OSError, zipfile.BadZipFile):
            pass
    replaced = set((structural or {}).get("toc", []) + (structural or {}).get("cover", []))
    sections: dict[str, list[tuple[str, str, str | None]]] = {}
    missing, unfinished, omitted, included, flagged = [], [], [], 0, 0
    for part in book["parts"]:
        if part["section"] in replaced:
            continue
        got = done.get(str(part["id"]))
        if not got and only_translated:
            omitted.append(part["id"])
            continue
        if not got:
            missing.append(part["id"])
        elif not complete(got) or len(got["paragraphs"]) < len(sendable(part)):
            unfinished.append(part["id"])  # its paragraphs not translated yet stay in English
        included += 1
        flagged += bool(got and got["issues"])  # points to check do not keep a part out: it goes in as it is
        french = iter(got["paragraphs"]) if got else None
        rows = sections.setdefault(part["section"], [])
        for tag, text in part["blocks"]:
            fr = next(french, None) if french and tag != "hr" else None
            rows.append((tag, epub_text(text), epub_text(tidy_dialogue(line_breaks(fr)), french=True) if fr else None))
    if not sections:
        raise TranslateError("Rien à exporter : aucune partie n'est traduite.")
    label = title or default_title(book, original, layout)
    pages = []
    for i, rows in enumerate(sections.values(), 1):
        heading = next((f if f else s for tag, s, f in rows if tag in HEADINGS), None) or next(
            (f or s for _, s, f in rows), f"Partie {i}"
        )
        pages.append((f"s{i:03d}.xhtml", plain(heading)[:80] or f"Partie {i}", section_body(rows, layout)))
    cover_path = next(iter(sorted(project_dir(name).glob("cover.*"))), None)
    cover = (cover_path.name, cover_path.read_bytes()) if cover_path else None
    if cover is None and source_path.is_file():
        try:
            cover = find_cover(source_files if source_files is not None else epubwork.load(source_path))
        except (OSError, zipfile.BadZipFile):
            pass
    uid = f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, f'bibliotheque:{name}:{variant}:{layout or "fr"}')}"
    manifest = [f'<item id="{f[:-6]}" href="{f}" media-type="application/xhtml+xml"/>' for f, _, _ in pages]
    manifest += [
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        '<item id="css" href="style.css" media-type="text/css"/>',
    ]
    meta_cover = ""
    if cover:
        media = "image/png" if Path(cover[0]).suffix.lower() == ".png" else "image/jpeg"
        manifest.append(
            f'<item id="cover-image" href="{html.escape(cover[0], quote=True)}" media-type="{media}" properties="cover-image"/>'
        )
        manifest.append(
            '<item id="cover-page" href="cover.xhtml" media-type="application/xhtml+xml" properties="svg"/>'
        )
        meta_cover = '<meta name="cover" content="cover-image"/>'
    cover_ref = '<reference type="cover" title="Couverture" href="cover.xhtml"/>' if cover else ""
    opf = (
        '<?xml version="1.0" encoding="utf-8"?>\n<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f'<dc:identifier id="uid">{uid}</dc:identifier><dc:title>{html.escape(label)}</dc:title>'
        + metadata_of(book, data, original, layout, included, flagged)
        + f'<meta property="dcterms:modified">{datetime.now().strftime("%Y-%m-%dT%H:%M:%SZ")}</meta>{meta_cover}</metadata>'
        f'<manifest>{"".join(manifest)}</manifest><spine toc="ncx">'
        + ('<itemref idref="cover-page"/>' if cover else "")
        + '<itemref idref="nav" linear="no"/>'
        + "".join(f'<itemref idref="{f[:-6]}"/>' for f, _, _ in pages)
        + f'</spine><guide>{cover_ref}<reference type="toc" title="Sommaire" href="nav.xhtml"/></guide></package>'
    )
    nav = xhtml(
        label,
        '<nav xmlns:epub="http://www.idpf.org/2007/ops" epub:type="toc" id="toc"><h1>Sommaire</h1><ol>'
        + "".join(f'<li><a href="{f}">{html.escape(t)}</a></li>' for f, t, _ in pages)
        + '</ol></nav><nav xmlns:epub="http://www.idpf.org/2007/ops" epub:type="landmarks" hidden="hidden"><ol>'
        + ('<li><a epub:type="cover" href="cover.xhtml">Couverture</a></li>' if cover else "")
        + '<li><a epub:type="toc" href="nav.xhtml">Sommaire</a></li>'
        + f'<li><a epub:type="bodymatter" href="{pages[0][0]}">Début du livre</a></li></ol></nav>',
    )
    ncx = (
        '<?xml version="1.0" encoding="utf-8"?>\n<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
        f'<head><meta name="dtb:uid" content="{uid}"/></head><docTitle><text>{html.escape(label)}</text></docTitle><navMap>'
        + "".join(
            f'<navPoint id="n{i}" playOrder="{i}"><navLabel><text>{html.escape(t)}</text></navLabel><content src="{f}"/></navPoint>'
            for i, (f, t, _) in enumerate(pages, 1)
        )
        + "</navMap></ncx>"
    )
    # A malformed chapter can stop an EPUB reader at the bad entity and hide its entire ending.
    documents = {f: xhtml(t, body) for f, t, body in pages}
    documents.update({"content.opf": opf, "nav.xhtml": nav, "toc.ncx": ncx})
    if cover:
        documents["cover.xhtml"] = epubwork.cover_page(cover[0], cover[1])
    for filename, document in documents.items():
        try:
            ET.fromstring(document)
        except ET.ParseError as exc:
            raise TranslateError(f"EPUB invalide ({filename}) : {exc}") from exc
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
            compress_type=zipfile.ZIP_DEFLATED,
        )
        z.writestr("OEBPS/content.opf", opf, compress_type=zipfile.ZIP_DEFLATED)
        z.writestr("OEBPS/nav.xhtml", nav, compress_type=zipfile.ZIP_DEFLATED)
        z.writestr("OEBPS/toc.ncx", ncx, compress_type=zipfile.ZIP_DEFLATED)
        z.writestr("OEBPS/style.css", CSS, compress_type=zipfile.ZIP_DEFLATED)
        if cover:
            z.writestr(f"OEBPS/{cover[0]}", cover[1], compress_type=zipfile.ZIP_DEFLATED)
            z.writestr("OEBPS/cover.xhtml", documents["cover.xhtml"], compress_type=zipfile.ZIP_DEFLATED)
        for f, _, _ in pages:
            z.writestr(f"OEBPS/{f}", documents[f], compress_type=zipfile.ZIP_DEFLATED)
    return {
        "title": label,
        "sections": len(pages),  # the chapters (pages) of the original: a chapter holds one part or more
        "parts": included,
        "total_parts": len(book["parts"]),
        "with_issues": flagged,
        "unfinished_parts": unfinished,
        "untranslated_parts": missing,
        "omitted_parts": omitted,
        "has_cover": bool(cover),
        "path": str(out),
    }


# ----------------------------------------------------------------------------------------------- command line
def table(book: dict, variants: list[str], name: str) -> str:
    states = {v: load_variant(name, v)["parts"] for v in variants}
    lines = ["  n  mots  titre" + "".join(f"  {v[:8]:>8}" for v in variants)]
    for p in book["parts"]:
        cells = "".join(
            f"  {('⚠' if states[v][str(p['id'])]['issues'] else '✓') if str(p['id']) in states[v] else '·':>8}"
            for v in variants
        )
        lines.append(f"{p['id']:3d} {p['words']:5d}  {p['title'][:40]:<40}{cells}")
    return "\n".join(lines)


def variants_of(name: str) -> list[str]:
    return sorted(p.stem for p in project_dir(name).glob("*.json") if p.stem not in RESERVED)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="biblio.translate", description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("split", help="cut an EPUB into parts and create the project")
    p.add_argument("epub", type=Path)
    p.add_argument("--name", required=True)
    p.add_argument("--words", type=int, default=PART_WORDS)
    p = sub.add_parser("parts", help="list the parts and which variants translated them")
    p.add_argument("name")
    for command in ("estimate", "run"):
        p = sub.add_parser(
            command, help="cost of the translation" if command == "estimate" else "translate (needs --yes)"
        )
        p.add_argument("name")
        p.add_argument(
            "--model", default="sonnet", help=f"{', '.join([*MODELS, *LOCAL_MODELS])} or ollama:<installed model>"
        )
        p.add_argument("--variant", help="name of this attempt (default: the model)")
        p.add_argument("--parts", help="e.g. 1-3,7 (default: all)")
        p.add_argument("--glossary", type=Path)
        p.add_argument("--no-memory", action="store_true", help="ignore the paragraphs already translated elsewhere")
        if command == "run":
            p.add_argument("--max-usd", type=float, help="ceiling in dollars (default: twice the estimate)")
            p.add_argument("--yes", action="store_true", help="really send the text to Claude")
            p.add_argument("--redo", action="store_true", help="translate again the parts already done")
            p.add_argument(
                "--effort",
                choices=("low", "medium", "high", "default"),
                default="low",
                help="how long the model reasons first: low (default) is the cheapest, default lets the model decide",
            )
    p = sub.add_parser("learn", help="learn the special terms of a book from its published French edition")
    p.add_argument("en", type=Path)
    p.add_argument("fr", type=Path)
    p.add_argument("--store", type=Path, required=True)
    p.add_argument("--max-usd", type=float, default=1.0)
    p = sub.add_parser("show", help="print a part, original and translation")
    p.add_argument("name")
    p.add_argument("part", type=int)
    p.add_argument("--variant")
    p = sub.add_parser("export", help="write the translation as an EPUB")
    p.add_argument("name")
    p.add_argument("--variant", required=True)
    p.add_argument("--bilingual", nargs="?", const="interleaved", choices=("interleaved", "columns"))
    p.add_argument("--title")
    p.add_argument("--out", type=Path)
    p.add_argument("--only-translated", action="store_true")
    args = parser.parse_args(argv)
    os.environ.setdefault("BIBLIO_SECRETS", str(data_dir() / "secrets.toml"))
    try:
        return dispatch(args)
    except TranslateError as exc:
        print(exc, file=sys.stderr)
        return 1


def dispatch(args: argparse.Namespace) -> int:
    if args.command == "split":
        folder = create_project(args.epub, args.name, args.words)
        book = read_json(folder / "source.json")
        print(f"{len(book['parts'])} parties, {sum(p['words'] for p in book['parts'])} mots : {folder}")
        print(table(book, [], args.name))
        return 0
    if args.command == "learn":
        learn_terms(args.en, args.fr, args.store, args.max_usd)
        return 0
    book = load_book(args.name)
    if args.command == "parts":
        print(table(book, variants_of(args.name), args.name))
        return 0
    if args.command in ("estimate", "run"):
        selection = parse_parts(args.parts, len(book["parts"]))
        variant = args.variant or args.model
        glossary_path = args.glossary or default_glossary(args.name)
        glossary = load_glossary(glossary_path)
        done = load_variant(args.name, variant)["parts"]
        memory = {} if args.no_memory else build_memory(variant, exclude=args.name)
        todo = [
            n
            for n in selection
            if args.command == "estimate" or str(n) not in done or (args.redo and not done[str(n)].get("validated"))
        ]
        total = Spent(model=args.model)
        for n in todo:
            total += estimate_part(book["parts"][n - 1], args.model, glossary, memory)
        print(f"Mémoire de traduction : {len(memory)} paragraphes.")
        print(
            f"{len(todo)} partie(s), {engine(args.model).model_id} : environ {total.usd:.2f} $ "
            f"({total.input_tokens} tokens en entrée, {total.output_tokens} en sortie)"
            + (f", environ {minutes(total):.0f} min en local" if engine(args.model).local else "")
        )
        if args.command == "run":
            if not args.yes:
                print("Rien n'est envoyé : ajoutez --yes pour lancer la traduction.")
                return 0
            ceiling = args.max_usd or round(total.usd * 2, 2)
            print(f"Plafond : {ceiling:.2f} $ (le double de l'estimation, sauf --max-usd).")
            spent = run(
                args.name,
                args.model,
                variant,
                selection,
                ceiling,
                args.redo,
                glossary_path=glossary_path,
                memory=memory,
                effort=args.effort,
            )
            print(f"Terminé : {spent.usd:.3f} $ dépensés.")
        return 0
    if args.command == "show":
        part = book["parts"][args.part - 1]
        got = load_variant(args.name, args.variant)["parts"].get(str(args.part)) if args.variant else None
        french = iter(got["paragraphs"]) if got else None
        for tag, text in part["blocks"]:
            print("-----" if tag == "hr" else f"EN {plain(text)}")
            if french and tag != "hr":
                print(f"FR {plain(next(french))}")
        for issue in (got or {}).get("issues", []):
            print(f"⚠ {issue}")
        return 0
    out = (
        args.out
        or data_dir()
        / "traductions"
        / args.name
        / f"{args.name}-{args.variant}{'-bilingue' if args.bilingual else ''}.epub"
    )
    info = export(args.name, args.variant, out, args.bilingual, args.title, args.only_translated)
    print(f"{info['parts']} parties sur {info['total_parts']}, en {info['sections']} chapitres : {info['path']}")
    if info["with_issues"]:
        print(f"Dont {info['with_issues']} avec des points à vérifier (incluses telles quelles).")
    if info["unfinished_parts"]:
        print(f"Paragraphes non traduits laissés en anglais dans les parties {info['unfinished_parts']}")
    if info["untranslated_parts"]:
        print(f"Parties non traduites (laissées en anglais) : {info['untranslated_parts']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
