"""Read-only mode: the library can be browsed and read, never changed (for family members sharing the Dropbox folder).

Switched on by BIBLIO_READONLY=1, or `read_only = "1"` in data/local.toml (this machine only). The server refuses every
request that changes something, except the few that only read, open a book or send it to a reader (ALLOWED). The
pages also hide the editing tools. It protects the library from mistakes, it is not a security barrier: whoever
can edit local.toml can switch it off.
"""

import os
from pathlib import Path

from biblio import libpath

# POST/PUT/PATCH/DELETE routes that stay open: they open a book, send it to a reader, or set up this machine
ALLOWED = (
    "/api/open-url",
    "/api/open/",
    "/api/reading/",  # where the reader stopped: not a change to the library
    "/api/reveal/",
    "/api/send",
    "/api/devices/",
    "/api/opds",
    "/api/settings/library",
    "/api/update/",  # installing a new version of the app does not touch the library
    "/api/settings/read-only",
    "/api/first-run",
)
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
MESSAGE = "Version en lecture seule : cette action modifierait la bibliothèque."


def enabled(data: Path | None = None) -> bool:
    if os.environ.get("BIBLIO_READONLY"):
        return os.environ["BIBLIO_READONLY"].lower() in ("1", "true", "oui", "yes")
    return str(libpath.read_local(data).get("read_only", "")).lower() in ("1", "true", "oui", "yes")


def refuses(method: str, path: str) -> bool:
    """Would read-only mode refuse this request?"""
    return method not in SAFE_METHODS and not path.startswith(ALLOWED)


def set_enabled(on: bool, data: Path | None = None) -> None:
    libpath.set_local(data, read_only="1" if on else "")
