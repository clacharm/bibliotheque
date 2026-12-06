import sqlite3
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from biblio import build_db
from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
from biblio.web import app as webapp
from biblio.web.import_api import sha1_of

STRUCTURE = """library_root = "/unused"
unsorted = "_A-classer"
[[rule]]
ext = [".epub"]
category = "Romans/_Genre-a-definir"
"""


def make_epub(path: Path, title: str, author: str, extra: bytes = b"") -> None:
    opf = (
        '<package xmlns="http://www.idpf.org/2007/opf"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f"<dc:title>{title}</dc:title><dc:creator>{author}</dc:creator></metadata></package>"
    )
    container = (
        '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
        '<rootfile full-path="content.opf"/></rootfiles></container>'
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("META-INF/container.xml", container)
        zf.writestr("content.opf", opf)
        zf.writestr("extra", extra)


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    data, inbox, library = tmp_path / "data", tmp_path / "Nouveautes", tmp_path / "Bibliotheque"
    data.mkdir()
    inbox.mkdir()
    (tmp_path / "structure.toml").write_text(STRUCTURE)
    for var, val in {
        "BIBLIO_DATA": data, "BIBLIO_INBOX": inbox, "BIBLIO_LIBRARY": library,
        "BIBLIO_STRUCTURE": tmp_path / "structure.toml",
    }.items():  # fmt: skip
        monkeypatch.setenv(var, str(val))

    # Library already holds Dune (epub) by Frank Herbert, in Science-fiction.
    existing = tmp_path / "old" / "Dune.epub"
    existing.parent.mkdir()
    make_epub(existing, "Dune", "Frank Herbert")
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA)
    m.execute(
        "INSERT INTO files(path, name, ext, size, sha1, dest, status) "
        "VALUES (?, 'Dune.epub', '.epub', ?, ?, ?, 'copied')",
        (str(existing), existing.stat().st_size, sha1_of(existing), str(existing)),
    )
    m.execute(
        "INSERT INTO classification(path, category, author, title, source) VALUES (?, 'Romans/Science-fiction', "
        "'Frank Herbert', 'Dune', 'rule')",
        (str(existing),),
    )
    m.commit()
    build_db.build(data)
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    return TestClient(webapp.app), inbox, library, data, existing


def verdicts(client) -> dict[str, str]:
    items = client.post("/api/import/scan").json()["items"]
    return {i["name"]: i["verdict"] for i in items}


def test_scan_classifies_exact_new_format_possible_and_new(env):
    client, inbox, _, _, existing = env
    (inbox / "copy.epub").write_bytes(existing.read_bytes())  # identical -> exact
    (inbox / "Dune.pdf").write_bytes(b"%PDF-1.4 dune" * 5000)  # same title, other format
    make_epub(inbox / "Dune (2e ed).epub", "Dune", "Frank Herbert", b"another edition")  # same format, other file
    make_epub(inbox / "Neuromancer.epub", "Neuromancer", "William Gibson")

    got = verdicts(client)
    assert got == {
        "copy.epub": "exact",
        "Dune.pdf": "new_format",
        "Dune (2e ed).epub": "possible",
        "Neuromancer.epub": "new",
    }


def test_scan_suggests_category_of_existing_work(env):
    client, inbox, *_ = env
    (inbox / "Dune.pdf").write_bytes(b"%PDF dune" * 4000)
    item = client.post("/api/import/scan").json()["items"][0]
    assert item["category"] == "Romans/Science-fiction"


def test_commit_copies_registers_and_sends_the_original_to_the_trash(env, trash):
    client, inbox, library, data, _ = env
    make_epub(inbox / "Neuromancer.epub", "Neuromancer", "William Gibson")
    item = client.post("/api/import/scan").json()["items"][0]

    res = client.post(
        "/api/import/commit",
        json={
            "items": [
                {**{k: item[k] for k in ("path", "sha1", "title", "author")}, "category": "Romans/Science-fiction"}
            ]
        },
    ).json()
    assert res["counts"] == {"imported": 1}

    assert (library / "Romans/Science-fiction/William Gibson/Neuromancer.epub").is_file()
    assert not (inbox / "Neuromancer.epub").exists()
    assert (trash / "Neuromancer.epub").is_file() and not (
        inbox / "Neuromancer.epub"
    ).exists()  # the original goes to the trash
    assert client.get("/api/search", params={"q": "neuromancer"}).json()["total"] == 1
    lib = sqlite3.connect(data / "library.db")
    assert lib.execute("SELECT count(*) FROM work_authors WHERE name = 'William Gibson'").fetchone()[0] == 1  # on the author's page at once
    lib.close()

    build_db.build(data)  # survives a rebuild: manifest is the source of truth
    assert client.get("/api/search", params={"q": "neuromancer"}).json()["total"] == 1
    assert verdicts(client) == {}  # parked files are not scanned again


def test_commit_new_format_lands_next_to_existing_work(env):
    client, inbox, library, *_ = env
    (inbox / "Dune.pdf").write_bytes(b"%PDF dune" * 4000)
    item = client.post("/api/import/scan").json()["items"][0]
    body = {k: item[k] for k in ("path", "sha1", "title", "author")}
    attach = {"attach_to": item["matches"][0]["id"], "category": "Informatique/Divers"}
    res = client.post("/api/import/commit", json={"items": [{**body, **attach}]}).json()
    assert res["results"][0]["category"] == "Romans/Science-fiction"  # category of the existing work wins
    work = client.get("/api/search", params={"q": "dune"}).json()["items"][0]
    assert sorted(f["ext"] for f in work["files"]) == [".epub", ".pdf"]


def test_commit_rejects_files_outside_inbox_and_bad_categories(env):
    client, inbox, _, _, existing = env
    base = {"sha1": "x", "title": "T", "author": None}
    out = client.post(
        "/api/import/commit", json={"items": [{**base, "path": str(existing), "category": "Romans"}]}
    ).json()
    assert out["results"][0]["status"] == "error"
    (inbox / "a.pdf").write_bytes(b"x" * 10)
    out = client.post(
        "/api/import/commit", json={"items": [{**base, "path": str(inbox / "a.pdf"), "category": "../x"}]}
    ).json()
    assert out["results"][0]["status"] == "error"
    assert (inbox / "a.pdf").exists()


def test_the_inbox_is_the_folder_next_to_the_library_when_there_is_one(env, monkeypatch, tmp_path):
    from biblio.web.import_api import inbox_dir

    _, _, library, data, _ = env
    monkeypatch.delenv("BIBLIO_INBOX")
    assert str(inbox_dir()) == "/Volumes/Extreme SSD/Nouveautes"  # nothing set up: the old default
    (library.parent / "A_importer").mkdir()
    assert inbox_dir() == library.parent / "A_importer"
    (data / "local.toml").write_text(f'inbox = "{tmp_path / "ailleurs"}"\n', encoding="utf-8")
    assert inbox_dir() == tmp_path / "ailleurs"  # a choice made on this machine wins


def test_backfill_gives_the_author_page_the_books_registered_without_persons(env):
    _, _, _, data, _ = env
    lib = sqlite3.connect(data / "library.db")
    lib.execute("DELETE FROM work_authors")  # what the import used to leave
    lib.commit()
    assert build_db.backfill_work_authors(lib) >= 1
    assert lib.execute("SELECT count(*) FROM work_authors WHERE name = 'Frank Herbert'").fetchone()[0] == 1
    assert build_db.backfill_work_authors(lib) == 0
