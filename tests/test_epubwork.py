import zipfile
from pathlib import Path

import pytest

from biblio import epubwork
from tests.test_epubspell import make_book

MESSY = [
    "  Il  y avait   un homme   qui ne disait rien ",
    "",
    "Un mot inter-",
    "national et la suite.",
    "La phrase coupée",
    "au milieu. Fin.",
    "12",
    "Salut l'ami ...",
    "Bonjour !",
    "Avec <i>italique</i>,",
    "et la fin.",
]


@pytest.fixture
def book(tmp_path: Path) -> epubwork.Files:
    return epubwork.load(make_book(tmp_path / "b.epub", MESSY))


def body(files: epubwork.Files) -> str:
    return files["OEBPS/c0.xhtml"].decode()


def test_chapters_are_found_in_reading_order(book):
    assert epubwork.spine(book) == ["OEBPS/c0.xhtml"]
    listing = epubwork.listing(book)
    assert listing[0]["name"] == "OEBPS/c0.xhtml" and listing[0]["chapter"] and listing[0]["order"] == 1


def test_every_cleaner_does_its_job_and_counts(book):
    files, counts = epubwork.clean(book, [c.id for c in epubwork.CLEANERS])
    text = body(files)
    assert "Il y avait un homme qui ne disait rien</p>" in text  # double spaces and edge spaces
    assert "<p></p>" not in text and "<p>12</p>" not in text
    assert "international et la suite." in text
    assert "La phrase coupée au milieu. Fin." in text
    assert "l’ami …" in text and "Bonjour !" in text
    assert "Avec <i>italique</i>, et la fin." in text  # a comma is not the end of a sentence: joined through the tag
    assert counts["double_spaces"] >= 3 and counts["empty_paragraphs"] == 1 and counts["page_numbers"] == 1
    assert not epubwork.malformed(files)


def test_a_sentence_ending_in_punctuation_is_not_joined(book):
    files, _ = epubwork.clean(book, ["join_broken_paragraphs"])
    assert "<p>Un mot inter-</p>" in body(files)  # ends with a hyphen: handled by its own cleaner
    assert "<p>Bonjour !</p>" in body(files)


def test_cleaners_leave_tags_and_scripts_alone():
    html = '<p class="a  b">Deux  espaces</p><script>var x = "a  b";</script><style>p  { }</style>'
    new, _ = epubwork.CLEANER_BY_ID["double_spaces"].run(html)
    assert new == '<p class="a  b">Deux espaces</p><script>var x = "a  b";</script><style>p  { }</style>'


def test_search_gives_lines_context_and_what_it_would_become(book):
    r = epubwork.search(book, {"pattern": r"(\w+) (homme)", "replace": "$2 de $1", "scope": "text"})
    assert r["total"] == 1
    hit = r["files"][0]["matches"][0]
    assert hit["match"] == "un homme" and hit["becomes"] == "homme de un" and hit["line"] == 1
    assert epubwork.search(book, {"pattern": "<h1>", "scope": "text"})["total"] == 0  # tags are not text
    assert epubwork.search(book, {"pattern": "<h1>", "scope": "html", "regex": False})["total"] == 1


def test_search_options(book):
    spec = {"pattern": "BONJOUR", "scope": "text"}
    assert epubwork.search(book, spec)["total"] == 0
    assert epubwork.search(book, {**spec, "ignore_case": True})["total"] == 1
    assert epubwork.search(book, {"pattern": "homm", "whole_word": True})["total"] == 0
    lines = {**book, "OEBPS/c0.xhtml": b"<p>un\ndeux</p>"}
    assert epubwork.search(lines, {"pattern": "un.deux", "scope": "html"})["total"] == 0
    assert epubwork.search(lines, {"pattern": "un.deux", "scope": "html", "dotall": True})["total"] == 1
    assert epubwork.search(book, {"pattern": "a.b", "regex": False})["total"] == 0
    assert (
        epubwork.search(book, {"pattern": "OEBPS/c9.xhtml", "files": ["nothing.xhtml"], "scope": "all"})["total"] == 0
    )


def test_a_bad_regex_is_a_clear_error(book):
    with pytest.raises(epubwork.WorkError, match="Expression régulière invalide"):
        epubwork.search(book, {"pattern": "(unclosed"})
    with pytest.raises(epubwork.WorkError, match="Groupe inexistant"):
        epubwork.replace(book, {"pattern": "homme", "replace": "$3"})


def test_replace_with_groups_newlines_and_literal_dollars(book):
    files, n = epubwork.replace(book, {"pattern": r"(Salut) (l'ami)", "replace": "$2 $1", "scope": "text"})
    assert n == 1 and "l'ami Salut" in body(files)
    files, _ = epubwork.replace(book, {"pattern": "homme", "replace": "prix $$5", "scope": "text"})
    assert "prix $5" in body(files)
    files, _ = epubwork.replace(book, {"pattern": r"\.\.\.", "replace": "…", "scope": "text"})
    assert "…" in body(files) and book["OEBPS/c0.xhtml"] != files["OEBPS/c0.xhtml"]


def test_text_replace_never_touches_markup(book):
    files, _ = epubwork.replace(book, {"pattern": "p", "replace": "P", "scope": "text", "regex": False})
    assert "<p>" in body(files) and "<P>" not in body(files)


def test_css_preset_is_added_and_linked_when_the_book_has_none(book):
    files = epubwork.apply_css(book, "replace", epubwork.CSS_PRESETS["roman"][1])
    assert "OEBPS/Styles/atelier.css" in files
    assert 'href="Styles/atelier.css"' in body(files) and "atelier-css" in files["OEBPS/content.opf"].decode()
    assert not epubwork.malformed(files)
    again = epubwork.apply_css(files, "append", "p { color: red; }")
    assert again["OEBPS/Styles/atelier.css"].decode().endswith("p { color: red; }")


def test_operations_replay_in_order_and_one_can_be_dropped(book):
    ops = [
        {"op": "replace", "pattern": "homme", "replace": "garçon", "scope": "text", "regex": False},
        {"op": "replace", "pattern": "garçon", "replace": "enfant", "scope": "text", "regex": False},
    ]
    files, counts = epubwork.replay(book, ops)
    assert "enfant" in body(files) and counts == [1, 1]
    files, counts = epubwork.replay(book, ops[:1])
    assert "garçon" in body(files)


def test_damage_to_markup_is_detected_against_the_original(book):
    files, _ = epubwork.replace(book, {"pattern": "</body>", "replace": "", "scope": "html", "regex": False})
    assert "OEBPS/c0.xhtml" in epubwork.broken_by_work(book, files)
    assert epubwork.broken_by_work(book, book) == {}


def test_dump_writes_a_valid_epub(book, tmp_path):
    out = tmp_path / "out.epub"
    epubwork.dump(book, out)
    with zipfile.ZipFile(out) as z:
        assert z.namelist()[0] == "mimetype" and z.getinfo("mimetype").compress_type == zipfile.ZIP_STORED
        assert z.testzip() is None
    assert epubwork.load(out) == book


def test_french_typography_never_inserts_spaces_inside_xml_entities():
    text = "Will &amp; Grace ! &eacute; &nbsp; &#233; &#xE9; Fin; suite"
    result, count = epubwork.nbsp_french(text)
    assert result == "Will &amp; Grace\u00a0! &eacute; &nbsp; &#233; &#xE9; Fin\u00a0; suite"
    assert count == 2
