import sqlite3
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from biblio import build_db, enrich
from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
from biblio.web import app as webapp
from biblio.web import enrich_api
from tests.test_enrich import fake_http


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "structure.toml").write_text('library_root = "/unused"\nunsorted = "_A-classer"\n')
    monkeypatch.setenv("BIBLIO_DATA", str(data))
    monkeypatch.setenv("BIBLIO_STRUCTURE", str(tmp_path / "structure.toml"))
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA + enrich.SCHEMA)
    for sha, ext in (("s1", ".pdf"), ("s2", ".epub")):
        m.execute(
            "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES (?, ?, ?, 9, ?, ?, 'copied')",
            (f"/o/cc{ext}", f"Clean Code{ext}", ext, sha, f"/d/cc{ext}"),
        )
        m.execute(
            "INSERT INTO classification(path, category, author, title, source) "
            "VALUES (?, 'Informatique/Divers', NULL, NULL, 'rule')",
            (f"/o/cc{ext}",),
        )
    m.commit()
    build_db.build(data)
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    return TestClient(webapp.app), data


def test_edit_updates_library_manifest_and_survives_rebuild(env):
    client, data = env
    body = {
        "title": "Clean Code (2e ed.)", "author": "Robert C. Martin", "category": "Informatique/Python",
        "year": 2008, "isbn": "9780132350884", "subjects": ["Software", " Agile "],
    }  # fmt: skip
    assert client.patch("/api/works/1", json=body).status_code == 200

    work = client.get("/api/works/1").json()
    assert (work["title"], work["author"], work["category"], work["year"]) == (
        "Clean Code (2e ed.)", "Robert C. Martin", "Informatique/Python", 2008,
    )  # fmt: skip
    assert client.get("/api/search", params={"q": "martin agile"}).json()["total"] == 1

    build_db.build(data)  # nothing is lost on rebuild, and both formats stay together
    row = (
        sqlite3.connect(data / "library.db")
        .execute("SELECT title, author, category, year, isbn, subjects, (SELECT count(*) FROM files) FROM works")
        .fetchall()
    )
    assert row == [("Clean Code (2e ed.)", "Robert C. Martin", "Informatique/Python", 2008, "9780132350884",
                    '["Software", "Agile"]', 2)]  # fmt: skip


def test_edit_can_clear_a_field_and_rejects_bad_input(env):
    client, _ = env
    client.patch("/api/works/1", json={"publisher": "Prentice Hall"})
    client.patch("/api/works/1", json={"publisher": "  "})
    assert client.get("/api/works/1").json()["publisher"] is None
    assert client.patch("/api/works/1", json={"title": ""}).status_code == 422
    assert client.patch("/api/works/1", json={"category": "../x"}).status_code == 422
    assert client.patch("/api/works/99", json={"year": 2000}).status_code == 404


def test_lookup_uses_typed_values_and_returns_candidates(env, monkeypatch):
    client, _ = env
    monkeypatch.setattr(enrich_api, "make_http", lambda: fake_http())
    res = client.post("/api/works/1/lookup", json={"isbn": "0132350882", "title": "Clean Code"}).json()
    assert res["ids"]["isbn"] == "9780132350884"
    best = res["candidates"][0]
    assert best["source"] == "openlibrary" and best["year"] == 2008 and "Handbook" in best["title"]


def test_lookup_reports_unreachable_sources(env, monkeypatch):
    client, _ = env
    from biblio.sources import Http

    monkeypatch.setattr(
        enrich_api,
        "make_http",
        lambda: Http(transport=httpx.MockTransport(lambda r: httpx.Response(503)), sleep=lambda _: None),
    )
    res = client.post("/api/works/1/lookup", json={"title": "Clean Code"}).json()
    assert res["failed"] is True and res["candidates"] == []


def test_ensure_classification_creates_the_missing_row_once(tmp_path):
    import sqlite3

    from biblio.web.classify_api import ensure_classification

    man = sqlite3.connect(tmp_path / "m.db")
    man.executescript(
        """CREATE TABLE files (path TEXT PRIMARY KEY, sha1 TEXT, status TEXT);
           CREATE TABLE classification (path TEXT PRIMARY KEY, category TEXT NOT NULL, author TEXT, title TEXT,
                                        source TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'proposed');
           INSERT INTO files VALUES ('/a.pdf', 's1', 'copied'), ('/b.pdf', 's1', 'duplicate');"""
    )
    ensure_classification(man, "s1")
    ensure_classification(man, "s1")
    assert man.execute("SELECT path, category, title FROM classification").fetchall() == [("/a.pdf", "_A-classer", None)]
