"""Detect manuals that were scanned chapter by chapter (00a.pdf, 01.pdf, 03b.pdf, sommaire.pdf...).

A directory under one of the configured roots whose files are mostly numbered chapters is a single
manual: its title is the directory path below the root joined with "-" ("Alfa Romeo-159 (05-)").
"""

import logging
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from pypdf import PdfReader

from biblio import libpath

logging.getLogger("pypdf").setLevel(logging.CRITICAL)  # damaged scans are expected and handled

DEFAULT_ROOTS = ("/revues techniques/",)
CHAPTER = re.compile(
    r"^(?:(?P<toc>sommaire)|(?P<num>\d{1,3})(?P<letter>[a-z]?)(?:_\d?)?)\.pdf$", re.I
)  # also "02_", "11_1"
EXTRAS = re.compile(
    r"^(aide|carnet|principaux raccourcis)\.pdf$", re.I
)  # help and maintenance booklet of the same CD-ROM
MANUAL_NUMBER = re.compile(r"^([A-Za-z]{1,3}\d{3,4})(?=[A-Za-z])")  # Renault "MR364MEGANE1": one number per manual

MIN_CHAPTERS = 3
MIN_SHARE = 0.6  # share of the directory's files that must be chapters

# Manuals split under other naming schemes (page ranges, numbered headings, section codes, a shared prefix).
LOOSE_MIN_FILES = 3
LOOSE_MIN_CODES = 8  # section codes alone (BVAUTO, CARNET...) need a bigger folder to be convincing
LOOSE_SHARE = 0.8
RANGE_NAME = re.compile(r"^\d{1,3}\s*[-_]\s*\d{1,3}$")
HEADING_NAME = re.compile(r"^\d{1,3}[A-Za-z]?[ _.-]+\S")
CODE_NAME = re.compile(r"^[A-Z][A-Z0-9]{1,9}$")
SEPARATE_DOCS = re.compile(r"\b(rta|guide|notice|catalogue)\b", re.I)  # distinct documents, not parts of one
MIN_PREFIX = 4
SECTION_BRANDS = ("Nissan manuels constructeur",)  # section-coded: ordered by their table of contents instead


@dataclass
class Part:
    path: str  # original path
    name: str
    sha1: str
    dest: str | None  # None while the chapter is not copied yet
    size: int
    heading: str | None = None  # bookmark label when the file name alone is not enough
    pos: int | None = None  # place in the manual when its order is recorded (table section_orders)

    @property
    def label(self) -> str:
        if self.heading:
            return self.heading
        stem = self.name.rsplit(".", 1)[0]
        return "Sommaire" if stem.lower() == "sommaire" else stem.lower()


def is_chapter(name: str) -> bool:
    return CHAPTER.match(name) is not None


def part_order(name: str) -> tuple[int, int, str]:
    """Table of contents first, then 00, 00a, 00b, 01a, 01b, 02... (010 is chapter 10)."""
    m = CHAPTER.match(name)
    if not m or m.group("toc"):
        return (-1, 0, "")
    return (0, int(m.group("num")), (m.group("letter") or "").lower())


def split_dir(path: str, roots: tuple[str, ...]) -> tuple[str, str] | None:
    """('Alfa Romeo/159 (05-)', '00a.pdf') for a file under a root, else None."""
    for root in roots:
        if root in path:
            rel = path.split(root, 1)[1]
            folder, _, name = rel.rpartition("/")
            if folder:
                return folder, name
    return None


def title_of(rel_dir: str) -> str:
    """'Nissan manuels constructeur/J10/data/07j10f' -> 'Nissan-J10-07j10f'."""
    return "-".join(title_pieces(rel_dir))


def title_pieces(rel_dir: str) -> list[str]:
    """The meaningful folder names of a manual, make first: ['Nissan', 'J10', '07j10f']."""
    rel_dir = unicodedata.normalize("NFC", rel_dir)  # macOS stores accents decomposed
    pieces = [re.sub(r"\s*manuels? constructeurs?", "", p, flags=re.I).strip() for p in rel_dir.split("/")]
    kept: list[str] = []
    for p in pieces:
        if not p or p.lower() == "data" or re.fullmatch(r"\d+\s*-\s*manuels? de r[ée]paration", p, re.I):
            continue
        if not kept or kept[-1].lower() != p.lower():  # "807 (02-)/807 (02-)" is one level
            kept.append(p)
    return kept


def stem_of(name: str) -> str:
    return name.rsplit(".", 1)[0].strip()


def common_prefix(stems: list[str]) -> str:
    low = [s.lower() for s in stems]
    first, last = min(low), max(low)
    n = 0
    while n < len(first) and n < len(last) and first[n] == last[n]:
        n += 1
    return first[:n].rstrip(" _-.0123456789")


def looks_split(files: list["Part"]) -> bool:
    """True when most files of a folder read as the pieces of one manual rather than separate books."""
    stems = [stem_of(p.name) for p in files]
    if len(files) < LOOSE_MIN_FILES or any(SEPARATE_DOCS.search(s) for s in stems):
        return False

    def share(pattern: re.Pattern) -> bool:
        return sum(bool(pattern.match(s)) for s in stems) >= LOOSE_SHARE * len(stems)

    if share(RANGE_NAME) or share(HEADING_NAME):
        return True
    if len(files) >= LOOSE_MIN_CODES and share(CODE_NAME):
        return True
    prefix = common_prefix(stems)
    return len(prefix) >= MIN_PREFIX and sum(s.lower().startswith(prefix) for s in stems) >= LOOSE_SHARE * len(stems)


def natural_name(name: str) -> list:
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def group_parts(
    parts: list[Part], roots: tuple[str, ...] = DEFAULT_ROOTS, orders: dict[str, dict[str, int]] | None = None
) -> dict[str, list[Part]]:
    """Group chapter files by directory; returns {rel_dir: parts in reading order}.

    A folder whose order is recorded (section_orders) is one manual in that order, whatever its file names. A recorded
    key that is not a folder but lies inside one ("Peugeot/807 (02-)/807 (02-)/Equipement electrique") is a book
    carved out of that folder: the files it lists leave the folder, whose other files are grouped as usual."""
    by_dir: dict[str, list[Part]] = {}
    for p in parts:
        located = split_dir(p.path, roots)
        if located:
            by_dir.setdefault(located[0], []).append(p)
    groups = {}
    for key, positions in (orders or {}).items():
        parent = key.rpartition("/")[0]
        if key in by_dir or parent not in by_dir or key.startswith(SECTION_BRANDS):
            continue
        carved = [p for p in by_dir[parent] if section_code(p.name) in positions]
        if carved:
            groups[key] = recorded_order(carved, positions)
            by_dir[parent] = [p for p in by_dir[parent] if p not in carved]
    for rel_dir, files in by_dir.items():
        if orders and rel_dir in orders and not rel_dir.startswith(SECTION_BRANDS):  # Nissan: section_groups
            groups[rel_dir] = recorded_order(files, orders[rel_dir])
            continue
        chapters = [p for p in files if is_chapter(p.name)]
        if len(chapters) >= MIN_CHAPTERS and len(chapters) >= MIN_SHARE * len(files):
            extras = [p for p in files if EXTRAS.match(p.name)]
            groups[rel_dir] = sorted(chapters, key=lambda p: (part_order(p.name), p.name)) + extras
            continue
        pdfs = [p for p in files if p.name.lower().endswith(".pdf")]
        if rel_dir.startswith(SECTION_BRANDS):
            continue
        if looks_split(pdfs):
            groups[rel_dir] = sorted(pdfs, key=lambda p: natural_name(p.name))
            continue
        by_number: dict[str, list[Part]] = {}
        for p in pdfs:
            m = MANUAL_NUMBER.match(stem_of(p.name))
            if m:
                by_number.setdefault(m.group(1).upper(), []).append(p)
        for number, same in by_number.items():
            if len(same) >= LOOSE_MIN_FILES:
                groups[f"{rel_dir}/{number}"] = sorted(same, key=lambda p: natural_name(p.name))
    return groups


def duplicate_groups(groups: dict[str, list[Part]]) -> set[str]:
    """Groups whose files are exactly those of an earlier group (the same manual stored in two folders)."""
    seen: dict[frozenset, str] = {}
    duplicates = set()
    for rel_dir in sorted(groups):
        shas = frozenset(p.sha1 for p in groups[rel_dir])
        if not shas or "" in shas:  # a chapter not copied yet: its content is unknown
            continue
        if shas in seen:
            duplicates.add(rel_dir)
        else:
            seen[shas] = rel_dir
    return duplicates


def load_parts(man: sqlite3.Connection, roots: tuple[str, ...] = DEFAULT_ROOTS, res=None) -> list[Part]:
    """Every inventoried file under a root, copied or not (a duplicate resolves to its twin's copy)."""
    where = " OR ".join("f.path LIKE ?" for _ in roots)
    rows = man.execute(
        f"""SELECT f.path, f.name, COALESCE(f.sha1, ''), COALESCE(f.dest, o.dest), f.size
            FROM files f LEFT JOIN files o ON o.path = f.dup_of
            WHERE f.status != 'error' AND ({where})""",
        [f"%{r}%" for r in roots],
    )
    res = res or libpath.resolver()
    return [Part(p, n, s, res(d), z) for p, n, s, d, z in rows]


def group_category(man: sqlite3.Connection, parts: list[Part]) -> str:
    """The shelf of a manual: that of its first classified chapter."""
    for p in parts:
        row = man.execute("SELECT category FROM classification WHERE path = ?", (p.path,)).fetchone()
        if row and row[0]:
            return row[0]
    return "_A-classer"


# ---------------------------------------------------------------- manuals split by section code (Nissan)
SECTION_ROOTS = ("/Nissan manuels constructeur/",)
MIN_SECTIONS = 10
TOC_MAX_PAGES = 3
TOC_MIN_COVERAGE = 0.5


def toc_order(dest: str, codes: list[str]) -> list[str]:
    """Section codes in the order a table-of-contents PDF lists them ("GI Généralités", "EM Eléments du Moteur"...).

    Only mixed-case lines count: "SERIE DES MODELES" is a heading, "GI Ge´ne´ralites" is an entry.
    """
    try:
        text = PdfReader(dest).pages[0].extract_text() or ""
    except Exception:  # noqa: BLE001 - a damaged file just is not a table of contents
        return []
    by_length = sorted(codes, key=len, reverse=True)  # EXT must win over EX
    order: list[str] = []
    for line in (ln.strip() for ln in text.splitlines()):
        if not any(c.islower() for c in line):
            continue
        for code in by_length:
            if line.startswith(code) and len(line) >= len(code) + 3:
                if code not in order:
                    order.append(code)
                break
    return order


def find_toc(files: list[Part]) -> tuple[Part, list[str]] | None:
    """The short PDF of a section-coded manual that lists the other sections, with the order it gives."""
    codes = [p.name.rsplit(".", 1)[0].upper() for p in files]
    # The contents also list sections that have no file of their own (EC, whose parts are ECH, ECK, ECM...).
    listed = codes + sorted({c[:n] for c in codes for n in (2, 3) if n < len(c)} - set(codes))
    best: tuple[Part, list[str]] | None = None
    for p in files:
        if not (p.dest and p.name.lower().endswith(".pdf") and Path(p.dest).is_file()):
            continue
        try:
            if len(PdfReader(p.dest).pages) > TOC_MAX_PAGES:
                continue
        except Exception:  # noqa: BLE001
            continue
        own = p.name.rsplit(".", 1)[0].upper()
        order = toc_order(p.dest, [c for c in listed if c != own])
        if len(order) >= TOC_MIN_COVERAGE * (len(codes) - 1) and (best is None or len(order) > len(best[1])):
            best = (p, order)
    return best


def section_sort_key(code: str, order: list[str]) -> tuple[int, str]:
    """Position in the table of contents; a variant (ECH, ECK...) sits right after its base section (EC)."""
    if code in order:
        return (order.index(code) * 2, code)
    bases = [c for c in order if code.startswith(c)]
    if bases:
        base = max(bases, key=len)
        return (order.index(base) * 2 + 1, code)
    return (len(order) * 2 + 1, code)


ORDERS_SCHEMA = """
CREATE TABLE IF NOT EXISTS section_orders (  -- reading order of a section-coded manual: given by hand, or read back
    rel_dir TEXT NOT NULL,                   -- from the numbers the organiser wrote (01-GI.pdf), so that no PDF has to
    code TEXT NOT NULL,                      -- be opened to find it; code = original file name without extension,
    pos INTEGER NOT NULL,                    -- upper case (FWD = the table of contents); pos = place in the manual
    PRIMARY KEY (rel_dir, code)
);
"""
TOC_CODE = "FWD"  # fwd.pdf: the foreword that lists the sections, shown as "Sommaire"
TOC_CODES = (TOC_CODE, "SOMMAIRE")
NUMBERED = re.compile(r"^(?P<n>\d{2,})-(?P<label>.+)\.pdf$", re.IGNORECASE)  # "07-BR.pdf", given by the organiser


def section_code(name: str) -> str:
    return stem_of(name).upper()


def load_orders(man: sqlite3.Connection) -> dict[str, dict[str, int]]:
    """{rel_dir: {code: pos}} of the manuals whose order is recorded."""
    if not man.execute("SELECT 1 FROM sqlite_master WHERE name = 'section_orders'").fetchone():
        return {}
    orders: dict[str, dict[str, int]] = {}
    for rel_dir, code, pos in man.execute("SELECT rel_dir, code, pos FROM section_orders"):
        orders.setdefault(rel_dir, {})[code] = pos
    return orders


def save_order(man: sqlite3.Connection, rel_dir: str, positions: dict[str, int]) -> None:
    """Record (or replace) the order of one manual."""
    man.executescript(ORDERS_SCHEMA)
    man.execute("DELETE FROM section_orders WHERE rel_dir = ?", (rel_dir,))
    man.executemany(
        "INSERT INTO section_orders(rel_dir, code, pos) VALUES (?, ?, ?)",
        [(rel_dir, code.upper(), pos) for code, pos in positions.items()],
    )
    man.commit()


def section_dirs(parts: list[Part], roots: tuple[str, ...] = SECTION_ROOTS) -> dict[str, list[Part]]:
    """The PDF files under a section root, by folder: {"Nissan manuels constructeur/J10/data/07j10f": [...]}."""
    by_dir: dict[str, list[Part]] = {}
    for p in parts:
        for root in roots:
            located = split_dir(p.path, (root,))
            if located and p.name.lower().endswith(".pdf"):
                brand = root.strip("/")  # "Nissan manuels constructeur"
                by_dir.setdefault(f"{brand}/{located[0]}", []).append(p)
                break
    return by_dir


def orders_from_names(parts: list[Part], roots: tuple[str, ...] = SECTION_ROOTS) -> dict[str, dict[str, int]]:
    """The order of the folders already organised: every copy is named "NN-LABEL.pdf"."""
    orders = {}
    for rel_dir, files in section_dirs(parts, roots).items():
        numbered = [(NUMBERED.match(Path(p.dest).name) if p.dest else None, p) for p in files]
        if all(m for m, _ in numbered):
            orders[rel_dir] = {section_code(p.name): int(m["n"]) for m, p in numbered}  # type: ignore[index]
    return orders


def recorded_order(files: list[Part], positions: dict[str, int]) -> list[Part]:
    """The files in their recorded order; a code not recorded (a file added since) comes after, by name."""
    known = sorted(
        (p for p in files if section_code(p.name) in positions), key=lambda p: positions[section_code(p.name)]
    )
    extra = sorted((p for p in files if section_code(p.name) not in positions), key=lambda p: section_code(p.name))
    last = max(positions.values(), default=0)
    for p in known:
        p.pos = positions[section_code(p.name)]
    for i, p in enumerate(extra, 1):
        p.pos = last + i
    for p in (*known, *extra):
        p.heading = "Sommaire" if section_code(p.name) in TOC_CODES else section_code(p.name)
    return [*known, *extra]


def section_groups(
    parts: list[Part], roots: tuple[str, ...] = SECTION_ROOTS, orders: dict[str, dict[str, int]] | None = None
) -> dict[str, list[Part]]:
    """Manuals made of one PDF per section code: in their recorded order (section_orders, whatever their size),
    else ordered by their own table of contents."""
    groups = {}
    for rel_dir, files in section_dirs(parts, roots).items():
        if orders and rel_dir in orders:
            groups[rel_dir] = recorded_order(files, orders[rel_dir])
            continue
        if len(files) < MIN_SECTIONS or sum(is_chapter(p.name) for p in files) >= MIN_CHAPTERS:
            continue
        found = find_toc(files)
        if found is None:
            continue  # no readable table of contents: leave the files alone rather than guess the order
        toc, order = found
        toc.heading = "Sommaire"
        rest = [p for p in files if p is not toc]
        rest.sort(key=lambda p: section_sort_key(p.name.rsplit(".", 1)[0].upper(), order))
        for p in rest:
            p.heading = p.name.rsplit(".", 1)[0].upper()
        groups[rel_dir] = [toc, *rest]
    return groups
