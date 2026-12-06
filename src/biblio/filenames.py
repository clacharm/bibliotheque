"""Names of book files built from their metadata: `Author_Title_Series_NN.ext`, or `Author_Title.ext` outside a series.

Plain ASCII only (accents dropped, every other character gone), words joined by '-', fields by '_', so that the names
survive any cloud drive, reader or old tool and sort by author.
"""

from biblio import people
from biblio.build_db import is_unknown
from biblio.manual_zip import ext_of
from biblio.organize import ascii_name
from biblio.series import volume_prefix

UNKNOWN = "Auteur-inconnu"
AUTHOR_MAX, TITLE_MAX, SERIES_MAX = 30, 60, 30


def field(text: str, limit: int) -> str:
    """One field of the name: words joined by '-' (the '_' is kept to separate the fields)."""
    name = ascii_name(text, limit).replace("_", "-")
    return "" if name == "-" else name


def target_name(author: str | None, title: str, series: str | None, index: float | None, ext: str) -> str:
    first = people.split_people(author)[0] if author and not is_unknown(author) and people.split_people(author) else ""
    parts = [field(first, AUTHOR_MAX) or UNKNOWN, field(title, TITLE_MAX) or "Sans-titre"]
    if series and (name := field(series, SERIES_MAX)):
        parts.append(name)
        if index is not None:
            parts.append(volume_prefix(index))
    return "_".join(parts) + ext_of(f"x{ext}")
