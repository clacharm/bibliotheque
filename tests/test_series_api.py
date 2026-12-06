import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from biblio import build_db
from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
from biblio.web import app as webapp

BOOKS = [  # file name, category, author
    ("Peter F. Hamilton - L'aube de la nuit - 1 - Emergence.epub", "Romans/Science-fiction", "Peter F. Hamilton"),
    ("Peter F. Hamilton - L'aube de la nuit - 2 - Expansion.epub", "Romans/Science-fiction", "Peter F. Hamilton"),
    ("Hamilton, Peter F. - L'aube de la nuit - 4 - Conflit.epub", "Romans/Science-fiction", "Hamilton, Peter F."),
    ("Peter F. Hamilton - Manhattan a l'envers.epub", "Romans/Science-fiction", "Peter F. Hamilton"),
    ("Dune.epub", "Romans/Science-fiction", "Frank Herbert"),
]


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
    return TestClient(webapp.app)


def test_a_series_lists_its_volumes_in_order_and_names_the_gaps(client):
    listing = client.get("/api/series").json()
    assert (
        listing["total"] == 1 and listing["items"][0]["series"] == "L'aube de la nuit" and listing["items"][0]["n"] == 3
    )
    detail = client.get("/api/series/detail", params={"key": listing["items"][0]["series_key"]}).json()
    assert [w["series_index"] for w in detail["works"]] == [1, 2, 4] and detail["missing"] == [3]
    assert detail["author"] in ("Peter F. Hamilton", "Hamilton, Peter F.")


def test_authors_group_the_spellings_of_one_name(client):
    authors = {a["author_key"]: a for a in client.get("/api/authors").json()["items"]}
    assert (
        len(authors) == 2
        and max(a["n"] for a in authors.values()) == 4
        and len(client.get("/api/authors?q=herbert").json()["items"]) == 1
    )
    key = next(k for k, a in authors.items() if a["n"] == 4)
    detail = client.get("/api/authors/detail", params={"key": key}).json()
    assert [g["series"] for g in detail["series"]] == ["L'aube de la nuit"]
    assert [w["title"].endswith("Manhattan a l'envers") for w in detail["alone"]] == [True]


def test_unknown_series_or_author_is_a_404(client):
    assert client.get("/api/series/detail", params={"key": "nope"}).status_code == 404
    assert client.get("/api/authors/detail", params={"key": "nope"}).status_code == 404
