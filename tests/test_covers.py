import io
import shutil
import sqlite3
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from biblio import build_db, covers
from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
from biblio.web import app as webapp


def png(color=(180, 40, 40), size=(600, 900)) -> bytes:
    img = Image.new("RGB", size, color)
    ImageDraw.Draw(img).rectangle(
        (size[0] // 4, size[1] // 4, size[0] * 3 // 4, size[1] // 2), fill=(20, 30, 120)
    )  # not uniform
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def make_epub(path: Path, cover_xml: str, cover_name: str = "images/cover.png", image: bytes | None = None) -> None:
    opf = f'<package xmlns="http://www.idpf.org/2007/opf"><metadata/><manifest>{cover_xml}</manifest></package>'
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "META-INF/container.xml",
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
            '<rootfile full-path="OEBPS/content.opf"/></rootfiles></container>',
        )
        zf.writestr("OEBPS/content.opf", opf)
        zf.writestr(f"OEBPS/{cover_name}", image or png())


def test_epub3_cover_image_property(tmp_path: Path):
    f = tmp_path / "a.epub"
    make_epub(f, '<item id="c" href="images/cover.png" media-type="image/png" properties="cover-image"/>')
    jpg = covers.epub_cover(f)
    img = Image.open(io.BytesIO(jpg))
    assert img.format == "JPEG" and img.width == 360 and img.height == 540  # shrunk to the thumbnail box


def test_epub2_meta_cover_and_filename_fallback(tmp_path: Path):
    a, b = tmp_path / "a.epub", tmp_path / "b.epub"
    make_epub(a, '<item id="img1" href="images/cover.png" media-type="image/png"/>')
    a_meta = (
        zipfile.ZipFile(a)
        .read("OEBPS/content.opf")
        .decode()
        .replace("<metadata/>", '<metadata><meta name="cover" content="img1"/></metadata>')
    )
    with zipfile.ZipFile(a, "a") as zf:
        zf.writestr("OEBPS/content.opf", a_meta)  # duplicate entry is fine for reading the latest
    make_epub(b, '<item id="x" href="images/cover.png" media-type="image/png"/>')  # name contains "cover"
    assert covers.epub_cover(b) is not None


def test_tiny_images_and_missing_covers_are_ignored(tmp_path: Path):
    f = tmp_path / "t.epub"
    make_epub(
        f,
        '<item id="c" href="images/cover.png" media-type="image/png" properties="cover-image"/>',
        image=png(size=(20, 20)),
    )
    assert covers.epub_cover(f) is None
    g = tmp_path / "n.epub"
    make_epub(g, '<item id="c" href="images/page.png" media-type="image/png"/>', cover_name="images/page.png")
    assert covers.epub_cover(g) is None


def pdf_from_image(path: Path, img: Image.Image) -> None:
    img.save(path, "PDF")


@pytest.mark.skipif(not (shutil.which("pdftoppm") or shutil.which("qlmanage")), reason="no PDF renderer")
def test_pdf_first_page_is_rendered_unless_blank(tmp_path: Path):
    art = Image.new("RGB", (300, 450), "white")
    for x in range(300):  # a gradient band so the page is not uniform
        for y in range(120):
            art.putpixel((x, y), (x % 256, 40, 160))
    page, blank = tmp_path / "p.pdf", tmp_path / "blank.pdf"
    pdf_from_image(page, art)
    pdf_from_image(blank, Image.new("RGB", (300, 450), "white"))
    jpg = covers.pdf_cover(page)
    assert jpg and Image.open(io.BytesIO(jpg)).format == "JPEG"
    assert covers.pdf_cover(blank) is None


def test_cache_marks_no_cover_but_not_a_missing_file(tmp_path: Path):
    cache = tmp_path / "covers"
    g = tmp_path / "n.epub"
    make_epub(g, '<item id="c" href="images/page.png" media-type="image/png"/>', cover_name="images/page.png")
    assert covers.cached_cover(cache, "ab" + "0" * 38, g, ".epub") is None
    assert (cache / "ab" / ("ab" + "0" * 38 + ".none")).exists()
    assert covers.cached_cover(cache, "cd" + "0" * 38, tmp_path / "gone.epub", ".epub") is None
    assert not (cache / "cd").exists()  # unplugged disk must not poison the cache


def test_cover_endpoint_serves_jpeg_then_404(tmp_path: Path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "structure.toml").write_text('library_root = "/x"\nunsorted = "_A-classer"\n')
    monkeypatch.setenv("BIBLIO_DATA", str(data))
    monkeypatch.setenv("BIBLIO_STRUCTURE", str(tmp_path / "structure.toml"))
    book = tmp_path / "Dune.epub"
    make_epub(book, '<item id="c" href="images/cover.png" media-type="image/png" properties="cover-image"/>')
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(
        MANIFEST_SCHEMA
        + "CREATE TABLE classification (path TEXT, category TEXT, author TEXT, title TEXT, status TEXT);"
    )
    m.execute(
        "INSERT INTO files(path, name, ext, size, sha1, dest, status)"
        " VALUES ('/o/d.epub','Dune.epub','.epub',9,?,?,'copied')",
        ("a1" + "0" * 38, str(book)),
    )
    m.commit()
    build_db.build(data)
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    client = TestClient(webapp.app)
    res = client.get("/api/cover/1")
    assert res.status_code == 200 and res.headers["content-type"] == "image/jpeg"
    assert (data / "covers" / "a1").is_dir()
    assert client.get("/api/cover/999").status_code == 404


def test_cover_url_depends_on_the_file_not_only_on_the_work_id(tmp_path: Path, monkeypatch):
    """Work ids are recycled by rebuilds; the API must expose the file fingerprint used in cover URLs."""
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "structure.toml").write_text('library_root = "/x"\nunsorted = "_A-classer"\n')
    monkeypatch.setenv("BIBLIO_DATA", str(data))
    monkeypatch.setenv("BIBLIO_STRUCTURE", str(tmp_path / "structure.toml"))
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(
        MANIFEST_SCHEMA
        + "CREATE TABLE classification (path TEXT, category TEXT, author TEXT, title TEXT, status TEXT);"
    )
    m.execute(
        "INSERT INTO files(path, name, ext, size, sha1, dest, status)"
        " VALUES ('/o/a.pdf','A.pdf','.pdf',9,?,'/d/a.pdf','copied')",
        ("c" * 40,),
    )
    m.commit()
    build_db.build(data)
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    client = TestClient(webapp.app)
    item = client.get("/api/search").json()["items"][0]
    assert item["files"][0]["sha1"] == "c" * 40
    assert client.get("/api/works/1").json()["files"][0]["sha1"] == "c" * 40


def comic_zip(path: Path, pages: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in pages.items():
            zf.writestr(name, data)


def test_comic_cover_is_the_first_page_in_natural_order(tmp_path: Path):
    f = tmp_path / "T01.cbz"
    pages = {
        "page10.png": png((30, 200, 30)),
        "page2.png": png((200, 30, 30)),
        "page1.png": png((240, 240, 60)),  # yellow: the first page, whatever the sort order of the names
        "Thumbs.db": b"x",
    }
    comic_zip(f, pages)
    pixel = Image.open(io.BytesIO(covers.comic_cover(f))).convert("RGB").getpixel((5, 5))
    assert pixel[0] > 200 and pixel[1] > 200 and pixel[2] < 130


def test_a_cbr_that_is_really_a_zip_still_gets_a_cover(tmp_path: Path):
    f = tmp_path / "T02.cbr"
    comic_zip(f, {"001.png": png()})
    assert covers.make_cover(f, ".cbr") is not None
    assert covers.make_cover(tmp_path / "nothing.cbr", ".cbr") is None


def test_comics_are_sorted_by_series():
    import tomllib

    from biblio.classify import Classifier

    clf = Classifier(tomllib.loads(Path("structure.toml").read_text(encoding="utf-8")))
    base = "/Users/x/Mon Drive/livre en ligne/lecture loisir/lecture loisir/Bande dessinée/"
    assert clf.classify(base + "Valérian/T01 - Nitaar.cbr", "T01 - Nitaar.cbr", ".cbr")[0] == "BD/Valérian"
    solo = "Trolls de Troy - T17 - La Trolle Impromptue.cbr"
    assert clf.classify(base + solo, solo, ".cbr")[0] == "BD/Trolls de Troy"
    elsewhere = "/Users/x/Ebook/Scott Pilgrim - Books 1-6/Book 1.cbz"
    assert clf.classify(elsewhere, "Book 1.cbz", ".cbz")[0] == "BD/Scott Pilgrim - Books 1-6"


def test_decomposed_unicode_paths_still_match_the_rules():
    import tomllib
    import unicodedata

    from biblio.classify import Classifier

    clf = Classifier(tomllib.loads(Path("structure.toml").read_text(encoding="utf-8")))
    composed = "/Users/x/lecture loisir/Bande dessinée/XIII/XIII Mystery vol.1 - La Mangouste.pdf"
    decomposed = unicodedata.normalize("NFD", composed)  # how macOS often stores it
    assert decomposed != composed
    assert clf.classify(decomposed, decomposed.rsplit("/", 1)[1], ".pdf")[0] == "BD/XIII"


def test_well_known_series_named_in_the_file_are_comics_even_outside_a_bd_folder():
    import tomllib

    from biblio.classify import Classifier

    clf = Classifier(tomllib.loads(Path("structure.toml").read_text(encoding="utf-8")))
    path = "/Users/x/Mon Drive/divers/Thorgal et cie/Thorgal/THORGAL 33 Le bateau Sabre.pdf"
    assert clf.classify(path, "THORGAL 33 Le bateau Sabre.pdf", ".pdf")[0] == "BD/Thorgal"
    # a novel that merely mentions a series must not become a comic
    novel = "/Users/x/Mon Drive/A traiter/Benoit Peeters - Herge, Fils de Tintin.epub"
    assert not clf.classify(novel, "Benoit Peeters - Herge, Fils de Tintin.epub", ".epub")[0].startswith("BD")
