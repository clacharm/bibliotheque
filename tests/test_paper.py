import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from biblio import build_db
from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
from biblio.web import app as webapp


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "structure.toml").write_text('library_root = "/x"\nunsorted = "_A-classer"\n')
    monkeypatch.setenv("BIBLIO_DATA", str(data))
    monkeypatch.setenv("BIBLIO_STRUCTURE", str(tmp_path / "structure.toml"))
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA)
    for i, (name, author) in enumerate([("Dune.epub", "Frank Herbert"), ("Hyperion.epub", "Dan Simmons")]):
        m.execute(
            "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES (?, ?, '.epub', 9, ?, ?, 'copied')",
            (f"/o/{name}", name, f"{i:040d}", f"/o/{name}"),
        )
        m.execute(
            "INSERT INTO classification(path, category, author, source, status)"
            " VALUES (?, 'Romans/Science-fiction', ?, 'rule', 'proposed')",
            (f"/o/{name}", author),
        )
    m.commit()
    build_db.build(data)
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    return TestClient(webapp.app), data


def one(client, q):
    return client.get("/api/search", params={"q": q}).json()["items"][0]


def test_the_paper_flag_sits_next_to_the_digital_formats_and_survives_a_rebuild(env):
    client, data = env
    wid = one(client, "Dune")["id"]
    assert (
        client.patch(f"/api/works/{wid}", json={"paper": True, "paper_location": "Salon, étagère 2"}).status_code == 200
    )
    w = client.get(f"/api/works/{wid}").json()
    assert w["paper"] == 1 and w["paper_location"] == "Salon, étagère 2" and len(w["files"]) == 1
    build_db.build(data)
    assert [i["title"] for i in client.get("/api/search", params={"possession": "papier"}).json()["items"]] == ["Dune"]
    wid = one(client, "Dune")["id"]
    assert client.patch(f"/api/works/{wid}", json={"paper": False}).status_code == 200
    assert client.get("/api/search", params={"possession": "papier"}).json()["total"] == 0


def test_paper_only_and_wished_books_are_works_without_files(env):
    client, data = env
    a = client.post(
        "/api/paper", json={"title": "Le Livre du soleil", "author": "Gene Wolfe", "location": "Cave"}
    ).json()["id"]
    b = client.post(
        "/api/paper",
        json={
            "title": "Les Cantos d'Hyperion",
            "author": "Dan Simmons",
            "wish": True,
            "series": "Hyperion",
            "series_index": 2,
        },
    ).json()["id"]
    assert client.get("/api/search", params={"possession": "papier-seul"}).json()["total"] == 1
    assert [i["title"] for i in client.get("/api/search", params={"possession": "souhaite"}).json()["items"]] == [
        "Les Cantos d'Hyperion"
    ]
    assert client.patch(f"/api/works/{a}", json={"title": "Le Livre du Nouveau Soleil"}).status_code == 200
    build_db.build(data)  # everything comes back from manifest.db
    titles = {i["title"] for i in client.get("/api/search", params={"q": "soleil"}).json()["items"]}
    assert titles == {"Le Livre du Nouveau Soleil"}
    assert client.get("/api/search", params={"possession": "souhaite"}).json()["total"] == 1
    export = client.get("/api/paper/wishlist", params={"format": "txt"})
    assert export.status_code == 200 and "Dan Simmons — Les Cantos d'Hyperion (Hyperion, tome 2)" in export.text
    assert (
        "Auteur;Titre" in client.get("/api/paper/wishlist").text
        or "Auteur,Titre" in client.get("/api/paper/wishlist").text
    )
    assert b


def test_a_paper_book_that_looks_like_a_digital_one_is_proposed_instead(env):
    client, _ = env
    r = client.get("/api/paper/matches", params={"title": "Dune", "author": "Frank Herbert"}).json()["items"]
    assert [m["title"] for m in r] == ["Dune"]


def test_bulk_can_tick_paper_on_many_digital_books(env):
    client, _ = env
    body = {
        "selection": {"category": "Romans"},
        "changes": {"paper": True, "paper_location": "Bureau"},
        "dry_run": False,
    }
    assert client.post("/api/bulk/apply", json=body).json()["matched"] == 2
    assert client.get("/api/search", params={"possession": "papier"}).json()["total"] == 2


def test_a_file_can_be_flagged_as_to_rework_and_found_again(env):
    client, data = env
    item = one(client, "Dune")
    fid = client.get(f"/api/works/{item['id']}").json()["files"][0]["id"]
    assert client.post("/api/works/rework", json={"file_id": fid, "on": True}).json() == {"ok": True, "rework": True}
    assert [i["title"] for i in client.get("/api/search", params={"possession": "retravailler"}).json()["items"]] == [
        "Dune"
    ]
    build_db.build(data)  # the flag lives in manifest.db
    assert client.get("/api/search", params={"possession": "retravailler"}).json()["total"] == 1
    fid = client.get(f"/api/works/{one(client, 'Dune')['id']}").json()["files"][0]["id"]
    assert client.post("/api/works/rework", json={"file_id": fid, "on": False}).json()["rework"] is False
    assert client.get("/api/search", params={"possession": "retravailler"}).json()["total"] == 0
