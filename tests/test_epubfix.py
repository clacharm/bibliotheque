import zipfile
from pathlib import Path

from biblio import epubfix

LINES = [
    "Lewis attendait depuis une heure devant la porte du couloir et la lumiere",
    "baissait toujours. Il ne pouvait rien y faire, sinon attendre un gratte-",
    "ciel de nouvelles et espérer que le demi-",
    "tour serait bientôt décidé par les autres membres de l'equipage.",
    "— Très bien, dit-il.",
    "Le lendemain, la station était silencieuse depuis longtemps, et personne ne",
    "répondait aux appels radio que Kingsley lançait toutes les cinq minutes.",
] * 40


def make_epub(path: Path, lines: list[str]) -> None:
    body = "".join(f'<p class="calibre2">\n<b class="calibre3">{line}</b></p>' for line in lines)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
            '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        z.writestr(
            "OEBPS/content.opf",
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0"><manifest>'
            '<item id="c" href="c.html" media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="c"/></spine></package>',
        )
        z.writestr(
            "OEBPS/c.html",
            f'<html><head><link rel="stylesheet" href="s.css"/></head><body class="calibre">{body}</body></html>',
        )
        z.writestr("OEBPS/s.css", ".calibre3 { font-weight: bolder }")


def test_a_line_per_paragraph_book_is_reflowed_and_unbolded(tmp_path: Path):
    src, dst = tmp_path / "a.epub", tmp_path / "b.epub"
    make_epub(src, LINES)
    result = epubfix.repair(src, dst)
    assert result["mode"] == "line-per-paragraph"
    assert result["after"]["paragraphs"] < result["before"]["paragraphs"] / 2
    assert (
        result["after"]["bold_share"] == 0 and result["after"]["broken_lines"] < result["before"]["broken_lines"] / 10
    )
    html = zipfile.ZipFile(dst).read("OEBPS/c.html").decode()
    assert "gratte-ciel" in html and "demi-tour" in html  # real hyphens kept
    assert "d’equipage" in html or "l’equipage" in html  # typographic apostrophes
    assert "<p>— Très bien, dit-il.</p>" in html  # dialogue gets its own paragraph and a proper dash
    assert "calibre3" not in html and zipfile.ZipFile(dst).read("mimetype") == b"application/epub+zip"


def test_split_words_are_mended_when_the_book_shows_the_whole_word_elsewhere():
    vocab = epubfix.Vocabulary(["a tressautements b", "a gratte-ciel b", "x c y"])
    assert not vocab.keep_hyphen("tressau", "tements")
    assert vocab.keep_hyphen("gratte", "ciel") and vocab.keep_hyphen("dit", "il")


def test_a_healthy_book_keeps_its_stylesheet_and_only_gets_its_spaces_fixed(tmp_path: Path):
    healthy = ["Un paragraphe normal  avec double espace ? Oui. " * 8 for _ in range(30)]
    src, dst = tmp_path / "a.epub", tmp_path / "b.epub"
    make_epub(src, healthy)
    # a healthy book has long paragraphs: audit must not call it line-per-paragraph
    assert epubfix.audit(src)["avg_paragraph"] > 90
    result = epubfix.repair(src, dst)
    assert result["mode"] == "typography only"
    html = zipfile.ZipFile(dst).read("OEBPS/c.html").decode()
    assert "s.css" in html and "repair.css" in html and "  " not in html.split("<body")[1]
