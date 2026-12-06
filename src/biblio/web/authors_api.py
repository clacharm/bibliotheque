"""Author pages: biography, portrait and complete bibliography (owned books and absent ones).

Profiles and bibliographies live in manifest.db (see biblio.authors); only 'refresh' reaches the web.
"""

import sqlite3
from urllib.parse import quote

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from biblio import authors, bibliography
from biblio.sources import SourceError
from biblio.web.classify_api import library_rw, paths
from biblio.web.series_api import books, display_name, one_per_book

router = APIRouter(prefix="/api/authors")


def manifest() -> sqlite3.Connection:
    _, man, _ = paths()
    db = sqlite3.connect(man, timeout=60)
    db.row_factory = sqlite3.Row
    db.executescript(authors.SCHEMA)
    return db


def make_http():  # overridden in tests
    from biblio.sources import Http

    return Http()


class KeyBody(BaseModel):
    key: str = Field(min_length=1)


class RefreshBody(KeyBody):
    title: str | None = None  # a Wikipedia page chosen by hand (its address, or its French title) when the automatic pick is wrong


class BioBody(KeyBody):
    bio: str = Field(max_length=20000)


class NoBioBody(KeyBody):
    value: bool


def owned_works(key: str) -> tuple[list[dict], str]:
    lib = library_rw()
    works = one_per_book(books(lib, "w.id IN (SELECT work_id FROM work_authors WHERE author_key = ?)", [key]))
    if not works:
        raise HTTPException(404, "Auteur introuvable")
    return works, display_name(lib, key)


def profile_json(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    p = dict(row)
    p["edited"], p["no_bio"] = bool(p["edited"]), bool(p["no_bio"])
    p["image"] = f"/api/authors/portrait?key={quote(row['author_key'])}" if p.pop("image_file") else None
    return p


def persons_of(lib: sqlite3.Connection, ids: list[int]) -> dict[int, list[tuple[str, str]]]:
    """(person key, name as written) of every person of each work, in author-string order."""
    out: dict[int, list[tuple[str, str]]] = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        for wid, k, name in lib.execute(
            f"SELECT work_id, author_key, name FROM work_authors WHERE work_id IN ({','.join('?' * len(chunk))}) ORDER BY pos",
            chunk,
        ):
            out.setdefault(wid, []).append((k, name))
    return out


def only(result: dict, keep) -> dict:
    """The bibliography restricted to the owned books `keep(work)` accepts (absent books stay)."""
    ok = lambda i: i["kind"] != "owned" or keep(i["work"])
    series = []
    for g in result["series"]:
        items = [i for i in g["items"] if ok(i)]
        if items:
            series.append({**g, "items": items, "owned": sum(i["kind"] == "owned" for i in items)})
    alone = [i for i in result["alone"] if ok(i)]
    everything = [i for g in series for i in g["items"]] + alone
    return {
        "series": series,
        "alone": alone,
        "owned": sum(i["kind"] == "owned" for i in everything),
        "total": len(everything),
    }


def page(key: str) -> dict:
    owned, name = owned_works(key)
    lib = library_rw()
    people = persons_of(lib, [w["id"] for w in owned])
    man = manifest()
    try:
        row = man.execute("SELECT * FROM author_profiles WHERE author_key = ?", (key,)).fetchone()
        entries = [dict(r) for r in man.execute("SELECT * FROM author_works WHERE author_key = ?", (key,))]
    finally:
        man.close()
    # books signed with others have their own page (the pair); this one lists what the person wrote alone
    together: dict[str, dict] = {}
    for w in owned:
        for k, n in people.get(w["id"], []):
            if k != key and len(people[w["id"]]) > 1:
                together.setdefault(k, {"key": k, "name": n, "n": 0})["n"] += 1
    bib = bibliography.build(owned, entries)
    bib = only(bib, lambda w: len(people.get(w["id"], [])) <= 1)
    return {"key": key, "author": name, "profile": profile_json(row), "bibliography": bib,
            "known_works": len(entries), "coauthors": sorted(together.values(), key=lambda c: -c["n"])}  # fmt: skip


@router.get("/group")
def author_group(keys: str) -> dict:
    """Several people at once: their profiles and the books they signed together (exactly this set of persons)."""
    wanted = [k.strip() for k in keys.split(";") if k.strip()]
    if len(set(wanted)) < 2:
        raise HTTPException(422, "Indiquer au moins deux auteurs séparés par ;")
    lib = library_rw()
    first = books(lib, "w.id IN (SELECT work_id FROM work_authors WHERE author_key = ?)", [wanted[0]])
    people = persons_of(lib, [w["id"] for w in first])
    shared = [w for w in first if {k for k, _ in people.get(w["id"], [])} == set(wanted)]
    if not shared:
        raise HTTPException(404, "Aucun livre écrit en commun")
    man = manifest()
    try:
        profiles = []
        for k in wanted:
            row = man.execute("SELECT * FROM author_profiles WHERE author_key = ?", (k,)).fetchone()
            profiles.append({"key": k, "author": display_name(lib, k), "profile": profile_json(row)})
    finally:
        man.close()
    works = one_per_book(
        sorted(shared, key=lambda w: (w["series_key"] is None, w["series"] or "", w["series_index"] or 0, w["title"]))
    )
    return {"keys": wanted, "persons": profiles, "works": works}


@router.get("/page")
def author_page(key: str) -> dict:
    return page(key)


@router.post("/refresh")
def refresh(body: RefreshBody) -> dict:
    owned, name = owned_works(body.key)
    data = paths()[0].parent
    man = manifest()
    try:
        outcome = authors.refresh(
            man, make_http(), body.key, name, [w["title"] for w in owned], data / "author_images", body.title
        )
    except authors.PageNotFound as exc:
        raise HTTPException(422, f"Cette page Wikipédia n'existe pas ({exc}). Collez l'adresse complète de l'article.") from exc
    except SourceError as exc:
        raise HTTPException(502, f"Source injoignable : {exc}") from exc
    finally:
        man.close()
    return {**page(body.key), "outcome": outcome}


@router.put("/bio")
def edit_bio(body: BioBody) -> dict:
    _, name = owned_works(body.key)
    man = manifest()
    try:
        authors.save_bio(man, body.key, name, body.bio)
    finally:
        man.close()
    return page(body.key)


@router.put("/no-bio")
def no_bio(body: NoBioBody) -> dict:
    _, name = owned_works(body.key)
    man = manifest()
    try:
        authors.set_no_bio(man, body.key, name, body.value)
    finally:
        man.close()
    return page(body.key)


@router.get("/portrait")
def portrait(key: str) -> FileResponse:
    man = manifest()
    try:
        row = man.execute("SELECT image_file FROM author_profiles WHERE author_key = ?", (key,)).fetchone()
    finally:
        man.close()
    file = paths()[0].parent / "author_images" / row["image_file"] if row and row["image_file"] else None
    if not file or not file.is_file():
        raise HTTPException(404, "Pas de portrait")
    return FileResponse(file, headers={"Cache-Control": "max-age=86400"})
