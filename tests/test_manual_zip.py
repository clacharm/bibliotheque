"""A manual kept as one `.manuel.zip` (several PDF sections + manifest.json) is one book everywhere in the app."""

import hashlib
import io
import sqlite3
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pdfbundle import pack
from PIL import Image
from pypdf import PdfReader

from biblio import build_db, convert, covers, devices, filenames, manual_zip, opds_server, organize, scan
from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
from biblio.copy_books import unique_dest
from biblio.web import app as webapp
from biblio.web import opds_app
from biblio.web.import_auto_api import unpack_archives

ATOM = "{http://www.w3.org/2005/Atom}"
TOKEN = "secret-token-123"
SECTIONS = [
    ("GI.pdf", "Généralités", (200, 30, 30), 2),
    ("EM.pdf", "Moteur", (30, 200, 30), 1),
    ("BR.pdf", "Freins", (30, 30, 200), 3),
]


def pdf(path: Path, color: tuple[int, int, int], pages: int = 1) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    images = [Image.new("RGB", (300, 420), color) for _ in range(pages)]
    for i, img in enumerate(images):  # not a uniform page: a cover is refused when blank
        img.paste((255, 255, 255), (40, 40 + 10 * i, 260, 120 + 10 * i))
    images[0].save(path, "PDF", save_all=True, append_images=images[1:])
    return path


def make_manual(
    path: Path, title: str = "Nissan J10 (07-)", make: str | None = "Nissan", model: str | None = "J10"
) -> Path:
    with tempfile.TemporaryDirectory() as src:  # the sections are packed, then gone: only the archive remains
        sources = [(pdf(Path(src) / name, color, pages), label) for name, label, color, pages in SECTIONS]
        pack(sources, path, title=title, make=make, model=model, language="fr")
    return path


def sha1_of(path: Path) -> str:
    return hashlib.sha1(path.read_bytes()).hexdigest()


@pytest.fixture
def lib(tmp_path: Path, monkeypatch):
    """A library holding one manual in sections (classified, no title of its own) and one EPUB."""
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "structure.toml").write_text('library_root = "/x"\nunsorted = "_A-classer"\n')
    monkeypatch.setenv("BIBLIO_DATA", str(data))
    monkeypatch.setenv("BIBLIO_STRUCTURE", str(tmp_path / "structure.toml"))
    manual = make_manual(tmp_path / "Bibliotheque" / "Nissan-J10.manuel.zip")
    book = tmp_path / "Dune.epub"
    book.write_bytes(b"epub" * 100)
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA)
    for orig, path, ext, category, title in (
        ("/o/Nissan-J10.manuel.zip", manual, ".manuel.zip", "Auto/Manuels-constructeurs/Nissan", None),
        ("/o/Dune.epub", book, ".epub", "Romans", "Dune"),
    ):
        m.execute(
            "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES (?, ?, ?, ?, ?, ?, 'copied')",
            (orig, path.name, ext, path.stat().st_size, sha1_of(path), str(path)),
        )
        m.execute(
            "INSERT INTO classification(path, category, title, source) VALUES (?, ?, ?, 'rule')",
            (orig, category, title),
        )
    m.commit()
    m.close()
    build_db.build(data)
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    db = sqlite3.connect(data / "library.db")
    fid, wid = db.execute("SELECT id, work_id FROM files WHERE ext = '.manuel.zip'").fetchone()
    db.close()
    return TestClient(webapp.app), data, manual, fid, wid


# ---------------------------------------------------------------- names and recognition
def test_the_double_suffix_is_one_format_distinct_from_a_plain_zip():
    assert manual_zip.ext_of("Nissan-J10.MANUEL.zip") == ".manuel.zip"
    assert manual_zip.ext_of("photos.zip") == ".zip" and manual_zip.ext_of("Dune.epub") == ".epub"
    assert manual_zip.split_name("Nissan-J10.manuel.zip") == ("Nissan-J10", ".manuel.zip")
    assert manual_zip.tagged(Path("a/Nissan.manuel.zip"), "abcd1234") == Path("a/Nissan__abcd1234.manuel.zip")
    assert manual_zip.tagged(Path("a/Dune.EPUB"), "x") == Path("a/Dune__x.EPUB")


def test_scan_import_and_names_keep_the_format(tmp_path: Path):
    assert scan.classify("Nissan-J10.manuel.zip") == (".manuel.zip", False)
    assert scan.classify(".Nissan-J10.manuel.zip.icloud") == (".manuel.zip", True)
    assert scan.classify("photos.zip") is None
    assert organize.clean_file_name("Nissan J10 (07-).manuel.zip") == "Nissan_J10_07.manuel.zip"
    assert organize.with_suffix(Path("x/N.manuel.zip"), "abcdef0123") == Path("x/N__abcdef01.manuel.zip")
    assert (
        filenames.target_name(None, "Nissan J10", None, None, ".manuel.zip") == "Auteur-inconnu_Nissan-J10.manuel.zip"
    )
    (tmp_path / "N.manuel.zip").write_bytes(b"x")
    assert unique_dest(tmp_path, "N.manuel.zip", "abcdef0123").name == "N__abcdef01.manuel.zip"


def test_an_archive_in_the_inbox_is_a_book_never_unfolded_like_a_zip(tmp_path: Path):
    inbox = tmp_path / "A_importer"
    make_manual(inbox / "Nissan-J10.manuel.zip")
    with zipfile.ZipFile(inbox / "lot.zip", "w") as zf:  # an ordinary zip of books is unfolded, manuals included
        zf.write(inbox / "Nissan-J10.manuel.zip", "lot/Autre.manuel.zip")
    rows = unpack_archives(inbox)
    assert [r["name"] for r in rows] == ["lot.zip"] and rows[0]["books"] == 1
    assert (inbox / "Nissan-J10.manuel.zip").is_file() and (inbox / "lot" / "lot" / "Autre.manuel.zip").is_file()


# ---------------------------------------------------------------- the format module
def test_meta_sections_and_one_pdf_with_a_bookmark_per_section(tmp_path: Path):
    manual = make_manual(tmp_path / "N.manuel.zip")
    meta = manual_zip.read_meta(manual)
    assert (meta["title"], meta["make"], meta["model"], meta["language"]) == ("Nissan J10 (07-)", "Nissan", "J10", "fr")
    assert [s["label"] for s in meta["sections"]] == ["Généralités", "Moteur", "Freins"]
    assert manual_zip.section_bytes(manual, 1).startswith(b"%PDF")
    with pytest.raises(IndexError):
        manual_zip.section_bytes(manual, 3)
    out = manual_zip.to_pdf(manual, tmp_path / "cache" / "n.pdf")
    reader = PdfReader(str(out))
    assert len(reader.pages) == 6 and [o.title for o in reader.outline] == ["Généralités", "Moteur", "Freins"]
    assert [reader.get_destination_page_number(o) for o in reader.outline] == [0, 2, 3]
    out.write_bytes(b"cached")
    assert manual_zip.to_pdf(manual, out).read_bytes() == b"cached"  # built once, then reused


def test_meta_is_read_once_and_kept_in_the_manifest(tmp_path: Path):
    manual = make_manual(tmp_path / "N.manuel.zip")
    man = sqlite3.connect(tmp_path / "manifest.db")
    assert manual_zip.cached_meta(man, "s1", manual)["model"] == "J10"
    manual.unlink()  # online-only or unplugged: the stored manifest is enough
    assert manual_zip.cached_meta(man, "s1", manual)["title"] == "Nissan J10 (07-)"
    assert manual_zip.cached_meta(man, "s2", manual) is None
    (tmp_path / "bad.manuel.zip").write_bytes(b"not a zip")
    assert manual_zip.cached_meta(man, "s3", tmp_path / "bad.manuel.zip") is None


def test_cover_is_the_first_page_of_the_first_section(tmp_path: Path):
    manual = make_manual(tmp_path / "N.manuel.zip")
    thumb = covers.make_cover(manual, ".manuel.zip")
    assert thumb and thumb.startswith(b"\xff\xd8")
    img = Image.open(io.BytesIO(thumb))
    assert img.getpixel((5, 5))[0] > 150  # red: the first section's page
    (tmp_path / "bad.manuel.zip").write_bytes(b"PK broken")
    assert covers.make_cover(tmp_path / "bad.manuel.zip", ".manuel.zip") is None


# ---------------------------------------------------------------- library.db
def test_the_archive_is_one_work_titled_by_its_manifest_with_its_sections(lib):
    client, data, _, fid, wid = lib
    db = sqlite3.connect(data / "library.db")
    work = db.execute("SELECT title, category, language, subjects FROM works WHERE id = ?", (wid,)).fetchone()
    assert work == ("Nissan J10 (07-)", "Auto/Manuels-constructeurs/Nissan", "fr", '["Nissan", "J10"]')
    assert db.execute("SELECT count(*) FROM files WHERE work_id = ?", (wid,)).fetchone()[0] == 1
    assert db.execute("SELECT label FROM sections WHERE file_id = ? ORDER BY pos", (fid,)).fetchall() == [
        ("Généralités",),
        ("Moteur",),
        ("Freins",),
    ]
    assert client.get("/api/search", params={"q": "nissan j10"}).json()["total"] == 1
    assert client.get(f"/api/cover/{wid}").status_code == 200


def test_a_classified_title_beats_the_manifest(lib):
    _, data, *_ = lib
    m = sqlite3.connect(data / "manifest.db")
    m.execute("UPDATE classification SET title = 'Patrol J10 atelier' WHERE path = '/o/Nissan-J10.manuel.zip'")
    m.commit()
    build_db.build(data)
    titles = {r[0] for r in sqlite3.connect(data / "library.db").execute("SELECT title FROM works")}
    assert "Patrol J10 atelier" in titles


# ---------------------------------------------------------------- reader
def test_reader_lists_the_sections_and_serves_one_as_an_inline_pdf(lib):
    client, data, manual, fid, _ = lib
    res = client.get(f"/api/manual/{fid}/sections").json()
    assert [(s["index"], s["label"]) for s in res["sections"]] == [(0, "Généralités"), (1, "Moteur"), (2, "Freins")]
    one = client.get(f"/api/manual/{fid}/section/2")
    assert one.status_code == 200 and one.headers["content-type"] == "application/pdf"
    assert one.headers["content-disposition"].startswith("inline")
    assert len(PdfReader(io.BytesIO(one.content)).pages) == 3
    assert client.get(f"/api/manual/{fid}/section/3").status_code == 404
    epub = sqlite3.connect(data / "library.db").execute("SELECT id FROM files WHERE ext = '.epub'").fetchone()[0]
    assert client.get(f"/api/manual/{epub}/section/0").status_code == 422
    manual.unlink()
    assert client.get(f"/api/manual/{fid}/sections").status_code == 200  # listed from library.db
    assert client.get(f"/api/manual/{fid}/section/0").status_code == 503  # the disk is needed to read


def test_reader_page_knows_the_format():
    page = (Path(webapp.__file__).parent / "static" / "lire.html").read_text(encoding="utf-8")
    assert ".manuel.zip" in page and "/api/manual/" in page
    detail = (Path(webapp.__file__).parent / "static" / "detail.js").read_text(encoding="utf-8")
    assert '".manuel.zip"' in detail and "/api/manual/" in detail


# ---------------------------------------------------------------- e-readers and OPDS
def test_a_manual_goes_to_an_e_reader_as_one_pdf_with_bookmarks(lib, tmp_path: Path, monkeypatch):
    client, data, _, fid, wid = lib
    sent = {}

    def fake_send(files, client=None):
        for _, src, name in files:
            sent[name] = src
        return [{"file_id": f, "name": n, "status": "sent", "detail": "Envoyé à la tablette"} for f, _, n in files]

    monkeypatch.setattr(devices, "send_to_remarkable", fake_send)
    tablet = devices.Device("remarkable", "remarkable", "reMarkable Paper Pro", [".epub", ".pdf"])
    monkeypatch.setattr(devices, "device_by_id", lambda _id, client=None: tablet)
    res = client.post("/api/send/works", json={"device_id": "remarkable", "work_ids": [wid]}).json()
    assert res["counts"] == {"sent": 1} and "converti en PDF" in res["results"][0]["detail"]
    src = sent["Nissan J10 (07-).pdf"]
    assert src.parent == data / "cache" / "convert" and src.suffix == ".pdf"
    assert [o.title for o in PdfReader(str(src)).outline] == ["Généralités", "Moteur", "Freins"]
    sent.clear()
    res = client.post("/api/send", json={"device_id": "remarkable", "file_ids": [fid]}).json()  # from the book sheet
    assert res["counts"] == {"sent": 1} and list(sent) == ["Nissan J10 (07-).pdf"]


def test_kobo_gets_the_pdf_too(lib, tmp_path: Path, monkeypatch):
    client, _, _, _, wid = lib
    kobo = tmp_path / "Volumes" / "KOBOeReader"
    (kobo / ".kobo").mkdir(parents=True)
    monkeypatch.setenv("BIBLIO_VOLUMES", str(tmp_path / "Volumes"))
    res = client.post("/api/send/works", json={"device_id": "kobo:KOBOeReader", "work_ids": [wid]}).json()
    assert res["counts"] == {"sent": 1}
    assert (kobo / "Livres" / "Nissan J10 (07-).pdf").is_file()


def test_conversion_table_knows_the_format():
    assert convert.target_for(".manuel.zip", "kobo") == ".pdf"
    assert convert.target_for(".manuel.zip", "remarkable") == ".pdf"


def test_opds_offers_the_manual_as_one_pdf(lib):
    _, data, *_ = lib
    opds_server.save(data, {"enabled": True, "port": 8061, "token": TOKEN})
    client = TestClient(opds_app.app)
    feed = ET.fromstring(client.get(f"/opds/{TOKEN}/search", params={"q": "nissan"}).content)
    entry = feed.findall(f"{ATOM}entry")[0]
    links = [l for l in entry.findall(f"{ATOM}link") if l.get("rel") == "http://opds-spec.org/acquisition"]
    assert [(l.get("type"), l.get("href").rsplit("/", 1)[1]) for l in links] == [
        ("application/pdf", "Nissan%20J10%20%2807-%29.pdf")
    ]
    res = client.get(links[0].get("href"))
    assert res.status_code == 200 and res.headers["content-type"] == "application/pdf"
    assert len(PdfReader(io.BytesIO(res.content)).pages) == 6


# ---------------------------------------------------------------- import from the inbox
@pytest.fixture
def inbox_env(tmp_path: Path, monkeypatch):
    data, inbox, library = tmp_path / "data", tmp_path / "A_importer", tmp_path / "Bibliotheque"
    data.mkdir()
    inbox.mkdir()
    (tmp_path / "structure.toml").write_text(
        'library_root = "/unused"\nunsorted = "_A-classer"\n[[rule]]\next = [".manuel.zip"]\ncategory = "Auto"\n'
    )
    for var, val in {
        "BIBLIO_DATA": data, "BIBLIO_INBOX": inbox, "BIBLIO_LIBRARY": library,
        "BIBLIO_STRUCTURE": tmp_path / "structure.toml",
    }.items():  # fmt: skip
        monkeypatch.setenv(var, str(val))
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA)
    m.close()
    build_db.build(data)
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    return TestClient(webapp.app), inbox, library, data


def test_import_takes_the_title_from_the_manifest_and_keeps_the_double_suffix(inbox_env):
    client, inbox, library, data = inbox_env
    make_manual(inbox / "Nissan-J10.manuel.zip")
    (library / "Auto").mkdir(parents=True)
    (library / "Auto" / "Nissan-J10.manuel.zip").write_bytes(b"another file with this name")
    items = client.post("/api/import/scan").json()["items"]
    assert [(i["name"], i["ext"], i["title"], i["category"]) for i in items] == [
        ("Nissan-J10.manuel.zip", ".manuel.zip", "Nissan J10 (07-)", "Auto")  # a classification rule sees the format
    ]
    item = items[0]
    body = {"items": [{**{k: item[k] for k in ("path", "sha1", "title", "author")}, "category": "Auto"}]}
    res = client.post("/api/import/commit", json=body).json()
    assert res["counts"] == {"imported": 1}
    dest = Path(res["results"][0]["detail"])
    assert (
        dest.parent == library / "Auto" and dest.name.endswith(".manuel.zip") and dest.name != "Nissan-J10.manuel.zip"
    )
    build_db.build(data)
    db = sqlite3.connect(data / "library.db")
    assert db.execute("SELECT w.title, w.subjects, f.ext FROM works w JOIN files f ON f.work_id = w.id").fetchall() == [
        ("Nissan J10 (07-)", '["Nissan", "J10"]', ".manuel.zip")
    ]
    assert db.execute("SELECT count(*) FROM sections").fetchone()[0] == 3
