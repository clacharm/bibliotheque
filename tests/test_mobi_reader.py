import sqlite3
import zipfile
from pathlib import Path
from xml.dom import minidom

from biblio import mobi_reader
from biblio.web import app as webapp
from tests.test_reader import env  # noqa: F401 - fixture


def unpacked(tmp_path: Path) -> Path:
    root = tmp_path / "unpacked" / "mobi7"
    (root / "Images").mkdir(parents=True)
    (root / "Images" / "00001.jpg").write_bytes(b"jpeg")
    html = root / "book.html"
    html.write_bytes(
        "<html><head><title>x</title></head><body><p>Un été<br>froid & long<mbp:pagebreak/>"
        '<p class=a>Chapitre deux <img src="Images/00001.jpg"></body></html>'.encode()
    )
    return html


def test_sloppy_html_becomes_wellformed_chapters_with_images(tmp_path):
    target = tmp_path / "out.epub"
    mobi_reader.build_epub(unpacked(tmp_path), "Titre", target)
    with zipfile.ZipFile(target) as zf:
        names = zf.namelist()
        assert names[0] == "mimetype"
        assert "OEBPS/c0.xhtml" in names and "OEBPS/c1.xhtml" in names and "OEBPS/Images/00001.jpg" in names
        for name in ("OEBPS/c0.xhtml", "OEBPS/c1.xhtml", "OEBPS/content.opf"):
            minidom.parseString(zf.read(name))  # raises if the XML is not well-formed
        first = zf.read("OEBPS/c0.xhtml").decode()
        assert "Un été" in first and "&amp; long" in first


def test_api_converts_a_mobi_and_refuses_other_formats(env, tmp_path, monkeypatch):  # noqa: F811
    client, ids = env
    html = unpacked(tmp_path)
    monkeypatch.setattr(mobi_reader.mobi, "extract", lambda _p: (str(html.parent.parent), str(html)))
    db = sqlite3.connect(webapp.DB_PATH)  # the fixture library has no .mobi: relabel the PDF row
    db.execute("UPDATE files SET ext = '.mobi' WHERE id = ?", (ids[".pdf"],))
    db.commit()
    monkeypatch.setenv("BIBLIO_DATA", str(webapp.DB_PATH.parent))
    res = client.get(f"/api/file/{ids['.pdf']}/epub")
    assert res.status_code == 200 and res.content[:2] == b"PK"
    assert client.get(f"/api/file/{ids['.cbz']}/epub").status_code == 422
