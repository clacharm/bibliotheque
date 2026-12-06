import os
import sqlite3
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from biblio import build_db
from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
from biblio.web import app as webapp
from tests.test_covers import png


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "structure.toml").write_text('library_root = "/x"\nunsorted = "_A-classer"\n')
    monkeypatch.setenv("BIBLIO_DATA", str(data))
    monkeypatch.setenv("BIBLIO_STRUCTURE", str(tmp_path / "structure.toml"))
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    cbz = tmp_path / "T01.cbz"
    with zipfile.ZipFile(cbz, "w") as zf:
        for name, shade in (
            ("p10.png", (10, 200, 10)),
            ("p2.png", (200, 10, 10)),
            ("p1.png", (240, 240, 60)),
            ("n.txt", None),
        ):
            zf.writestr(name, png(shade) if shade else b"text")
    gone = tmp_path / "unplugged" / "b.epub"  # a book on a disk that is not mounted
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA)
    for i, (p, ext) in enumerate(((pdf, ".pdf"), (cbz, ".cbz"), (gone, ".epub"))):
        m.execute(
            "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES (?, ?, ?, 9, ?, ?, 'copied')",
            (str(p), p.name, ext, f"{i:040d}", str(p)),
        )
    m.commit()
    build_db.build(data)
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    ids = {r[1]: r[0] for r in sqlite3.connect(data / "library.db").execute("SELECT id, ext FROM files")}
    return TestClient(webapp.app), ids


def test_file_is_served_inline_with_its_media_type(env):
    client, ids = env
    res = client.get(f"/api/file/{ids['.pdf']}")
    assert res.status_code == 200 and res.headers["content-type"] == "application/pdf"
    assert res.headers["content-disposition"] == "inline" and res.content.startswith(b"%PDF")


def test_unknown_file_and_unplugged_disk_give_clear_errors(env):
    client, ids = env
    assert client.get("/api/file/999").status_code == 404
    res = client.get(f"/api/file/{ids['.epub']}")
    assert res.status_code == 503 and "disque" in res.json()["detail"]


def test_comic_pages_are_listed_in_reading_order_and_served_one_by_one(env):
    client, ids = env
    cid = ids[".cbz"]
    assert client.get(f"/api/comic/{cid}/pages").json() == {"count": 3}  # the .txt is not a page
    first = client.get(f"/api/comic/{cid}/page/0")
    assert first.status_code == 200 and first.headers["content-type"] == "image/png"
    assert first.content == client.get(f"/api/comic/{cid}/page/0").content  # p1 comes first: natural order
    assert client.get(f"/api/comic/{cid}/page/3").status_code == 404
    assert client.get(f"/api/comic/{ids['.pdf']}/pages").status_code == 422  # not a comic


def test_file_info_carries_the_title_for_the_reader_header(env):
    client, ids = env
    info = client.get(f"/api/file/{ids['.pdf']}/info").json()
    assert info["ext"] == ".pdf" and info["title"] == "a"


@pytest.mark.parametrize(
    ("platform", "expected"),
    [("darwin", ["open", "-R", "{path}"]), ("linux", ["xdg-open", "{parent}"]), ("win32", ["explorer", "/select,{path}"])],
)
def test_the_place_of_a_file_is_shown_in_the_file_manager(env, monkeypatch, platform, expected):
    client, data = env[0], Path(os.environ["BIBLIO_DATA"])
    from biblio.web import app as webapp

    ran = []
    monkeypatch.setattr(webapp.subprocess, "run", lambda cmd, **kw: ran.append(cmd))
    monkeypatch.setattr(webapp.sys, "platform", platform)
    path = sqlite3.connect(data / "library.db").execute("SELECT id, path FROM files WHERE ext = '.pdf'").fetchone()
    res = client.post(f"/api/reveal/{path[0]}").json()
    wanted = [e.format(path=path[1], parent=str(Path(path[1]).parent)) for e in expected]
    assert ran == [wanted] and res["file"] is True


def test_a_missing_file_opens_its_folder_and_an_absent_disk_is_explained(env, monkeypatch, tmp_path):
    client, data = env[0], Path(os.environ["BIBLIO_DATA"])
    from biblio.web import app as webapp

    ran = []
    monkeypatch.setattr(webapp.subprocess, "run", lambda cmd, **kw: ran.append(cmd))
    monkeypatch.setattr(webapp.sys, "platform", "darwin")
    db = sqlite3.connect(data / "library.db")
    pdf_id, pdf_path = db.execute("SELECT id, path FROM files WHERE ext = '.pdf'").fetchone()
    Path(pdf_path).unlink()  # gone, but its folder is still there
    res = client.post(f"/api/reveal/{pdf_id}").json()
    assert res["file"] is False and ran == [["open", str(Path(pdf_path).parent)]]
    gone_id = db.execute("SELECT id FROM files WHERE ext = '.epub'").fetchone()[0]  # on a disk that is not mounted
    miss = client.post(f"/api/reveal/{gone_id}")
    assert miss.status_code == 404 and "Dossier introuvable" in miss.json()["detail"]
    assert client.post("/api/reveal/99999").status_code == 404


def test_the_reading_position_survives_a_rebuild_that_renumbers_the_files(env, monkeypatch):
    client, ids = env
    data = Path(os.environ["BIBLIO_DATA"])
    pdf = ids[".pdf"]
    assert client.get(f"/api/reading/{pdf}").json() == {"position": None}
    assert client.put(f"/api/reading/{pdf}", json={"position": "epubcfi(/6/14!/4/2/1:0)"}).status_code == 200
    db = sqlite3.connect(data / "library.db")
    db.execute("UPDATE files SET id = id + 100")  # what a rebuild of library.db may do to the numbers
    db.commit()
    assert client.get(f"/api/reading/{pdf + 100}").json() == {"position": "epubcfi(/6/14!/4/2/1:0)"}
    assert client.get("/api/reading/99999").status_code == 404


def test_a_moved_book_keeps_its_place_through_its_fingerprint(env):
    client, ids = env
    data = Path(os.environ["BIBLIO_DATA"])
    client.put(f"/api/reading/{ids['.cbz']}", json={"position": "12"})
    db = sqlite3.connect(data / "library.db")
    db.execute("UPDATE files SET path = '/elsewhere/T01.cbz' WHERE id = ?", (ids[".cbz"],))
    db.commit()
    assert client.get(f"/api/reading/{ids['.cbz']}").json() == {"position": "12"}


def test_the_reading_position_is_saved_in_read_only_mode(env, monkeypatch):
    client, ids = env
    monkeypatch.setenv("BIBLIO_READONLY", "1")
    assert client.put(f"/api/reading/{ids['.pdf']}", json={"position": "3"}).status_code == 200
