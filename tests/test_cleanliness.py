import zipfile
from pathlib import Path

from biblio import cleanliness

CONTAINER = (
    '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
    '<rootfile full-path="c.opf" media-type="application/oebps-package+xml"/></rootfiles></container>'
)
OPF = (
    '<package xmlns="http://www.idpf.org/2007/opf" version="2.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
    '<dc:title>T</dc:title></metadata><manifest><item id="c0" href="c0.xhtml" media-type="application/xhtml+xml"/>'
    '<item id="css" href="s.css" media-type="text/css"/></manifest><spine><itemref idref="c0"/></spine></package>'
)


def make(path: Path, body: str, css: str = "p { margin: 0; }") -> Path:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", CONTAINER)
        z.writestr("c.opf", OPF)
        z.writestr("s.css", css)
        z.writestr("c0.xhtml", f"<html xmlns='http://www.w3.org/1999/xhtml'><body><h1>Titre</h1>{body}</body></html>")
    return path


SENTENCES = [f"Une phrase assez longue pour le paragraphe numéro {i}, qui se termine bien." for i in range(300)]


def test_a_tidy_book_scores_high_and_needs_nothing(tmp_path):
    r = cleanliness.analyse(make(tmp_path / "ok.epub", "".join(f"<p>{s}</p>" for s in SENTENCES)))
    assert r["score"] >= 90 and r["grade"] == "propre"


def test_one_paragraph_per_line_and_inline_styles_lower_the_score_and_are_fixable_by_the_workshop(tmp_path):
    lines = []
    for s in SENTENCES:
        cut = len(s) // 2
        lines += [f"<p style='color:red'>{s[:cut]}</p>", f"<p style='color:red'>{s[cut:].lower()}</p>"]
    r = cleanliness.analyse(
        make(tmp_path / "ugly.epub", "".join(lines), "p { font-family: Arial !important; font-size: 12px; }")
    )
    ids = {i["id"]: i for i in r["issues"]}
    assert r["score"] < 70
    assert ids["join_broken_paragraphs"]["kind"] == "auto" and ids["style_attributes"]["kind"] == "auto"
    assert ids["css"]["kind"] == "manual" and "polices imposées" in ids["css"]["detail"]
    assert r["auto_share"] > 0.5


def test_broken_xml_asks_for_a_repair_but_html_entities_do_not(tmp_path):
    body = "".join(f"<p>{s}</p>" for s in SENTENCES)
    entities = cleanliness.analyse(make(tmp_path / "e.epub", body + "<p>a&nbsp;b</p>"))
    assert entities["grade"] != "à réparer" and any(i["id"] == "entities" for i in entities["issues"])
    broken = cleanliness.analyse(make(tmp_path / "b.epub", body + "<p><b>mal fermé</p>"))
    assert broken["grade"] == "à réparer" and any(i["id"] == "xml" for i in broken["issues"])


def test_unreadable_file_gives_an_error(tmp_path):
    (tmp_path / "x.epub").write_bytes(b"nope")
    assert "illisible" in cleanliness.analyse_safe(tmp_path / "x.epub")["error"]


def test_xml_diagnostics_identify_each_file_line_column_and_text(tmp_path):
    path = make(tmp_path / "broken.epub", "<p>Stone & Sibbets</p>")
    result = cleanliness.analyse(path)
    bad = next(i for i in result["issues"] if i["id"] == "xml")
    at = bad["locations"][0]
    assert at["file"] == "c0.xhtml" and at["line"] == 1 and at["column"] > 0
    assert "Stone & Sibbets" in at["snippet"]
