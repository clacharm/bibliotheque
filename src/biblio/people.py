"""Authors as people: 'K.H. Scheer et C. Darlton' is two people, 'Scheer, K.-H.' and 'Karl-Herbert Scheer' are one.

A person key is the folded surname plus the first initial of the given name, so that every way of writing a name
lands on the same key. Co-authors are split on 'et', '&', 'and', ';' and '/'.
"""

import re
import unicodedata

SEPARATORS = re.compile(r"\s+(?:et|and|und|&)\s+|\s*[;/&]\s*", re.IGNORECASE)
INITIALS = re.compile(r"^(?:[a-z]\.-?)+$|^[a-z]$")
PARTICLES = {"de", "du", "des", "la", "le", "van", "von", "der", "den", "di", "da", "dos", "mac", "mc", "st", "saint"}


def fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", re.sub(r"[\(\[].*?[\)\]]", " ", text))
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9.,\- ]+", " ", text)


def split_people(author: str | None) -> list[str]:
    """The persons named in an author string, as written ('Scheer K.-H., Darlton Clark' gives two)."""
    if ";" in (author or ""):  # the explicit separator: each piece is one person, commas stay inside a name
        return [p.strip() for p in author.split(";") if p.strip()]
    parts = [p.strip() for p in SEPARATORS.split(author or "") if p.strip()]
    out: list[str] = []
    for part in parts:
        pieces = [x.strip() for x in part.split(",") if x.strip()]
        # "Hamilton, Peter F." and "Le Guin, Ursula K." are one person; "Scheer K.-H., Darlton Clark" two (the left side ends with initials)
        left = pieces[0].lower().split() if pieces else []
        if len(pieces) == 2 and len(left) >= 2 and INITIALS.match(left[-1]) and len(pieces[1].split()) >= 2:
            out += pieces
        else:
            out.append(part)
    return out


def surname_and_given(person: str) -> tuple[str, list[str]]:
    """('scheer', ['k.-h.']) for 'Scheer, K.-H.', 'K.H. Scheer' and 'Scheer K.-H.'."""
    text = fold(person).strip()
    if "," in text:
        surname, _, given = text.partition(",")
        return surname.strip(" .-").replace(" ", ""), given.split()
    text = re.sub(r"\.-?(?=[a-z]{2,})|\.(?=[a-z])", ". ", text)  # "K.H.Scheer", "K.H.-Scheer", "C.Darlton"
    words = [w for w in text.split() if w.strip(".-")]
    if not words:
        return "", []
    if len(words) > 1 and INITIALS.match(words[-1]) and not INITIALS.match(words[0]):
        return words[0].strip(" .-"), words[1:]  # "Scheer K.-H."
    take = 1
    while take < len(words) - 1 and words[-take - 1] in PARTICLES:
        take += 1
    return "".join(words[-take:]).strip(" .-"), words[:-take]


def person_key(person: str) -> str:
    surname, given = surname_and_given(person)
    first = re.sub(r"[^a-z]", "", given[0])[:1] if given else ""
    return f"{surname} {first}".strip()


def unify(keys: set[str]) -> dict[str, str]:
    """A bare surname joins the one 'surname X' key it can only be ('scheer' with 'scheer k')."""
    by_surname: dict[str, list[str]] = {}
    for k in keys:
        if " " in k:
            by_surname.setdefault(k.split()[0], []).append(k)
    return {k: by_surname[k][0] for k in keys if " " not in k and len(by_surname.get(k, [])) == 1}


def canonicalize(authors) -> dict[str, str]:
    """Person key of every person chunk seen in `authors` (strings as written).

    'Darlton Clark' (surname first, no comma) reads either way; the reading that other spellings agree with wins.
    A bare surname joins the single full key it can only be.
    """
    chunks = {p for a in authors for p in split_people(a)}
    counts: dict[str, int] = {}
    for p in chunks:
        counts[person_key(p)] = counts.get(person_key(p), 0) + 1
    keys: dict[str, str] = {}
    for p in chunks:
        k = person_key(p)
        words = fold(p).replace(".", " ").split()
        if len(words) == 2 and "," not in p and not any(INITIALS.match(w) for w in words):
            flipped = f"{words[0]} {words[1][0]}"
            if counts.get(flipped, 0) > counts.get(k, 0):
                k = flipped
        keys[p] = k
    merge = unify(set(keys.values()))
    return {p: merge.get(k, k) for p, k in keys.items()}


def sort_name(name: str) -> str:
    """'Dick,Philip K', 'Philip K. Dick' and 'Dick Philip K.' all read 'Dick, Philip K' (surname first, for folders)."""
    text = re.sub(r"\s+", " ", re.sub(r"[_]+", " ", name)).strip(" ,-")
    if "," in text:
        surname, _, given = text.partition(",")
        return f"{surname.strip(' .')}, {given.strip(' .')}".strip(" ,") if given.strip(" .") else surname.strip()
    words = text.split()
    if len(words) < 2:
        return text.strip(" .")
    if len(words) > 1 and INITIALS.match(words[-1].lower()) and not INITIALS.match(words[0].lower()):
        return f"{words[0].strip(' .')}, {' '.join(words[1:]).strip(' .')}"  # "Scheer K.-H."
    take = 1
    while take < len(words) - 1 and words[-take - 1].lower() in PARTICLES:
        take += 1
    return f"{' '.join(words[-take:]).strip(' .')}, {' '.join(words[:-take]).strip(' .')}"


def folder_names(rows) -> dict[str, str]:
    """One folder name per person key from (key, name as written) pairs: the commonest spelling, surname first."""
    groups: dict[str, dict[str, dict[str, int]]] = {}
    for key, name in rows:
        shown = sort_name(name)
        letters = re.sub(r"[^a-z]", "", fold(shown))
        if not letters:
            continue
        spellings = groups.setdefault(key, {}).setdefault(letters, {})
        spellings[shown] = spellings.get(shown, 0) + 1
    out = {}
    for key, variants in groups.items():
        best = max(variants.values(), key=lambda sp: (sum(sp.values()), max(len(x) for x in sp)))
        out[key] = max(best, key=lambda x: (best[x], len(x)))
    return out
