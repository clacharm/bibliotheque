import re

import pytest

from biblio import bulk_regex as br


def run(pattern: str, text: str, **kw):
    return br.apply(br.compile_pattern(pattern, **kw), text)


def test_named_groups_fill_the_fields_whether_named_in_english_or_french():
    m = run(r"^(?P<titre>.+?) - (?P<auteur>[^-]+)$", "Terrain de chasse - Patricia Briggs")
    assert m.fields == {"title": "Terrain de chasse", "author": "Patricia Briggs"}
    m = run(r"^(?P<series>.+?) (?P<volume>\d+) - (?P<title>.+)$", "Perry Rhodan 160 - Le Monde")
    assert m.fields == {"series": "Perry Rhodan", "series_index": 160, "title": "Le Monde"}


def test_values_are_converted_to_what_the_field_holds():
    assert run(r"(?P<tome>[IVXL]+)\b", "Livre VI").fields == {"series_index": 6}  # roman numerals
    assert run(r"\((?P<annee>[^)]*)\)", "Dune (édité en 1970)").fields == {"year": 1970}
    assert run(r"(?P<isbn>[\d-]+)", "978-2-221-03123-4").fields == {"isbn": "9782221031234"}
    assert run(r"(?P<year>\d+)", "12").fields == {}  # not a year: left out rather than guessed
    assert run(r"(?P<titre>.+)", "  Le_Petit_Prince_ ").fields == {"title": "Le Petit Prince"}


def test_case_is_ignored_unless_asked_otherwise():
    assert run(r"(?P<auteur>HERBERT)", "frank herbert") is not None
    assert run(r"(?P<auteur>HERBERT)", "frank herbert", ignore_case=False) is None


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("", "vide"),
        ("(?P<titre>.+", "parenthèse ( n'est pas refermée"),
        ("(?P<titre>.+))", "parenthèse ) ne correspond"),
        ("*abc(?P<a>x)", "ne suit rien"),
        ("[abc(?P<a>x)", "crochet"),
        (r".+ - .+", "Aucun groupe nommé"),
        ("x" * 500, "trop long"),
    ],
)
def test_a_wrong_pattern_is_explained_in_french(pattern, expected):
    with pytest.raises(br.PatternError, match=re.escape(expected)):
        br.compile_pattern(pattern)


def test_unknown_group_names_are_reported_not_silently_used():
    rx = br.compile_pattern(r"(?P<titre>.+) - (?P<machin>.+)")
    assert br.unknown_groups(rx) == ["machin"]
    assert br.apply(rx, "A - B").fields == {"title": "A"}


def test_the_source_is_the_title_or_the_file_name_with_underscores_read_as_spaces():
    assert br.source_text("title", "Mon titre", "fichier_x") == "Mon titre"
    assert br.source_text("filename", "Mon titre", "Terrain_de_chasse-Patricia_Briggs") == "Terrain de chasse-Patricia Briggs"
    assert br.source_text("filename", "t", "a_b", underscores=False) == "a_b"
    assert len(br.source_text("title", "x" * 5000, None)) == br.MAX_TEXT


def test_every_ready_made_pattern_matches_its_own_example():
    for label, pattern, example in br.TEMPLATES:
        m = run(pattern, example)
        assert m is not None and m.fields, label
