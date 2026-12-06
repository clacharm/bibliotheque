import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from biblio import build_db, epubspell
from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
from biblio.web import app as webapp
from tests.test_epubspell import filler, make_book

PARAGRAPHS = [
    *filler(50),
    "Le rnilitaire attendait près de la porte.",
    "Le rnilitaire <i>regardait</i> l 'homme sans rien dire.",
    "Un capitaine zorglub salua la <b>foule</b>.",
    '<span class="rnilitaire">Ie</span> soir tombait sur la station.',
]


def sha1(path: Path) -> str:
    return hashlib.sha1(path.read_bytes()).hexdigest()


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    library = tmp_path / "Bibliotheque"
    library.mkdir()
    (tmp_path / "structure.toml").write_text(f'library_root = "{library}"\nunsorted = "_A-classer"\n')
    monkeypatch.setenv("BIBLIO_DATA", str(data))
    monkeypatch.setenv("BIBLIO_STRUCTURE", str(tmp_path / "structure.toml"))
    monkeypatch.setenv("BIBLIO_LIBRARY", str(library))
    source = make_book(tmp_path / "Dune.epub", PARAGRAPHS)
    other = tmp_path / "Autre.pdf"
    other.write_bytes(b"%PDF-1.4 fake")
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA)
    for p, ext in ((source, ".epub"), (other, ".pdf")):
        m.execute(
            "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES (?, ?, ?, ?, ?, ?, 'copied')",
            (str(p), p.name, ext, p.stat().st_size, sha1(p), str(p)),
        )
        m.execute(
            "INSERT INTO classification(path, category, author, title, source, status) "
            "VALUES (?, 'Romans/Science-fiction', ?, ?, 'test', 'accepted')",
            (str(p), "Frank Herbert", p.stem),
        )
    m.commit()
    build_db.build(data)
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    lib = sqlite3.connect(data / "library.db")
    ids = {r[1]: r[0] for r in lib.execute("SELECT id, ext FROM files")}
    return TestClient(webapp.app), ids, source, data, library


def test_analysis_lists_the_suspects_with_progress(env):
    client, ids, _, data, _ = env
    res = client.get(f"/api/editor/{ids['.epub']}/analysis").json()
    words = {i["word"]: i for i in res["items"]}
    assert words["rnilitaire"]["count"] == 2 and words["rnilitaire"]["suggestions"][0]["word"] == "militaire"
    assert "l '" in words and "Ie" in words and "zorglub" in words
    assert res["progress"]["total"] == len(res["items"]) and res["progress"]["fixed"] == 0 and not res["dirty"]
    assert list((data / "editor" / "analysis").glob("*.json"))  # cached for the next visit


def test_only_epubs_and_known_files_can_be_edited(env):
    client, ids, *_ = env
    assert client.get(f"/api/editor/{ids['.pdf']}/analysis").status_code == 422
    assert client.get("/api/editor/999/analysis").status_code == 404


def test_preview_counts_a_word_everywhere_with_contexts(env):
    client, ids, *_ = env
    res = client.post(f"/api/editor/{ids['.epub']}/preview", json={"old": "rnilitaire"}).json()
    assert res["count"] == 2 and res["contexts"][0]["word"] == "rnilitaire"
    # the attribute value (class="rnilitaire") and the <title> are not text of the book
    assert client.post(f"/api/editor/{ids['.epub']}/preview", json={"old": "inconnu"}).json()["count"] == 0


def test_replace_everywhere_needs_the_confirmed_count(env):
    client, ids, *_ = env
    url = f"/api/editor/{ids['.epub']}/replace-all"
    assert client.post(url, json={"old": "rnilitaire", "new": "militaire", "expected": 5}).status_code == 409
    res = client.post(url, json={"old": "rnilitaire", "new": "militaire", "expected": 2}).json()
    item = next(i for i in res["items"] if i["word"] == "rnilitaire")
    assert item["status"] == "fixed" and item["replaced_by"] == "militaire" and res["dirty"]
    assert res["progress"]["fixed"] == 1


def test_saving_writes_a_new_book_registers_it_and_hides_the_original(env):
    client, ids, source, data, library = env
    book = ids[".epub"]
    original = source.read_bytes()
    client.post(f"/api/editor/{book}/replace-all", json={"old": "rnilitaire", "new": "militaire"})
    client.post(f"/api/editor/{book}/replace-all", json={"old": "l '", "new": "l’"})
    client.post(f"/api/editor/{book}/replace-all", json={"old": "Ie", "new": "le"})
    res = client.post(f"/api/editor/{book}/save").json()
    out = Path(res["path"])

    assert source.read_bytes() == original  # the original is never modified
    assert out.is_file() and out.parent == library / "_EPUB-corriges" / "Frank Herbert" / "Dune"
    assert out.name == "Dune (corrigé).epub"
    text = "".join(raw for _, raw in epubspell.read_documents(out))
    assert "Le militaire attendait" in text and "l’homme" in text and "<title>rnilitaire</title>" in text
    assert 'class="rnilitaire">Le</span>' in text  # attribute untouched, capital kept at the start of the sentence
    assert "<i>regardait</i>" in text and "<b>foule</b>" in text

    man = sqlite3.connect(data / "manifest.db")
    assert man.execute("SELECT status FROM classification WHERE path = ?", (str(out),)).fetchone() == ("accepted",)
    assert man.execute("SELECT category FROM classification WHERE path = ?", (str(out),)).fetchone()[0] == (
        "Romans/Science-fiction"
    )
    assert man.execute("SELECT 1 FROM files WHERE path = ? AND status = 'copied'", (str(out),)).fetchone()
    assert man.execute("SELECT 1 FROM hidden_files WHERE sha1 = ?", (sha1(source),)).fetchone()  # reversible

    lib = sqlite3.connect(data / "library.db")
    paths = [r[0] for r in lib.execute("SELECT path FROM files WHERE ext = '.epub'")]
    assert paths == [str(out)]  # only the corrected one is shown, in the same work
    assert lib.execute("SELECT count(*) FROM works").fetchone()[0] == 2
    build_db.build(data)
    rebuilt = sqlite3.connect(data / "library.db")
    assert [r[0] for r in rebuilt.execute("SELECT path FROM files WHERE ext = '.epub'")] == [str(out)]

    side = json.loads(next((data / "editor" / "books").glob("*.json")).read_text())
    assert [c["op"] for c in side["corrections"]] == ["word"] * 3 and side["output"]["path"] == str(out)
    assert side["source"]["sha1"] == sha1(source)


def test_the_corrected_book_can_be_edited_again_from_the_original(env):
    client, ids, source, _, _ = env
    client.post(f"/api/editor/{ids['.epub']}/replace-all", json={"old": "rnilitaire", "new": "militaire"})
    first = client.post(f"/api/editor/{ids['.epub']}/save").json()
    again = client.get(f"/api/editor/{first['file_id']}/analysis").json()
    assert again["corrections"][0]["new"] == "militaire" and not again["dirty"]
    assert "rnilitaire" in {i["word"] for i in again["items"]}  # suspects always refer to the original text
    client.post(f"/api/editor/{first['file_id']}/replace-all", json={"old": "zorglub", "new": "zèbre"})
    second = client.post(f"/api/editor/{first['file_id']}/save").json()
    assert second["path"] == first["path"] and second["file_id"] == first["file_id"]
    text = "".join(raw for _, raw in epubspell.read_documents(Path(second["path"])))
    assert "militaire" in text and "zèbre" in text
    assert len(list((Path(first["path"]).parent).glob("*.epub"))) == 1 and source.is_file()


def test_one_occurrence_a_paragraph_and_undo(env):
    client, ids, *_ = env
    book = ids[".epub"]
    items = {i["word"]: i for i in client.get(f"/api/editor/{book}/analysis").json()["items"]}
    d, p, start, end = items["rnilitaire"]["occurrences"][0]
    ctx = client.get(f"/api/editor/{book}/context", params={"d": d, "p": p}).json()
    assert ctx["original"].startswith("Le rnilitaire attendait")
    bad = {"d": d, "p": p, "start": start, "end": end, "old": "rnilitaires", "new": "militaire"}
    assert client.post(f"/api/editor/{book}/replace-one", json=bad).status_code == 409
    res = client.post(f"/api/editor/{book}/replace-one", json={**bad, "old": "rnilitaire"}).json()
    row = next(i for i in res["items"] if i["word"] == "rnilitaire")
    assert row["status"] == "partial" and row["done"] == 1  # the second occurrence is still to review
    d2, p2, *_ = items["rnilitaire"]["occurrences"][1]
    text = client.get(f"/api/editor/{book}/context", params={"d": d2, "p": p2}).json()["original"]
    res = client.post(
        f"/api/editor/{book}/paragraph", json={"d": d2, "p": p2, "text": text.replace("rnili", "mili")}
    ).json()
    assert next(i for i in res["items"] if i["word"] == "rnilitaire")["status"] == "fixed"
    current = client.get(f"/api/editor/{book}/context", params={"d": d2, "p": p2}).json()
    assert "militaire" in current["current"] and "rnilitaire" in current["original"]
    res = client.delete(f"/api/editor/{book}/corrections/0").json()
    assert next(i for i in res["items"] if i["word"] == "rnilitaire")["status"] == "partial"
    res = client.post(
        f"/api/editor/{book}/paragraph", json={"d": d2, "p": p2, "text": text}
    ).json()  # back to the original
    assert res["corrections"] == []


def test_keeping_a_word_adds_it_to_the_user_dictionary_for_every_book(env):
    client, ids, _, data, _ = env
    book = ids[".epub"]
    res = client.post(f"/api/editor/{book}/keep", json={"word": "Zorglub"}).json()
    assert next(i for i in res["items"] if i["word"] == "zorglub")["status"] == "kept"
    assert res["progress"]["kept"] == 1
    assert json.loads((data / "editor" / "dictionary.json").read_text())["words"] == ["zorglub"]
    res = client.post(f"/api/editor/{book}/unkeep", json={"word": "zorglub"}).json()
    assert res["progress"]["kept"] == 0


def test_nothing_to_save_and_unsafe_names_stay_inside_the_corrected_tree(env, tmp_path: Path):
    client, ids, _, data, library = env
    book = ids[".epub"]
    assert client.post(f"/api/editor/{book}/save").status_code == 422
    lib = sqlite3.connect(data / "library.db")
    lib.execute(
        "UPDATE works SET author = '../../evil', title = '/etc/passwd:*' WHERE id = (SELECT work_id FROM files WHERE id = ?)",
        (book,),
    )
    lib.commit()
    client.post(f"/api/editor/{book}/replace-all", json={"old": "rnilitaire", "new": "militaire"})
    out = Path(client.post(f"/api/editor/{book}/save").json()["path"]).resolve()
    assert (library / "_EPUB-corriges").resolve() in out.parents
    assert not (tmp_path / "evil").exists()
    assert sorted(p.name for p in data.iterdir()) == [
        "editor",
        "library.db",
        "manifest.db",
    ]  # nothing else in the data dir


def test_the_editor_page_is_served(env):
    client, *_ = env
    assert client.get("/editer").status_code == 200
