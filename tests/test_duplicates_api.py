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
    rows = [  # two copies of the same epub (different content), one single book, one exact duplicate source
        ("/s/a/Dune.epub", "Dune.epub", ".epub", 1000, "a" * 40, "copied", None),
        ("/s/b/Dune.epub", "Dune.epub", ".epub", 1100, "b" * 40, "copied", None),
        ("/s/a/Emma.epub", "Emma.epub", ".epub", 900, "c" * 40, "copied", None),
        ("/old/Emma.epub", "Emma.epub", ".epub", 900, "c" * 40, "duplicate", "/s/a/Emma.epub"),
    ]
    for p, n, ext, size, sha1, status, dup in rows:
        m.execute(
            "INSERT INTO files(path, name, ext, size, sha1, dest, status, dup_of) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (p, n, ext, size, sha1, p, status, dup),
        )
    m.commit()
    build_db.build(data)
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    return TestClient(webapp.app), data


def test_two_files_of_one_book_in_one_format_form_a_group(env):
    client, _ = env
    res = client.get("/api/duplicates/similar").json()
    assert res["total"] == 1
    sizes = sorted(i["size"] for i in res["groups"][0]["items"])
    assert sizes == [1000, 1100]


def test_hiding_removes_the_file_now_and_after_a_rebuild(env):
    client, data = env
    group = client.get("/api/duplicates/similar").json()["groups"][0]
    assert client.post("/api/duplicates/hide", json={"file_id": group["items"][1]["file_id"]}).status_code == 200
    assert client.get("/api/duplicates/similar").json()["total"] == 0
    build_db.build(data)
    lib = sqlite3.connect(data / "library.db")
    assert lib.execute("SELECT count(*) FROM files").fetchone()[0] == 2  # the hidden file stays out


def test_distinct_books_are_not_proposed_again(env):
    client, data = env
    group = client.get("/api/duplicates/similar").json()["groups"][0]
    client.post("/api/duplicates/distinct", json={"base_key": group["base_key"]})
    build_db.build(data)
    assert client.get("/api/duplicates/similar").json()["total"] == 0


def test_summary_counts_identical_copies(env):
    client, _ = env
    exact = client.get("/api/duplicates/summary").json()["exact"]
    assert exact["files"] == 1 and exact["unique"] == 1 and exact["folders"][0]["folder"] == "/old"


def make_epub(path: Path, text: bytes, opf: bytes, cover: bool = False) -> None:
    import zipfile

    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("OEBPS/content.opf", opf)
        z.writestr("OEBPS/ch1.xhtml", text)
        if cover:
            z.writestr("OEBPS/cover.jpg", b"JPEG")


def test_auto_resolution_keeps_one_of_identical_texts_and_leaves_real_editions_alone(tmp_path: Path, monkeypatch):
    import sqlite3

    from biblio import build_db
    from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
    from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
    from biblio.web import app as webapp

    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "structure.toml").write_text('library_root = "/x"\nunsorted = "_A-classer"\n')
    monkeypatch.setenv("BIBLIO_DATA", str(data))
    monkeypatch.setenv("BIBLIO_STRUCTURE", str(tmp_path / "structure.toml"))
    books = [
        ("Dune.epub", b"<p>the quick brown fox jumps over the lazy dog again and again</p>", b"<opf>short</opf>", True),
        (
            "Dune1.epub",
            b"<p>the quick brown fox jumps over the lazy dog again and again</p>",
            b"<opf>a much longer metadata block</opf>",
            True,
        ),
        ("Emma.epub", b"<p>call me emma said the lady of the house on the first evening</p>", b"<opf/>", False),
        (
            "Emma2.epub",
            b"<p>a completely different translation with other words from start to end</p>",
            b"<opf/>",
            False,
        ),
    ]
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA)
    for i, (name, text, opf, cover) in enumerate(books):
        f = tmp_path / name
        make_epub(f, text, opf, cover)
        m.execute(
            "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES (?, ?, '.epub', ?, ?, ?, 'copied')",
            (f"/o/{name}", name, f.stat().st_size, f"{i:040d}", str(f)),
        )
        author = "Frank Herbert" if name.startswith("Dune") else "Jane Austen"
        title = "Dune" if name.startswith("Dune") else "Emma"
        m.execute(
            "INSERT INTO classification(path, category, author, title, source, status) VALUES (?, 'Romans/Classiques', ?, ?, 'rule', 'accepted')",
            (f"/o/{name}", author, title),
        )
    m.commit()
    build_db.build(data)
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    client = TestClient(webapp.app)

    preview = client.get("/api/duplicates/auto/preview").json()
    assert preview["groups"] == 1 and preview["copies"] == 1  # Emma's two editions differ: not automatic
    g = preview["items"][0]
    assert g["title"] == "Dune" and g["keep"]["path"].endswith(
        "/Dune.epub"
    )  # same text and cover: the clean name wins over "Dune1"
    assert g["copies"][0]["path"].endswith("Dune1.epub")

    done = client.post("/api/duplicates/auto/apply", json={"base_keys": [g["base_key"]]}).json()
    assert done == {"groups": 1, "set_aside": 1}
    assert len(client.get("/api/search", params={"q": "Dune"}).json()["items"]) == 1
    assert client.get("/api/duplicates/auto/preview").json()["groups"] == 0
    assert len(client.get("/api/search", params={"q": "Emma"}).json()["items"]) == 2


def test_review_gives_the_next_group_with_the_proposed_original_first(env):
    client, _ = env
    first = client.get("/api/duplicates/review").json()
    assert not first["done"] and 2 <= len(first["items"]) <= 4 and first["remaining"] >= 1
    assert {"file_id", "title", "author", "size", "path", "ext"} <= set(first["items"][0])
    skipped = client.get("/api/duplicates/review", params={"exclude": [first["gid"]]}).json()
    assert skipped.get("gid") != first["gid"]


def test_decisions_are_applied_together_at_the_end(env):
    client, _ = env
    group = client.get("/api/duplicates/review").json()
    ids = [i["file_id"] for i in group["items"]]
    body = {
        "decisions": [{"action": "original", "base_key": group["base_key"], "keep_file_id": ids[0], "file_ids": ids}]
    }
    assert client.get("/api/duplicates/review").json()["items"]  # nothing happened yet
    assert client.post("/api/duplicates/apply_decisions", json=body).json() == {
        "set_aside": 1,
        "different": 0,
        "skipped": 0,
    }
    assert client.get("/api/duplicates/review").json()["done"]
    bad = {"decisions": [{"action": "original", "base_key": "x", "keep_file_id": 999, "file_ids": ids}]}
    assert client.post("/api/duplicates/apply_decisions", json=bad).json()["skipped"] == 1


def test_review_accepts_a_long_exclude_list_by_post(env):
    client, _ = env
    first = client.get("/api/duplicates/review").json()
    many = ["x" * 200 + str(i) for i in range(300)]  # far more than a URL could carry
    assert client.post("/api/duplicates/review", json={"exclude": many}).json()["gid"] == first["gid"]
    assert client.post("/api/duplicates/review", json={"exclude": [first["gid"]]}).json()["done"]
