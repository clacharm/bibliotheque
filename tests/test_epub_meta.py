import zipfile
from pathlib import Path

import pytest

from biblio import epub_meta
from biblio.epub_meta import MetaError

OPF = """<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="bookid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
    <dc:title>dune-final-v2</dc:title>
    <dc:creator opf:file-as="Herbert, Frank" opf:role="aut">F. Herbert</dc:creator>
    <dc:identifier id="bookid" opf:scheme="UUID">urn:uuid:1234</dc:identifier>
    <dc:language>en-US</dc:language>
    <dc:date>1965-08-01</dc:date>
    <meta name="calibre:series" content="Old series"/>
  </metadata>
  <manifest><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/></manifest>
  <spine><itemref idref="c1"/></spine>
</package>"""


def make(path: Path, opf: str = OPF) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr(
            "META-INF/container.xml",
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
            '<rootfile full-path="OEBPS/content.opf"/></rootfiles></container>',
        )
        z.writestr("OEBPS/content.opf", opf)
        z.writestr("OEBPS/c1.xhtml", "<html><body><p>Texte du livre</p></body></html>")
        z.writestr("OEBPS/cover.jpg", b"\xff\xd8binary")
    return path


VALUES = {
    "title": "Dune",
    "author": "Frank Herbert",
    "year": 1965,
    "publisher": "Pocket",
    "language": "fr",
    "isbn": "978-2-266-23320-0",
    "summary": "Sur Arrakis, la planète des sables.",
    "subjects": ["Science-fiction", "Désert"],
    "series": "Cycle de Dune",
    "series_index": 1,
}


def test_read_what_the_book_says(tmp_path):
    meta = epub_meta.read_meta(make(tmp_path / "a.epub"))
    assert meta["title"] == "dune-final-v2" and meta["author"] == "F. Herbert" and meta["year"] == 1965
    assert meta["language"] == "en" and meta["isbn"] is None and meta["series"] == "Old series"


def test_write_changes_only_the_opf_and_keeps_the_book_openable(tmp_path):
    src = make(tmp_path / "a.epub")
    dst = tmp_path / "out" / "b.epub"
    changed = epub_meta.write_meta(src, dst, VALUES)
    assert {"title", "author", "publisher", "language", "isbn", "series", "series_index", "summary", "subjects"} <= set(
        changed
    )
    assert "year" not in changed  # the full date of the same year stays as it was
    with zipfile.ZipFile(src) as a, zipfile.ZipFile(dst) as b:
        assert b.namelist()[0] == "mimetype" and b.getinfo("mimetype").compress_type == zipfile.ZIP_STORED
        assert sorted(a.namelist()) == sorted(b.namelist())
        for name in a.namelist():
            if name != "OEBPS/content.opf":
                assert a.read(name) == b.read(name), name  # every other entry untouched, byte for byte
        opf = b.read("OEBPS/content.opf").decode()
    assert 'unique-identifier="bookid"' in opf and "urn:uuid:1234" in opf  # the book's own identifier survives
    assert 'xmlns:dc="http://purl.org/dc/elements/1.1/"' in opf and "<manifest>" in opf.replace(
        ' xmlns="http://www.idpf.org/2007/opf"', ""
    )
    now = epub_meta.read_meta(dst)
    assert now["title"] == "Dune" and now["author"] == "Frank Herbert" and now["isbn"] == "9782266233200"
    assert now["language"] == "fr" and now["publisher"] == "Pocket" and now["subjects"] == ["Science-fiction", "Désert"]
    assert now["series"] == "Cycle de Dune" and now["series_index"] == 1 and now["year"] == 1965
    assert not list((tmp_path / "out").glob("*.partial"))


def test_writing_again_is_a_no_op_and_several_authors_become_several_creators(tmp_path):
    src = make(tmp_path / "a.epub")
    dst = tmp_path / "b.epub"
    epub_meta.write_meta(src, dst, VALUES)
    assert epub_meta.write_meta(dst, tmp_path / "c.epub", VALUES) == [] and not (tmp_path / "c.epub").exists()
    epub_meta.write_meta(src, tmp_path / "d.epub", {"author": "Pierre Bordage et Anne Rice"})
    assert epub_meta.read_meta(tmp_path / "d.epub")["author"].count(";") == 1


def test_the_isbn_identifier_is_updated_in_place_when_it_is_the_unique_one(tmp_path):
    opf = OPF.replace(
        '<dc:identifier id="bookid" opf:scheme="UUID">urn:uuid:1234</dc:identifier>',
        '<dc:identifier id="bookid" opf:scheme="ISBN">9782070360024</dc:identifier>',
    )
    src = make(tmp_path / "a.epub", opf)
    epub_meta.write_meta(src, tmp_path / "b.epub", {"isbn": "9782266233200"})
    with zipfile.ZipFile(tmp_path / "b.epub") as z:
        text = z.read("OEBPS/content.opf").decode()
    assert text.count("<dc:identifier") == 1 and 'id="bookid"' in text and "9782266233200" in text


def test_damaged_books_raise_instead_of_producing_a_file(tmp_path):
    bad = tmp_path / "bad.epub"
    bad.write_bytes(b"not a zip")
    with pytest.raises(MetaError):
        epub_meta.read_meta(bad)
    with pytest.raises(MetaError):
        epub_meta.write_meta(bad, tmp_path / "out.epub", VALUES)
    assert not (tmp_path / "out.epub").exists()


def test_differences_between_the_library_and_the_book():
    epub = {
        "title": "Dune",
        "author": "Frank Herbert",
        "year": 1965,
        "publisher": "Pocket",
        "language": "fr",
        "isbn": "9782266233200",
        "series": "Cycle de Dune",
        "series_index": 1,
    }
    same = {
        "title": "dune",
        "author": "Herbert, Frank",
        "year": 1965,
        "publisher": "pocket",
        "language": "fr",
        "isbn": "978-2-266-23320-0",
        "series": "cycle de dune",
        "series_index": 1,
    }
    assert epub_meta.differences(same, epub) == []
    assert epub_meta.differences({**same, "title": "Dune, tome 1", "isbn": "9782070360024", "year": 1970}, epub) == [
        "title",
        "year",
        "isbn",
    ]
    assert (
        epub_meta.differences({"title": "Dune", "author": None, "year": None}, {"title": "Dune"}) == []
    )  # nothing known: nothing to compare
    assert epub_meta.differences({"title": "Dune", "author": "Frank Herbert"}, {"title": "Dune", "author": None}) == [
        "author"
    ]
    assert epub_meta.differences(
        {"series": "Cycle de Dune", "series_index": 2}, {"series": "Cycle de Dune", "series_index": 1}
    ) == ["series_index"]


OPF3 = """<?xml version="1.0" encoding="UTF-8"?>
<package version="3.0" xmlns="http://www.idpf.org/2007/opf" unique-identifier="uid">
 <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
  <dc:identifier id="uid">urn:uuid:abc</dc:identifier>
  <dc:title id="t">Ancien &amp; vieux</dc:title>
  <dc:creator id="c1">Quelqu'un</dc:creator>
  <meta property="dcterms:modified">2026-01-01T00:00:00Z</meta>
 </metadata>
 <manifest><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/></manifest>
 <spine><itemref idref="c1"/></spine>
</package>"""


def test_epub3_without_an_opf_prefix_and_special_characters(tmp_path):
    src = make(tmp_path / "a.epub", OPF3)
    values = {
        "title": "Tom & Jerry <le film>",
        "author": "Anne Rice",
        "isbn": "9782266233200",
        "series": 'La "Saga"',
        "series_index": 2,
    }
    epub_meta.write_meta(src, tmp_path / "b.epub", values)
    now = epub_meta.read_meta(tmp_path / "b.epub")
    assert now["title"] == "Tom & Jerry <le film>" and now["author"] == "Anne Rice" and now["isbn"] == "9782266233200"
    assert now["series"] == 'La "Saga"' and now["series_index"] == 2
    with zipfile.ZipFile(tmp_path / "b.epub") as z:
        text = z.read("OEBPS/content.opf").decode()
    assert 'unique-identifier="uid"' in text and "urn:uuid:abc" in text and "dcterms:modified" in text
    assert "opf:" not in text  # no prefix invented where the book declares none


def test_a_book_with_an_empty_metadata_element_is_filled(tmp_path):
    opf = OPF.split("<metadata")[0] + "<metadata/>" + OPF.split("</metadata>")[1]
    src = make(tmp_path / "a.epub", opf)
    epub_meta.write_meta(src, tmp_path / "b.epub", {"title": "Dune", "author": "Frank Herbert"})
    assert epub_meta.read_meta(tmp_path / "b.epub")["title"] == "Dune"


CALIBRE_OPF = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="ean" version="2.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:title>Titre</dc:title>
    <dc:creator xmlns:ns0="http://www.idpf.org/2007/opf" ns0:role="aut">Auteur - Série - 1</dc:creator>
    <dc:language>fr</dc:language>
    <dc:identifier xmlns:ns2="http://www.idpf.org/2007/opf" ns2:scheme="calibre">abc</dc:identifier>
  </metadata>
  <manifest><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/></manifest>
  <spine><itemref idref="c1"/></spine>
</package>"""


def test_prefixes_declared_on_single_elements_are_not_reused_for_new_ones(tmp_path):
    src = make(tmp_path / "a.epub", CALIBRE_OPF)
    changed = epub_meta.write_meta(src, tmp_path / "b.epub", {"author": "Auteur", "isbn": "9782330033118"})
    assert "author" in changed and "isbn" in changed
    assert epub_meta.read_meta(tmp_path / "b.epub")["author"] == "Auteur"
