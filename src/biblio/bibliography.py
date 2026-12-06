"""Match an author's known bibliography (from the web) against the books we own, and lay it out for the author page.

Titles are compared folded (accents, articles, case) through several variants: with and without subtitle, series
prefix, 'tome N' suffix, original and French title. A bibliography entry that matches an owned book is absorbed into
it, so a book never shows twice (once owned, once absent).
"""

import re
from difflib import SequenceMatcher

from biblio.series import clean, fold

MATCH_THRESHOLD = 0.8
TOME_SUFFIX = re.compile(r"[\s,;:]+(?:tome|volume|vol\.?|t)\s*\d+\s*[:.\-]?.*$", re.IGNORECASE)
PARENTHESES = re.compile(r"\s*[\(\[][^)\]]*[\)\]]")


def variants(title: str, series: str | None = None) -> set[str]:
    """Folded spellings of one title: whole, parts of 'A / B', without subtitle, without '(…)', 'tome N' and series prefix."""
    out: set[str] = set()
    for part in re.split(r"\s+/\s+", title):
        part = clean(part)
        stripped = clean(PARENTHESES.sub("", TOME_SUFFIX.sub("", part)))
        forms = {part, stripped, *(clean(x) for x in re.split(r"\s*[:–—]\s*|\s+-\s+", stripped))}
        if series and fold(stripped).startswith(fold(series) + " ") and fold(series):
            forms.add(fold(stripped)[len(fold(series)) :].strip())
        out |= {f for f in (fold(x) for x in forms) if f}
    return out


def _words_inside(small: str, big: str) -> bool:
    s, b = small.split(), big.split()
    return bool(s) and any(b[i : i + len(s)] == s for i in range(len(b) - len(s) + 1))


def similarity(a: str, b: str) -> float:
    """0..1 between two folded titles: equal, whole words of one inside the other, or nearly equal."""
    if a == b:
        return 1.0
    if {w for w in a.split() if w.isdigit()} != {w for w in b.split() if w.isdigit()}:
        return 0.0  # 'Pandore 1' is not 'Pandore 2'
    small, big = sorted((a, b), key=len)
    if (len(small.split()) >= 2 or len(small) >= 8) and _words_inside(small, big):
        return 0.85
    ratio = SequenceMatcher(None, a, b).ratio()
    return round(0.9 * ratio, 3) if ratio >= 0.9 and len(small) >= 6 else 0.0


def score(owned_variants: set[str], entry_variants: set[str]) -> float:
    return max((similarity(a, b) for a in owned_variants for b in entry_variants), default=0.0)


def entry_variants(entry: dict) -> set[str]:
    return variants(entry["title"], entry.get("series")) | variants(entry.get("title_alt") or "", entry.get("series"))


def by_volume(item: dict) -> tuple:
    return (item["index"] is None, item["index"] or 0, item["year"] or 9999, item["title"].lower())


def known_differently(w: dict, entry: dict, alias: dict) -> dict | None:
    """What the web bibliography says about an owned book when the book's own record disagrees or lacks it.

    The author page lays an owned book out by the bibliography's series, but the series pages read the book's own
    record: a book recognised here yet missing from its series there is flagged, with the values to apply.
    """
    if not entry.get("series"):
        return None
    _, name = alias.get(fold(entry["series"])) or (None, entry["series"])
    wanted = entry.get("series_index")
    fields = []
    if not w.get("series_key"):
        fields.append("series")
    if wanted is not None and w.get("series_index") != wanted:
        fields.append("series_index")
    if not fields:
        return None
    return {
        "series": w["series"] if w.get("series_key") else name,
        "series_index": wanted if wanted is not None else w.get("series_index"),
        "fields": fields,
        "entry": entry["title"],
    }


def build(owned: list[dict], entries: list[dict]) -> dict:
    """Series groups and loose books of one author: owned books (full work dicts) and absent ones (bare entries).

    owned: works as series_api.books() gives them (one per book). entries: author_works rows.
    """
    evars = [entry_variants(e) for e in entries]
    matches: list[list[tuple[float, int]]] = []
    for w in owned:
        ovars = variants(w["title"], w.get("series"))
        found = [(s, j) for j, ev in enumerate(evars) if (s := score(ovars, ev)) >= MATCH_THRESHOLD]

        def preference(m: tuple[float, int], w=w) -> tuple:
            e = entries[
                m[1]
            ]  # equal scores (a subtitle shared by two volumes): the same full title, then the same volume
            same_title = fold(clean(w["title"])) == fold(clean(e["title"]))
            same_volume = w.get("series_index") is not None and w.get("series_index") == e.get("series_index")
            return (-m[0], not same_title, not same_volume, not e.get("series"), m[1])

        matches.append(sorted(found, key=preference))
    absorbed = {j for found in matches for _, j in found}

    # the series name a bibliography series stands for in the library ('La Saga du Commonwealth' -> our 'L'étoile de Pandore')
    votes: dict[str, dict[tuple[str, str], int]] = {}
    for w, found in zip(owned, matches, strict=True):
        if w.get("series_key") and found and entries[found[0][1]].get("series"):
            theirs = fold(entries[found[0][1]]["series"])
            mine = (w["series_key"], w["series"])
            votes.setdefault(theirs, {})[mine] = votes.setdefault(theirs, {}).get(mine, 0) + 1
    alias = {theirs: max(v, key=lambda m: (v[m], m[1])) for theirs, v in votes.items()}

    groups: dict[str, dict] = {}
    alone: list[dict] = []

    def put(gkey: str | None, name: str | None, link: str | None, item: dict) -> None:
        if gkey is None:
            alone.append(item)
        else:
            groups.setdefault(gkey, {"key": link, "series": name, "items": []})["items"].append(item)

    for w, found in zip(owned, matches, strict=True):
        entry = entries[found[0][1]] if found else {}
        index = w["series_index"] if w.get("series_index") is not None else entry.get("series_index")
        item = {
            "kind": "owned",
            "title": w["title"],
            "year": w.get("year") or entry.get("year"),
            "index": index,
            "work": w,
            "known": known_differently(w, entry, alias),
        }
        if w.get("series_key"):
            put(fold(w["series"]), w["series"], w["series_key"], item)
        elif entry.get("series"):
            key, name = alias.get(fold(entry["series"])) or (None, entry["series"])
            put(fold(name), name, key, item)
        else:
            put(None, None, None, item)

    for j, e in enumerate(entries):
        if j in absorbed:
            continue
        item = {
            "kind": "absent", "title": e["title"], "title_alt": e.get("title_alt"), "year": e.get("year"),
            "index": e.get("series_index"), "source": e.get("source"), "source_url": e.get("source_url"),
        }  # fmt: skip
        if e.get("series"):
            key, name = alias.get(fold(e["series"])) or (None, e["series"])
            put(fold(name), name, key, item)
        else:
            put(None, None, None, item)

    out = []
    for g in sorted(groups.values(), key=lambda g: fold(g["series"])):
        g["items"].sort(key=by_volume)
        g["owned"] = sum(i["kind"] == "owned" for i in g["items"])
        out.append(g)
    alone.sort(key=by_volume)
    everything = [i for g in out for i in g["items"]] + alone
    return {
        "series": out,
        "alone": alone,
        "owned": sum(i["kind"] == "owned" for i in everything),
        "total": len(everything),
    }
