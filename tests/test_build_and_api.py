import sqlite3
import unicodedata
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from biblio import build_db
from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
from biblio.web import app as webapp


def test_normalize_strips_accents_brackets_and_punctuation():
    assert build_db.normalize("L'Été (5th ed) [Pearson]!") == "l ete"


def test_work_key_groups_formats_of_same_book():
    assert build_db.work_key("Hobb, Robin", "L'Assassin royal") == build_db.work_key("Robin Hobb", "L Assassin Royal")


@pytest.fixture
def client(tmp_path: Path, monkeypatch):
    m = sqlite3.connect(tmp_path / "manifest.db")
    m.executescript(
        MANIFEST_SCHEMA
        + """
           CREATE TABLE classification (
               path TEXT PRIMARY KEY, category TEXT NOT NULL, author TEXT, title TEXT,
               source TEXT NOT NULL DEFAULT 'rule', status TEXT DEFAULT 'proposed');
           INSERT INTO files(path, name, ext, size, sha1, dest, status)
           VALUES ('/o/a.epub','Dune.epub','.epub',10,'s1','/d/Dune.epub','copied'),
                                    ('/o/a.pdf','Dune.pdf','.pdf',20,'s2','/d/Dune.pdf','copied'),
                                    ('/o/b.epub','Dune.epub','.epub',10,'s1',NULL,'duplicate');
           INSERT INTO classification(path, category, author, title) VALUES
               ('/o/a.epub','Romans/Science-fiction','Frank Herbert','Dune'),
               ('/o/a.pdf','Romans/Science-fiction','Frank Herbert','Dune');"""
    )
    m.commit()
    assert build_db.build(tmp_path) == (1, 2)  # two formats, one work
    monkeypatch.setattr(webapp, "DB_PATH", tmp_path / "library.db")
    return TestClient(webapp.app)


def test_search_finds_work_with_both_formats(client):
    data = client.get("/api/search", params={"q": "herb dun"}).json()
    assert data["total"] == 1
    assert sorted(f["ext"] for f in data["items"][0]["files"]) == [".epub", ".pdf"]


def test_search_filters_by_extension_and_category(client):
    assert client.get("/api/search", params={"ext": "mobi"}).json()["total"] == 0
    everything = client.get("/api/search", params={"category": "Romans", "ids_only": True}).json()
    assert everything["ids"] and everything["total"] == len(everything["ids"]) and everything["capped"] is False  # all the ids, no page limit
    assert "items" not in everything
    assert client.get("/api/search", params={"category": "Romans"}).json()["total"] == 1


def test_work_detail_lists_all_origins(client):
    detail = client.get("/api/works/1").json()
    epub = next(f for f in detail["files"] if f["ext"] == ".epub")
    assert sorted(epub["origins"]) == ["/o/a.epub", "/o/b.epub"]


def test_work_key_ignores_author_word_order():
    assert build_db.work_key("King,Stephen", "Désolation") == build_db.work_key("Stephen King", "Desolation")


def test_assign_by_author_persists_in_manifest_and_survives_rebuild(client, tmp_path, monkeypatch):
    monkeypatch.setenv("BIBLIO_DATA", str(tmp_path))
    m = sqlite3.connect(tmp_path / "manifest.db")
    m.execute("UPDATE classification SET category = 'Romans/_Genre-a-definir'")
    m.commit()
    build_db.build(tmp_path)

    key = build_db.author_key("Frank Herbert")
    res = client.post("/api/classify/assign", json={"author_key": key, "category": "Romans/Science-fiction"})
    assert res.json() == {"updated_works": 1, "updated_files": 2}
    assert client.get("/api/search", params={"category": "Romans/Science-fiction"}).json()["total"] == 1

    status = {r[0] for r in sqlite3.connect(tmp_path / "manifest.db").execute("SELECT status FROM classification")}
    assert status == {"accepted"}
    build_db.build(tmp_path)  # rebuild keeps the user's choice
    assert client.get("/api/search", params={"category": "Romans/Science-fiction"}).json()["total"] == 1


def test_assign_rejects_path_traversal(client):
    res = client.post("/api/classify/assign", json={"work_ids": [1], "category": "../etc"})
    assert res.status_code == 422


def test_files_without_author_are_not_merged_across_shelves_or_formats(tmp_path):
    m = sqlite3.connect(tmp_path / "manifest.db")
    m.executescript(
        MANIFEST_SCHEMA
        + """
           CREATE TABLE classification (path TEXT, category TEXT, author TEXT, title TEXT, status TEXT);
           INSERT INTO files(path, name, ext, size, sha1, dest, status)
           VALUES ('/a/00a.pdf','00a.pdf','.pdf',1,'h1','/d/1','copied'),
                                    ('/b/00a.pdf','00a.pdf','.pdf',1,'h2','/d/2','copied'),
                                    ('/c/00a.pdf','00a.pdf','.pdf',1,'h3','/d/3','copied'),
                                    ('/c/00a.epub','00a.epub','.epub',1,'h4','/d/4','copied');
           INSERT INTO classification VALUES ('/a/00a.pdf','Auto/Manuels-constructeurs/Alfa',NULL,NULL,'proposed'),
                                             ('/b/00a.pdf','Auto/Manuels-constructeurs/Fiat',NULL,NULL,'proposed'),
                                             ('/c/00a.pdf','Auto/Manuels-constructeurs/Fiat',NULL,NULL,'proposed'),
                                             ('/c/00a.epub','Auto/Manuels-constructeurs/Fiat',NULL,NULL,'proposed');"""
    )
    m.commit()
    works, files = build_db.build(tmp_path)
    assert (works, files) == (3, 4)  # Alfa; Fiat pdf+epub together; second Fiat pdf apart
    sizes = sorted(
        r[0] for r in sqlite3.connect(tmp_path / "library.db").execute("SELECT count(*) FROM files GROUP BY work_id")
    )
    assert sizes == [1, 1, 2]


def test_ai_paper_themes_become_article_shelves():
    import tomllib

    from biblio.classify import Classifier

    clf = Classifier(tomllib.loads(Path("structure.toml").read_text(encoding="utf-8")))
    path = "/Users/x/Mes_Livres/vers_agi_et_au_dela/articles/03_attention-et-contexte-long/2309.17453.pdf"
    assert clf.classify(path, "2309.17453.pdf", ".pdf")[0] == "Articles/IA/attention-et-contexte-long"


def test_search_sorts_by_author_year_and_filters_by_keyword(client, tmp_path, monkeypatch):
    lib = sqlite3.connect(tmp_path / "library.db")
    lib.execute('UPDATE works SET year = 1965, subjects = \'["Desert", "Politique"]\' WHERE id = 1')
    lib.execute(
        "INSERT INTO works(key, title, author, author_key, category, year, subjects) "
        "VALUES ('k2', 'Alpha', 'Zed Author', 'author zed', 'Romans/Fantasy', 2001, '[\"Magie\"]')"
    )
    lib.execute(
        "INSERT INTO works(key, title, author, author_key, category, year, subjects) "
        "VALUES ('k3', 'Beta', 'Abe Author', 'abe author', 'Romans/Fantasy', NULL, NULL)"
    )
    lib.commit()
    titles = lambda **p: [i["title"] for i in client.get("/api/search", params=p).json()["items"]]  # noqa: E731
    assert titles(sort="author") == ["Beta", "Dune", "Alpha"]  # Abe Author, Frank Herbert, Zed Author
    assert titles(sort="year")[:2] == ["Alpha", "Dune"] and titles(sort="year")[-1] == "Beta"  # undated books last
    assert titles(keyword="magie") == ["Alpha"]
    assert titles(keyword="politique", category="Romans") == ["Dune"]
    assert client.get("/api/search", params={"sort": "; DROP TABLE works"}).status_code == 422


def test_shelves_summarise_top_level_categories(client, tmp_path, monkeypatch):
    monkeypatch.setenv("BIBLIO_DATA", str(tmp_path))  # the shelves API reads the data folder from the environment
    body = client.get("/api/shelves").json()
    assert [(s["name"], s["n"]) for s in body["shelves"]] == [("Romans", 1)]
    assert body["shelves"][0]["subs"] == [{"category": "Romans/Science-fiction", "n": 1}]
    assert body["shelves"][0]["covers"] == []  # nothing cached yet: tiles fall back to typographic covers


def test_manual_brands_are_split_into_alphabetical_boxes():
    import tomllib
    from pathlib import Path

    from biblio.classify import Classifier

    clf = Classifier(tomllib.loads(Path("structure.toml").read_text(encoding="utf-8")))
    root = "/x/Livre PDF /Mecanique  Auto/revues techniques/"
    box = lambda brand: clf.classify(f"{root}{brand}/Modele/01.pdf", "01.pdf", ".pdf")[0]  # noqa: E731
    assert box("Alfa Romeo") == "Auto/Manuels-constructeurs/A-C/Alfa Romeo"
    assert box("Fiat") == "Auto/Manuels-constructeurs/D-L/Fiat"
    assert box("Nissan manuels constructeur") == "Auto/Manuels-constructeurs/M-N/Nissan"
    assert box("Peugeot_Vrac") == "Auto/Manuels-constructeurs/O-P/Peugeot"  # one brand, one folder
    assert box("Renault") == "Auto/Manuels-constructeurs/Q-S/Renault"
    assert box("VW") == "Auto/Manuels-constructeurs/T-Z/VW"


@pytest.mark.parametrize("form", ["NFC", "NFD"])
def test_search_ignores_how_accents_are_encoded(tmp_path, monkeypatch, form):
    """A title from a Mac file name (e + U+0301) is found by a typed or pasted query written either way."""
    title = unicodedata.normalize("NFD", "Rupture dans le réel - Emergence")
    m = sqlite3.connect(tmp_path / "manifest.db")
    m.executescript(
        MANIFEST_SCHEMA
        + """CREATE TABLE classification (
               path TEXT PRIMARY KEY, category TEXT NOT NULL, author TEXT, title TEXT,
               source TEXT NOT NULL DEFAULT 'rule', status TEXT DEFAULT 'proposed');"""
    )
    m.execute(
        "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES ('/o/a.epub','a.epub','.epub',10,'s1','/d/a.epub','copied')"
    )
    m.execute("INSERT INTO classification(path, category, author, title) VALUES ('/o/a.epub','Romans','P. Hamilton',?)", (title,))
    m.commit()
    build_db.build(tmp_path)
    monkeypatch.setattr(webapp, "DB_PATH", tmp_path / "library.db")
    query = unicodedata.normalize(form, "Rupture dans le réel - Emergence")
    assert TestClient(webapp.app).get("/api/search", params={"q": query}).json()["total"] == 1


def test_version_is_the_package_version(client):
    from biblio import __version__

    assert __version__ != "0.0.0"
    assert client.get("/api/version").json() == {"version": __version__}
