"""Find the series and volume number of a book from its title ("Author - Series - 2 - Title" and variants).

Titles reach build_db as cleaned file names. Typical shapes seen in the collection:
  "L'étoile de Pandore - 1 - Pandore abusée"         series - number - title
  "L'Etoile de Pandore T1 - Pandore abusee"          series T<number> - title
  "[L'aube de la nuit 1] Consolidation"              [series number] title
  "Résistance - Peter F. Hamilton - L'aube de la nuit - 5"   title - author - series - number
"""

import math
import re
import unicodedata
from dataclasses import dataclass

NUMBER = re.compile(r"^(?:T(?:ome)?\s*)?(\d{1,3}(?:[.,]\d)?)$", re.IGNORECASE)
SPECIAL = re.compile(r"^(?:HS|hors[- ]s[ée]rie)\s*\d*$", re.IGNORECASE)
TRAILING_TOME = re.compile(r"^(?P<series>.*\S)\s+T(?:ome)?\s*(?P<n>\d{1,3}(?:[.,]\d)?)$", re.IGNORECASE)
BRACKET = re.compile(r"^\[(?P<series>.+?)[\s,]+(?P<n>\d{1,3}(?:[.,]\d)?)\]\s*(?P<title>.+)$")
TRAILING_NUMBER = re.compile(r"^(?P<base>.*\S)\s+(?P<n>\d{1,2})$")
SERIES_CATEGORIES = ("Romans", "BD")
GENERIC = {
    "nouvelles",
    "collection",
    "recueil",
    "recueils",
    "divers",
    "hors serie",
    "tome",
    "volume",
    "livre",
    "oeuvres",
}
TOME_WORD = re.compile(r"[\s,;:]+(?:tomes?|volumes?|vol\.?|livres?|t)$", re.IGNORECASE)


def number(text: str | float | None) -> float | None:
    """A volume number: 3 stays 3, "2,5" and 2.5 give 2.5 (an intermediate volume), anything else None."""
    try:
        value = float(str(text).strip().replace(",", "."))
    except ValueError:
        return None
    if not (math.isfinite(value) and 0 <= value < 100000):
        return None
    return int(value) if value == int(value) else round(value, 2)


def volume_prefix(index: float) -> str:
    """The volume number as written in a file name: 02, 10, 02.5 (sorts in reading order)."""
    whole, _, fraction = f"{index:.2f}".rstrip("0").rstrip(".").partition(".")
    return whole.zfill(2) + (f".{fraction}" if fraction else "")


@dataclass(frozen=True)
class SeriesInfo:
    series: str | None
    index: float | None
    title: str
    reliable: bool = True  # the volume number of "[Series 1] Title" is often wrong in the wild


def fold(text: str) -> str:
    """Accent-free lowercase words, articles dropped: 'L'Étoile de Pandore' and 'etoile de pandore' agree."""
    text = unicodedata.normalize("NFKD", text.replace("’", "'"))
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    words = re.sub(r"[^a-z0-9]+", " ", text).split()
    while words and words[0] in {"l", "le", "la", "les", "un", "une", "the"}:
        words.pop(0)
    return " ".join(words)


def same_person(part: str, author: str | None) -> bool:
    """True when `part` is the author's name written either way round ('Hamilton, Peter F.' / 'Peter F. Hamilton')."""
    if not author:
        return False
    a, b = (sorted(w for w in fold(x).split() if len(w) > 1) for x in (part, author))  # initials do not count
    return bool(a) and bool(b) and (set(a) <= set(b) or set(b) <= set(a))  # a bare surname is enough


def clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip(" -–—_.")


def tidy(name: str) -> str | None:
    """A series name without a trailing 'Tome'/'Volume'; None for generic words such as 'Nouvelles'."""
    name = clean(TOME_WORD.sub("", clean(name)))
    return None if not name or fold(name) in GENERIC else name


def parse(title: str, author: str | None = None) -> SeriesInfo:
    """Series, volume and clean title of a work title; series is None when nothing looks like one."""
    info = parse_raw(title, author)
    if info.series is None:
        return info
    name = tidy(info.series)
    return SeriesInfo(name, info.index if name else None, info.title if name else clean(title), info.reliable)


def parse_raw(title: str, author: str | None = None) -> SeriesInfo:
    title = clean(title)
    m = BRACKET.match(title)
    if m:
        return SeriesInfo(clean(m["series"]), number(m["n"]), clean(m["title"]), reliable=False)

    parts = [clean(p) for p in re.split(r"\s+[-–—]\s+", title) if clean(p)]
    parts = [p for p in parts if not same_person(p, author)]  # "Title - Author - Series - N"
    if len(parts) < 2:
        return SeriesInfo(None, None, title)

    # "Series T3 - Title": the volume is glued to the series name
    m = TRAILING_TOME.match(parts[0])
    if m and len(parts) >= 2:
        return SeriesInfo(clean(m["series"]), number(m["n"]), clean(" - ".join(parts[1:])))

    for i, part in enumerate(parts):
        num = NUMBER.match(part)
        if num and i >= 1:
            before, after = parts[:i], parts[i + 1 :]
            if after:  # "Series - 2 - Title"
                return SeriesInfo(clean(" - ".join(before)), number(num[1]), clean(" - ".join(after)))
            if len(before) >= 2:  # "Title - Series - 2": the series name is the part just before the number
                return SeriesInfo(before[-1], number(num[1]), clean(" - ".join(before[:-1])))
            return SeriesInfo(None, None, title)
        if SPECIAL.match(part) and i >= 1 and parts[i + 1 :]:
            return SeriesInfo(clean(" - ".join(parts[:i])), None, clean(" - ".join(parts[i + 1 :])))
    return SeriesInfo(None, None, title)


def find_numbered_series(titles: list[str]) -> dict[str, tuple[str, int]]:
    """'La grande route du Nord 1', '... 2': titles ending in a number whose base is shared by 2+ books.

    Returns {title: (series, number)}; a lone 'Windows 10' is not a series.
    """
    bases: dict[str, list[tuple[str, int, str]]] = {}
    for t in titles:
        m = TRAILING_NUMBER.match(t)
        if m:
            bases.setdefault(fold(m["base"]), []).append((t, number(m["n"]), m["base"]))
    found = {}
    for entries in bases.values():
        if len({n for _, n, _ in entries}) >= 2:
            for t, n, base in entries:
                found[t] = (clean(base), n)
    return found


def contains(small: str, big: str) -> bool:
    """Is the folded title `small` made of whole words of the folded series title `big` ('emergence' in 'rupture dans le reel emergence')?"""
    s, b = fold(small).split(), fold(big).split()
    if not s or len(" ".join(s)) < 5:
        return False
    return any(b[i : i + len(s)] == s for i in range(len(b) - len(s) + 1))


def resolve(books: list[tuple[str, str | None, str, str, str | None]]) -> list[SeriesInfo]:
    """Series, volume and canonical title for every book, in the same order.

    books: (author_key, author, title, category, file name title). The title often comes from the EPUB metadata,
    which does not carry the series; the file name then does. Works of one author that spell the same series differently, or
    that carry no series in their file name ('Emergence' next to 'Series - 1 - Rupture dans le réel - Emergence'),
    end up with the same series and the same title so that build_db merges them into one work.
    """
    infos: list[SeriesInfo] = []
    for akey, author, title, category, name_title in books:
        if not (akey and category.split("/")[0] in SERIES_CATEGORIES):
            infos.append(SeriesInfo(None, None, clean(title)))
            continue
        info = parse(title, author)
        if info.series is None and name_title and name_title != title:
            alt = parse(name_title, author)
            if alt.series:
                info = SeriesInfo(alt.series, alt.index, clean(title), alt.reliable)
        infos.append(info)

    # "La grande route du Nord 1" / "... 2": numbered titles of one author
    by_author: dict[str, list[int]] = {}
    for i, (akey, _, _, category, _) in enumerate(books):
        if akey and infos[i].series is None and category.split("/")[0] in SERIES_CATEGORIES:
            by_author.setdefault(akey, []).append(i)
    for indexes in by_author.values():
        found = find_numbered_series([infos[i].title for i in indexes])
        for i in indexes:
            if infos[i].title in found:
                name, n = found[infos[i].title]
                infos[i] = SeriesInfo(name, n, infos[i].title)

    # one spelling per series and author: the most frequent one
    spellings: dict[tuple[str, str], dict[str, int]] = {}
    for (akey, *_), info in zip(books, infos, strict=True):
        if info.series:
            counts = spellings.setdefault((akey, fold(info.series)), {})
            counts[info.series] = counts.get(info.series, 0) + 1
    canonical = {key: max(counts, key=lambda s: (counts[s], s)) for key, counts in spellings.items()}
    infos = [
        SeriesInfo(canonical[(akey, fold(i.series))], i.index, i.title, i.reliable) if i.series else i
        for (akey, *_), i in zip(books, infos, strict=True)
    ]

    # books without a series, or with an unreliable one, join the series work they are a variant of
    for n, (akey, *_) in enumerate(books):
        mine = infos[n]
        if not akey or (mine.series and mine.reliable):
            continue
        candidates = {
            (i.series, i.index, i.title)
            for (bk, *_), i in zip(books, infos, strict=True)
            if bk == akey
            and i.series
            and i.reliable
            and (not mine.series or fold(i.series) == fold(mine.series))
            and (fold(i.title) == fold(mine.title) or contains(mine.title, i.title))
        }
        if len(candidates) == 1:
            name, index, full = next(iter(candidates))
            infos[n] = SeriesInfo(name, index, full)

    # two different titles claiming the same volume: the unreliable claim loses its number
    claims: dict[tuple[str, str, int], set[str]] = {}
    for (akey, *_), i in zip(books, infos, strict=True):
        if i.series and i.index is not None:
            claims.setdefault((akey, fold(i.series), i.index), set()).add(fold(i.title))
    return [
        SeriesInfo(i.series, None, i.title, i.reliable)
        if i.series and i.index is not None and not i.reliable and len(claims[(akey, fold(i.series), i.index)]) > 1
        else i
        for (akey, *_), i in zip(books, infos, strict=True)
    ]


def unify_series_keys(db) -> None:
    """A series set by hand (key `~|name`) joins the series of the same name found automatically (key `author|name`).

    Without it, a book added by hand to « Artemis Fowl » forms a second « Artemis Fowl » next to the detected one.
    Only done when exactly one automatic series bears that name, so two authors' same-named series stay apart.
    """
    rows = db.execute("SELECT series_key FROM works WHERE series_key IS NOT NULL GROUP BY series_key").fetchall()
    keys = [r[0] for r in rows]
    automatic: dict[str, list[str]] = {}
    for key in keys:
        if not key.startswith("~|"):
            automatic.setdefault(key.split("|", 1)[1], []).append(key)
    for key in keys:
        if key.startswith("~|") and len(found := automatic.get(key[2:], [])) == 1:
            db.execute("UPDATE works SET series_key = ? WHERE series_key = ?", (found[0], key))
