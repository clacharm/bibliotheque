import zipfile
from pathlib import Path

from biblio import bookprofile

OPF = """<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="i">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Memory's Legion</dc:title><dc:creator>James S. A. Corey</dc:creator>
<dc:language>en</dc:language><dc:identifier id="i">x</dc:identifier></metadata>
<manifest><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/><item id="c2" href="c2.xhtml" media-type="application/xhtml+xml"/>
<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/></manifest><spine><itemref idref="c1"/><itemref idref="c2"/></spine></package>"""
NCX = """<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>
<navPoint><navLabel><text>Gods of Risk</text></navLabel></navPoint><navPoint><navLabel><text>The Churn</text></navLabel></navPoint></navMap></ncx>"""


def page(word: str, n: int) -> str:
    return f"<html><head><title>t</title></head><body><p>{' '.join([word] * n)}</p></body></html>"


def make(path: Path, first: int, second: int) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr(
            "META-INF/container.xml",
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
            '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        z.writestr("OEBPS/content.opf", OPF)
        z.writestr("OEBPS/toc.ncx", NCX)
        z.writestr("OEBPS/c1.xhtml", page("alpha", first))
        z.writestr("OEBPS/c2.xhtml", page("omega", second))
        z.writestr("OEBPS/cover.jpg", b"x")
    return path


def test_epub_profile_counts_pages_chapters_and_shows_start_and_end(tmp_path):
    p = bookprofile.profile(str(make(tmp_path / "a.epub", 600, 900)))
    assert p["sections"] == 2 and p["words"] == 1500 and p["pages"] == 5 and p["images"] == 1
    assert p["chapters"] == ["Gods of Risk", "The Churn"] and p["chapter_count"] == 2
    assert p["start"].startswith("alpha") and p["end"].endswith("omega")
    assert p["meta"]["author"] == "James S. A. Corey"
    text = bookprofile.summary(p)
    assert "≈ 5 pages" in text and "Gods of Risk | The Churn" in text


def test_a_longer_copy_shows_more_pages(tmp_path):
    short = bookprofile.profile(str(make(tmp_path / "s.epub", 300, 300)))
    full = bookprofile.profile(str(make(tmp_path / "f.epub", 3000, 3000)))
    assert full["pages"] > short["pages"] * 5


def test_unreadable_or_missing_files_give_an_error_not_an_exception(tmp_path):
    (tmp_path / "bad.epub").write_bytes(b"not a zip")
    assert "illisible" in bookprofile.profile(str(tmp_path / "bad.epub"))["error"]
    assert bookprofile.profile(str(tmp_path / "none.epub"))["error"] == "fichier absent du disque"
    assert bookprofile.profile(str(tmp_path / "x.cbz")) == {"error": "fichier absent du disque"}
