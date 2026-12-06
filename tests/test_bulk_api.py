import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from biblio import build_db
from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
from biblio.web import app as webapp

BOOKS = [
    "Perry Rhodan 160 - L'enlèvement de l'élu.epub",
    "Perry Rhodan-141 Crystal catastrophe.epub",
    "Perry Rhodan 172 - Le Gouffre entre les galaxies.epub",
    "Dune.epub",
]


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "structure.toml").write_text('library_root = "/x"\nunsorted = "_A-classer"\n')
    monkeypatch.setenv("BIBLIO_DATA", str(data))
    monkeypatch.setenv("BIBLIO_STRUCTURE", str(tmp_path / "structure.toml"))
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA)
    for i, name in enumerate(BOOKS):
        author = "Frank Herbert" if name == "Dune.epub" else "Perry Rhodan"
        m.execute(
            "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES (?, ?, '.epub', 9, ?, ?, 'copied')",
            (f"/o/{name}", name, f"{i:040d}", f"/o/{name}"),
        )
        m.execute(
            "INSERT INTO classification(path, category, author, title, source, status)"
            " VALUES (?, 'Romans/Science-fiction', ?, ?, 'rule', 'proposed')",
            (f"/o/{name}", author, name[:-5]),
        )
    m.commit()
    build_db.build(data)
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    return TestClient(webapp.app), data


FIX = {
    "selection": {"author_key": "rhodan p"},
    "changes": {
        "series_from_author": True,
        "author": "K.H. Scheer",
        "index_from_title": True,
        "strip_series_from_title": True,
    },
}


def test_preview_changes_nothing(env):
    client, data = env
    r = client.post("/api/bulk/apply", json={**FIX, "dry_run": True}).json()
    assert r["matched"] == 3 and not r["applied"]
    assert {p["after"]["n"] for p in r["preview"]} == {141, 160, 172}
    assert client.get("/api/authors?q=Rhodan").json()["total"] == 1


def test_author_that_is_a_series_becomes_a_series_of_the_real_author(env):
    client, _ = env
    r = client.post("/api/bulk/apply", json={**FIX, "dry_run": False}).json()
    assert r["applied"] and r["matched"] == 3
    series = client.get("/api/series").json()["items"]
    assert [(s["series"], s["n"]) for s in series] == [("Perry Rhodan", 3)]
    detail = client.get("/api/series/detail", params={"key": series[0]["series_key"]}).json()
    assert [w["series_index"] for w in detail["works"]] == [141, 160, 172]
    assert detail["works"][0]["title"] == "Crystal catastrophe" and detail["author"] == "K.H. Scheer"
    assert client.get("/api/authors?q=Rhodan").json()["total"] == 0


def test_changes_survive_a_rebuild(env):
    client, data = env
    client.post("/api/bulk/apply", json={**FIX, "dry_run": False})
    build_db.build(data)
    series = client.get("/api/series").json()["items"]
    assert [(s["series"], s["n"], s["author"]) for s in series] == [("Perry Rhodan", 3, "K.H. Scheer")]


def test_selection_is_required_and_ticks_narrow_it(env):
    client, _ = env
    assert client.post("/api/bulk/apply", json={"selection": {}, "changes": {"author": "X"}}).status_code == 422
    ids = [w["id"] for w in client.post("/api/bulk/select", json={"author_key": "rhodan p"}).json()["items"]]
    sel = {"author_key": "rhodan p", "work_ids": ids[:1]}
    r = client.post("/api/bulk/apply", json={"selection": sel, "changes": {"author": "Z"}, "dry_run": True}).json()
    assert r["matched"] == 1


def test_semicolon_authors_each_get_a_page_and_the_pair_shares_the_books(env):
    client, _ = env
    r = client.post(
        "/api/bulk/apply",
        json={
            "selection": {"author_key": "rhodan p"},
            "changes": {"author": "Scheer, K.-H. ; Darlton, Clark"},
            "dry_run": False,
        },
    ).json()
    assert r["applied"]
    keys = {a["author_key"] for a in client.get("/api/authors?q=Darlton").json()["items"]}
    assert keys == {"darlton c", "darlton c;scheer k"}  # the person, and the pair
    solo = client.get("/api/authors/page", params={"key": "scheer k"}).json()
    assert solo["bibliography"]["owned"] == 0 and solo["coauthors"] == [
        {"key": "darlton c", "name": "Darlton, Clark", "n": 3}
    ]
    pair = client.get("/api/authors/group", params={"keys": "scheer k;darlton c"}).json()
    assert len(pair["works"]) == 3 and [p["author"] for p in pair["persons"]] == ["Scheer, K.-H.", "Darlton, Clark"]


def test_a_single_book_gets_its_series_and_volume_from_the_panel(env):
    client, data = env
    wid = client.get("/api/search?q=Dune").json()["items"][0]["id"]
    assert client.get(f"/api/works/{wid}").json()["series"] is None
    assert client.patch(f"/api/works/{wid}", json={"series": "Cycle de Dune", "series_index": 1}).status_code == 200
    w = client.get(f"/api/works/{wid}").json()
    assert (w["series"], w["series_index"]) == ("Cycle de Dune", 1)
    build_db.build(data)  # survives a rebuild
    wid = client.get("/api/search?q=Dune").json()["items"][0]["id"]
    assert client.get(f"/api/works/{wid}").json()["series"] == "Cycle de Dune"
    assert client.patch(f"/api/works/{wid}", json={"series": ""}).status_code == 200
    assert client.get(f"/api/works/{wid}").json()["series"] is None


def test_merge_duplicates_keeps_chosen_values_and_files(env):
    client, data = env
    ids = [w["id"] for w in client.post("/api/bulk/select", json={"author_key": "rhodan p"}).json()["items"]][:2]
    cand = client.get("/api/merge/candidates", params={"ids": ",".join(map(str, ids))}).json()
    assert len(cand["works"]) == 2
    files = [f["id"] for w in cand["works"] for f in w["files"]]
    body = {
        "work_ids": ids,
        "values": {"title": "Un seul titre", "author": "K.H. Scheer", "year": 1971},
        "keep_files": files[:1],
    }
    r = client.post("/api/merge/apply", json=body).json()
    assert r["merged_works"] == 2 and r["hidden_files"] == 1
    found = client.get("/api/search?q=Un seul titre").json()["items"]
    assert len(found) == 1 and len(found[0]["files"]) == 1
    build_db.build(data)
    assert len(client.get("/api/search?q=Un seul titre").json()["items"]) == 1
    assert client.post("/api/merge/apply", json={**body, "keep_files": []}).status_code == 422


def test_a_series_named_by_hand_absorbs_the_same_named_automatic_one(env):
    client, data = env
    m = sqlite3.connect(data / "manifest.db")
    m.execute(
        "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES ('/o/x.epub', 'Perry Rhodan - 7 - Titre.epub', '.epub', 9, ?, '/o/x.epub', 'copied')",
        (f"{99:040d}",),
    )
    m.execute(
        "INSERT INTO classification(path, category, author, source, status) VALUES ('/o/x.epub', 'Romans/Science-fiction', 'Jean Dupont', 'rule', 'proposed')"
    )
    m.commit()
    client.post("/api/bulk/apply", json={**FIX, "dry_run": False})
    build_db.build(data)
    series = client.get("/api/series").json()["items"]
    assert [(s["series"], s["n"]) for s in series] == [("Perry Rhodan", 4)]


def test_the_books_ticked_in_the_lists_are_enough_to_select_and_change(env):
    client, data = env
    ids = [r[0] for r in sqlite3.connect(data / "library.db").execute("SELECT id FROM works ORDER BY id LIMIT 2")]
    found = client.post("/api/bulk/select", json={"work_ids": ids}).json()
    assert found["matched"] == 2 and sorted(w["id"] for w in found["items"]) == sorted(ids)
    assert all(w["file_id"] and w["ext"] == ".epub" for w in found["items"])  # each title can be browsed
    res = client.post("/api/bulk/apply", json={"selection": {"work_ids": ids}, "changes": {"series": "Ma série"}, "dry_run": False}).json()
    assert res["matched"] == 2 and res["applied"]
    names = [r[0] for r in sqlite3.connect(data / "library.db").execute("SELECT series FROM works WHERE id IN (?, ?)", ids)]
    assert names == ["Ma série", "Ma série"]


def ids_of(data: Path) -> list[int]:
    return [r[0] for r in sqlite3.connect(data / "library.db").execute("SELECT id FROM works ORDER BY id")]


SERIES_PATTERN = r"^(?P<serie>.+?)[ -]+(?P<tome>\d{1,3})[ -]+(?P<titre>.+)$"


def test_file_names_are_listed_with_the_books(env):
    client, data = env
    found = client.post("/api/bulk/select", json={"work_ids": ids_of(data)}).json()["items"]
    assert {w["file_name"] for w in found} >= {"Dune", "Perry Rhodan 160 - L'enlèvement de l'élu"}


def test_the_pattern_is_tried_live_with_what_each_group_captures(env):
    client, data = env
    body = {"selection": {"work_ids": ids_of(data)}, "pattern": SERIES_PATTERN, "source": "filename"}
    res = client.post("/api/bulk/regex-test", json=body).json()
    assert res["total"] == 4 and res["matched"] == 3  # Dune has no number
    first = res["samples"][0]["groups"]
    assert {g["field"] for g in first} == {"series", "series_index", "title"}
    assert [u["text"] for u in res["unmatched"]] == ["Dune"]
    wrong = client.post("/api/bulk/regex-test", json={**body, "pattern": "(?P<titre>.+"}).json()
    assert "parenthèse" in wrong["error"]
    help_ = client.get("/api/bulk/regex-help").json()
    assert help_["templates"] and "series_index" in help_["fields"]


def test_fields_are_filled_from_file_names_with_a_preview_then_for_real(env):
    client, data = env
    ch = {"regex_pattern": SERIES_PATTERN, "regex_source": "filename"}
    body = {"selection": {"work_ids": ids_of(data)}, "changes": ch}
    preview = client.post("/api/bulk/apply", json={**body, "dry_run": True}).json()
    assert preview["regex"] == {"matched": 3, "unmatched": 1, "unmatched_examples": ["Dune"]}
    assert not preview["applied"]
    assert client.post("/api/bulk/select", json={"work_ids": ids_of(data)}).json()["items"][0]["series"] != "Perry Rhodan"
    done = client.post("/api/bulk/apply", json={**body, "dry_run": False}).json()
    assert done["applied"]
    lib = sqlite3.connect(data / "library.db")
    rows = lib.execute("SELECT title, series, series_index FROM works WHERE series = 'Perry Rhodan' ORDER BY series_index").fetchall()
    assert rows == [("Crystal catastrophe", "Perry Rhodan", 141), ("L'enlèvement de l'élu", "Perry Rhodan", 160),
                    ("Le Gouffre entre les galaxies", "Perry Rhodan", 172)]  # fmt: skip
    assert lib.execute("SELECT series FROM works WHERE title = 'Dune'").fetchone()[0] is None  # no match: untouched


def test_year_and_publisher_can_be_filled_and_survive_a_rebuild(env):
    client, data = env
    m = sqlite3.connect(data / "manifest.db")
    m.execute("UPDATE classification SET title = 'Dune (1970) - Laffont' WHERE title = 'Dune'")
    m.commit()
    build_db.build(data)
    lib = sqlite3.connect(data / "library.db")
    wid = lib.execute("SELECT id FROM works WHERE title LIKE 'Dune%'").fetchone()[0]
    ch = {"regex_pattern": r"^(?P<titre>.+?) \((?P<annee>\d{4})\) - (?P<editeur>.+)$"}
    done = client.post("/api/bulk/apply", json={"selection": {"work_ids": [wid]}, "changes": ch, "dry_run": False}).json()
    assert done["applied"]
    row = "SELECT title, year, publisher FROM works WHERE id = ?"
    assert lib.execute(row, (wid,)).fetchone() == ("Dune", 1970, "Laffont")
    build_db.build(data)  # the manifest keeps the edit
    assert sqlite3.connect(data / "library.db").execute("SELECT title, year, publisher FROM works WHERE title = 'Dune'").fetchone() == ("Dune", 1970, "Laffont")


def test_only_empty_fields_are_filled_when_asked(env):
    client, data = env
    ids = ids_of(data)
    body = {"selection": {"work_ids": ids}, "dry_run": False,
            "changes": {"regex_pattern": r"^(?P<auteur>[A-Z]\w+ [A-Z]\w+)", "regex_source": "title", "regex_only_empty": True}}  # fmt: skip
    client.post("/api/bulk/apply", json=body)
    lib = sqlite3.connect(data / "library.db")
    assert lib.execute("SELECT author FROM works WHERE title = 'Dune'").fetchone()[0] == "Frank Herbert"  # known author kept


def test_a_bad_pattern_is_refused_with_its_explanation(env):
    client, data = env
    res = client.post("/api/bulk/apply", json={"selection": {"work_ids": ids_of(data)}, "changes": {"regex_pattern": "(?P<a>x"}, "dry_run": True})
    assert res.status_code == 422 and "parenthèse" in res.json()["detail"]
