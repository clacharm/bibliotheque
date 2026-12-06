import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from biblio import build_db
from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
from biblio.web import app as webapp
from biblio.web import authors_api
from tests.test_authors import PORTRAIT, World

BOOKS = [  # file name, category, author
    ("Peter F. Hamilton - L'aube de la nuit - 1 - Emergence.epub", "Romans/Science-fiction", "Peter F. Hamilton"),
    ("Peter F. Hamilton - L'aube de la nuit - 2 - Expansion.epub", "Romans/Science-fiction", "Peter F. Hamilton"),
    ("Hamilton, Peter F. - L'aube de la nuit - 4 - Conflit.epub", "Romans/Science-fiction", "Hamilton, Peter F."),
    ("Peter F. Hamilton - Manhattan a l'envers.epub", "Romans/Science-fiction", "Peter F. Hamilton"),
    ("Dune.epub", "Romans/Science-fiction", "Frank Herbert"),
]
KEY = "hamilton p"


@pytest.fixture
def client(tmp_path: Path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "structure.toml").write_text('library_root = "/x"\nunsorted = "_A-classer"\n')
    monkeypatch.setenv("BIBLIO_DATA", str(data))
    monkeypatch.setenv("BIBLIO_STRUCTURE", str(tmp_path / "structure.toml"))
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA)
    for i, (name, category, author) in enumerate(BOOKS):
        m.execute(
            "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES (?, ?, '.epub', 9, ?, ?, 'copied')",
            (f"/o/{name}", name, f"{i:040d}", f"/o/{name}"),
        )
        m.execute(
            "INSERT INTO classification(path, category, author, source, status) VALUES (?, ?, ?, 'rule', 'proposed')",
            (f"/o/{name}", category, author),
        )
    m.commit()
    build_db.build(data)
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    world = World()
    monkeypatch.setattr(authors_api, "make_http", world.http)
    c = TestClient(webapp.app)
    c.world = world
    return c


def test_page_before_any_refresh_shows_owned_books_and_no_profile(client):
    body = client.get("/api/authors/page", params={"key": KEY}).json()
    assert body["profile"] is None and body["known_works"] == 0
    assert body["bibliography"]["owned"] == body["bibliography"]["total"] == 4
    assert client.world.requests == []  # reading never reaches the web


def test_refresh_fills_the_page_with_absent_books_and_credits(client):
    body = client.post("/api/authors/refresh", json={"key": KEY}).json()
    assert body["outcome"] == "found"
    profile = body["profile"]
    assert profile["bio_license"].startswith("CC BY-SA") and profile["bio_source"].endswith("/Peter_F._Hamilton")
    assert profile["image"] == "/api/authors/portrait?key=hamilton%20p" and "image_file" not in profile
    b = body["bibliography"]
    assert b["owned"] == 4 and b["total"] > 15
    absent = [i for g in b["series"] for i in g["items"] if i["kind"] == "absent"] + [
        i for i in b["alone"] if i["kind"] == "absent"
    ]
    assert len(absent) == b["total"] - b["owned"] and all("work" not in i for i in absent)
    owned = [i for g in b["series"] for i in g["items"] if i["kind"] == "owned"] + [
        i for i in b["alone"] if i["kind"] == "owned"
    ]
    assert all(i["work"]["files"] for i in owned)  # owned entries carry the full work, files included
    portrait = client.get(profile["image"])
    assert portrait.status_code == 200 and portrait.content == PORTRAIT


def test_bio_edit_survives_a_refresh_and_no_bio_toggle(client):
    client.post("/api/authors/refresh", json={"key": KEY})
    edited = client.put("/api/authors/bio", json={"key": KEY, "bio": "Texte maison."}).json()["profile"]
    assert edited["bio"] == "Texte maison." and edited["edited"] and edited["bio_source"] is None
    after = client.post("/api/authors/refresh", json={"key": KEY}).json()["profile"]
    assert after["bio"] == "Texte maison."
    assert client.put("/api/authors/no-bio", json={"key": KEY, "value": True}).json()["profile"]["no_bio"] is True


def test_no_bio_author_refresh_does_nothing_and_unknown_author_is_404(client):
    client.put("/api/authors/no-bio", json={"key": KEY, "value": True})
    body = client.post("/api/authors/refresh", json={"key": KEY}).json()
    assert body["outcome"] == "skipped" and client.world.requests == []
    assert client.get("/api/authors/page", params={"key": "nobody"}).status_code == 404
    assert client.get("/api/authors/portrait", params={"key": KEY}).status_code == 404


def test_existing_author_endpoints_still_work(client):
    assert client.get("/api/authors").json()["total"] == 2
    assert client.get("/api/authors/detail", params={"key": KEY}).json()["count"] == 4


def test_unreachable_sources_give_502_and_record_nothing(client, monkeypatch):
    import httpx

    from biblio.sources import Http

    def down(request):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(
        authors_api, "make_http", lambda: Http(transport=httpx.MockTransport(down), sleep=lambda _: None)
    )
    assert client.post("/api/authors/refresh", json={"key": KEY}).status_code == 502
    assert client.get("/api/authors/page", params={"key": KEY}).json()["profile"] is None


def test_batch_is_resumable_and_most_prolific_first(client, tmp_path):
    from biblio import authors

    data = Path(__import__("os").environ["BIBLIO_DATA"])
    counts = authors.run_batch(data, 1, client.world.http())
    assert counts["found"] == 1  # Hamilton has 4 books, Herbert 1
    man = sqlite3.connect(data / "manifest.db")
    assert [r[0] for r in man.execute("SELECT author_key FROM author_profiles")] == [KEY]
    before = len(client.world.requests)
    counts = authors.run_batch(data, 5, client.world.http())  # Hamilton is done: only Herbert is looked up
    assert counts["found"] + counts["none"] == 1 and len(client.world.requests) > before
    assert man.execute("SELECT count(*) FROM author_profiles").fetchone()[0] == 2


def test_a_page_named_by_address_is_used_and_a_missing_one_is_explained(client):
    ok = client.post("/api/authors/refresh", json={"key": KEY, "title": "https://fr.wikipedia.org/wiki/Peter_F._Hamilton"})
    assert ok.status_code == 200 and ok.json()["profile"]["match_note"] == "page indiquée à la main"
    missing = client.post("/api/authors/refresh", json={"key": KEY, "title": "https://fr.wikipedia.org/wiki/Page_inexistante_xyz"})
    assert missing.status_code == 422 and "n'existe pas" in missing.json()["detail"]
    assert client.get("/api/authors/page", params={"key": KEY}).json()["profile"]["wikipedia_title"] == "Peter F. Hamilton"  # kept
