import sqlite3
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from biblio import build_db, devices
from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
from biblio.web import app as webapp


@pytest.fixture
def volumes(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "Volumes"
    kobo = root / "KOBOeReader"
    (kobo / ".kobo").mkdir(parents=True)
    (kobo / ".kobo" / "version").write_text("N514123456789,3.19.5761,3.19.5761,3.19.5761,3.19.5761,0000")
    (root / "Extreme SSD").mkdir()  # an ordinary disk is not a reader
    monkeypatch.setenv("BIBLIO_VOLUMES", str(root))
    return root


def test_only_volumes_with_a_kobo_folder_are_detected_and_named_by_model(volumes: Path):
    found = devices.detect_kobos()
    assert [(d.id, d.label) for d in found] == [("kobo:KOBOeReader", "Kobo Aura …6789")]
    (volumes / "KOBOeReader" / ".kobo" / "version").write_text("N613000000001234,x")
    assert devices.detect_kobos()[0].label == "Kobo Glo …1234"


def test_filenames_are_safe_and_readable():
    assert devices.device_filename('Dune: "Part/1"', "Frank Herbert", ".epub") == "Frank Herbert - Dune- -Part-1-.epub"
    assert devices.device_filename("Manuel", None, ".pdf", "03a") == "Manuel - 03a.pdf"
    assert (
        devices.device_filename("x" * 400, None, ".epub").endswith(".epub")
        and len(devices.device_filename("x" * 400, None, ".epub")) < 160
    )


def test_send_to_kobo_copies_skips_duplicates_and_refuses_unsupported_formats(volumes: Path, tmp_path: Path):
    book, doc, gone = tmp_path / "a.epub", tmp_path / "b.docx", tmp_path / "unplugged.epub"
    book.write_bytes(b"epub" * 100)
    doc.write_bytes(b"doc")
    device = devices.detect_kobos()[0]
    files = [(1, book, "Auteur - A.epub"), (2, doc, "B.docx"), (3, gone, "C.epub")]
    first = devices.send_to_kobo(device, files)
    assert [r["status"] for r in first] == ["sent", "error", "error"]
    assert (volumes / "KOBOeReader" / "Livres" / "Auteur - A.epub").read_bytes() == b"epub" * 100
    assert "disque externe" in first[2]["detail"] and "non lu" in first[1]["detail"]
    assert devices.send_to_kobo(device, files[:1])[0]["status"] == "skipped"  # same file twice: not copied again
    assert not list((volumes / "KOBOeReader" / "Livres").glob(".*.partial"))  # no half-copied file left behind


def test_send_to_remarkable_uploads_pdf_and_epub_only(tmp_path: Path):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url), b'filename="Livre.pdf"' in request.content))
        return httpx.Response(200)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    pdf, cbz = tmp_path / "x.pdf", tmp_path / "x.cbz"
    pdf.write_bytes(b"%PDF fake")
    cbz.write_bytes(b"zip")
    res = devices.send_to_remarkable([(1, pdf, "Livre.pdf"), (2, cbz, "BD.cbz")], client)
    assert [r["status"] for r in res] == ["sent", "error"] and "EPUB et PDF" in res[1]["detail"]
    assert seen == [("POST", "http://10.11.99.1/upload", True)]


def test_unplugged_tablet_is_simply_not_listed():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    assert devices.detect_remarkable(httpx.Client(transport=httpx.MockTransport(refuse))) is None
    assert (
        devices.detect_remarkable(httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200)))).kind
        == "remarkable"
    )


def test_api_sends_a_library_book_to_the_detected_kobo(volumes: Path, tmp_path: Path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "structure.toml").write_text('library_root = "/x"\nunsorted = "_A-classer"\n')
    monkeypatch.setenv("BIBLIO_DATA", str(data))
    monkeypatch.setenv("BIBLIO_STRUCTURE", str(tmp_path / "structure.toml"))
    book = tmp_path / "Dune.epub"
    book.write_bytes(b"x" * 2000)
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA)
    m.execute(
        "INSERT INTO files(path, name, ext, size, sha1, dest, status)"
        " VALUES ('/o/d.epub', 'Dune.epub', '.epub', 9, ?, ?, 'copied')",
        ("a" * 40, str(book)),
    )
    m.execute(
        "INSERT INTO classification(path, category, author, title, source)"
        " VALUES ('/o/d.epub', 'Romans/SF', 'Frank Herbert', 'Dune', 'rule')"
    )
    m.commit()
    build_db.build(data)
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    client = TestClient(webapp.app)

    assert [d["label"] for d in client.get("/api/devices").json()["devices"] if d["kind"] == "kobo"] == [
        "Kobo Aura …6789"
    ]
    res = client.post("/api/send", json={"device_id": "kobo:KOBOeReader", "file_ids": [1]}).json()
    assert res["counts"] == {"sent": 1}
    assert (volumes / "KOBOeReader" / "Livres" / "Frank Herbert - Dune.epub").exists()
    assert (
        client.post("/api/send", json={"device_id": "kobo:Autre", "file_ids": [1]}).status_code == 404
    )  # never a free path


@pytest.fixture
def shelf(tmp_path: Path, monkeypatch):
    """A library of five books, and the ids of their works."""
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "structure.toml").write_text('library_root = "/x"\nunsorted = "_A-classer"\n')
    monkeypatch.setenv("BIBLIO_DATA", str(data))
    monkeypatch.setenv("BIBLIO_STRUCTURE", str(tmp_path / "structure.toml"))
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA)
    books = [  # (title, files)
        ("Dune", [".epub", ".pdf"]),
        ("Vieux roman", [".mobi"]),
        ("Scan", [".djvu"]),
        ("Bande dessinee", [".cbz"]),
        ("Autre", [".azw3"]),
    ]
    n = 0
    for title, exts in books:
        for ext in exts:
            n += 1
            src = tmp_path / f"{title}{ext}"
            src.write_bytes(b"x" * 2000)
            m.execute(
                "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES (?, ?, ?, 9, ?, ?, 'copied')",
                (f"/o/{n}{ext}", src.name, ext, f"{n:040d}", str(src)),
            )
            m.execute(
                "INSERT INTO classification(path, category, author, title, source) VALUES (?, 'Romans', 'Auteur', ?, 'rule')",
                (f"/o/{n}{ext}", title),
            )
    m.commit()
    build_db.build(data)
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    lib = sqlite3.connect(data / "library.db")
    return TestClient(webapp.app), {r[0]: r[1] for r in lib.execute("SELECT title, id FROM works")}


def test_send_works_picks_the_best_format_for_a_kobo(volumes: Path, shelf):
    client, works = shelf
    ids = [works["Dune"], works["Vieux roman"], works["Bande dessinee"], works["Scan"], 9999]
    res = client.post("/api/send/works", json={"device_id": "kobo:KOBOeReader", "work_ids": ids}).json()
    by_title = {r["title"]: r for r in res["results"]}
    assert by_title["Dune"]["status"] == "sent" and (volumes / "KOBOeReader" / "Livres" / "Auteur - Dune.epub").exists()
    assert not (volumes / "KOBOeReader" / "Livres" / "Auteur - Dune.pdf").exists()  # one format per book
    assert (volumes / "KOBOeReader" / "Livres" / "Auteur - Vieux roman.mobi").exists()  # the Kobo reads MOBI as is
    assert by_title["Bande dessinee"]["status"] == "sent"
    assert (
        by_title["Scan"]["status"] == "error" and "disque" not in by_title["Scan"]["detail"]
    )  # DJVU: no djvulibre here
    assert by_title[""]["detail"] == "Livre inconnu"


def test_send_works_converts_what_the_device_cannot_read(volumes: Path, shelf, monkeypatch):
    client, works = shelf
    seen = {}

    def fake_epub(source: Path, title: str, target: Path) -> Path:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"epub from mobi")
        return target

    def fake_pdf(source: Path, target: Path) -> Path:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"%PDF from djvu")
        return target

    def fake_send(files, client=None):
        seen.update({name: (src.suffix, src.read_bytes()[:4]) for _, src, name in files})
        return [
            {"file_id": fid, "name": name, "status": "sent", "detail": "Envoyé à la tablette"} for fid, _, name in files
        ]

    monkeypatch.setattr("biblio.convert.to_epub", fake_epub)
    monkeypatch.setattr("biblio.convert.djvu_to_pdf", fake_pdf)
    monkeypatch.setattr(devices, "send_to_remarkable", fake_send)
    tablet = devices.Device("remarkable", "remarkable", "reMarkable Paper Pro", [".epub", ".pdf"])
    monkeypatch.setattr(devices, "device_by_id", lambda _id, client=None: tablet)
    ids = [works["Vieux roman"], works["Scan"], works["Bande dessinee"], works["Dune"]]
    res = client.post("/api/send/works", json={"device_id": "remarkable", "work_ids": ids}).json()
    by_title = {r["title"]: r for r in res["results"]}
    assert seen["Auteur - Vieux roman.epub"] == (".epub", b"epub")  # MOBI -> EPUB
    assert seen["Auteur - Scan.pdf"] == (".pdf", b"%PDF")  # DJVU -> PDF
    assert seen["Auteur - Dune.epub"][0] == ".epub"
    assert "converti en EPUB" in by_title["Vieux roman"]["detail"]
    assert by_title["Bande dessinee"]["status"] == "unsupported"  # no CBZ conversion
    assert res["counts"] == {"sent": 3, "unsupported": 1}


def test_send_works_refuses_an_unknown_device(shelf):
    client, works = shelf
    res = client.post("/api/send/works", json={"device_id": "kobo:Nope", "work_ids": [works["Dune"]]})
    assert res.status_code == 404


def test_send_page_and_tray_button_are_served(shelf):
    client, _ = shelf
    assert "Envoyer vers une liseuse" in client.get("/envoyer").text
    assert "/envoyer" in client.get("/static/app.js").text  # the selection tray links to it
