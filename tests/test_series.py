from biblio.series import SeriesInfo, find_numbered_series, parse, resolve

HAM = "hamilton p"


def test_series_number_title_between_dashes():
    assert parse("L'étoile de Pandore - 01 - Pandore abusée", "Peter F. Hamilton") == SeriesInfo(
        "L'étoile de Pandore", 1, "Pandore abusée"
    )
    assert parse("Les vampires de Manhattan - 2 - Les sang bleu") == SeriesInfo(
        "Les vampires de Manhattan", 2, "Les sang bleu"
    )


def test_tome_glued_to_the_series_name_and_author_in_the_middle():
    assert parse("L'Etoile de Pandore T1 - Pandore abusee") == SeriesInfo("L'Etoile de Pandore", 1, "Pandore abusee")
    got = parse("Resistance - Peter F. Hamilton - L'aube de la nuit - 5", "Hamilton, Peter F.")
    assert got == SeriesInfo("L'aube de la nuit", 5, "Resistance")


def test_brackets_give_an_unreliable_number():
    got = parse("[L'aube de la nuit 1] Consolidation")
    assert got == SeriesInfo("L'aube de la nuit", 1, "Consolidation", reliable=False)


def test_plain_titles_are_not_series():
    for t in ("Dune", "Windows 10 - Guide complet", "Les misérables - Tome", "Partie 1"):
        assert parse(t).series is None


def test_numbered_titles_need_two_volumes():
    found = find_numbered_series(["La grande route du Nord 1", "La grande route du Nord 2", "Windows 10"])
    assert found == {
        "La grande route du Nord 1": ("La grande route du Nord", 1),
        "La grande route du Nord 2": ("La grande route du Nord", 2),
    }


def test_variants_of_a_volume_end_up_with_one_title_and_the_same_series():
    books = [
        (
            HAM,
            "Peter F. Hamilton",
            "L'aube de la nuit - 1 - Rupture dans le réel - Emergence",
            "Romans/Science-fiction",
            None,
        ),
        (HAM, "Peter F. Hamilton", "Emergence", "Romans/Science-fiction", None),
        (
            HAM,
            "Peter F. Hamilton",
            "L'Aube de la nuit - 2 - Rupture dans le réel - Expansion",
            "Romans/Science-fiction",
            None,
        ),
        (
            HAM,
            "Peter F. Hamilton",
            "[L'aube de la nuit 1] Consolidation",
            "Romans/Science-fiction",
            None,
        ),  # wrong number
        (
            HAM,
            "Peter F. Hamilton",
            "L'aube de la nuit - 3 - L'alchimiste du neutronium - Consolidation",
            "Romans/Science-fiction",
            None,
        ),
    ]
    got = resolve(books)
    assert got[0] == got[1] and got[0].index == 1 and got[0].title == "Rupture dans le réel - Emergence"
    assert {g.series for g in got} == {"L'aube de la nuit"}  # one spelling of the series
    assert got[3].title == "L'alchimiste du neutronium - Consolidation" and got[3].index == 3


def test_a_wrong_bracket_number_loses_its_number_when_it_collides():
    books = [
        (HAM, "P. Hamilton", "L'aube de la nuit - 1 - Emergence", "Romans/Science-fiction", None),
        (HAM, "P. Hamilton", "[L'aube de la nuit 1] Consolidation", "Romans/Science-fiction", None),
    ]
    got = resolve(books)
    assert got[0].index == 1 and got[1].index is None


def test_only_novels_and_comics_are_parsed():
    assert resolve([("x", "X", "Guide - 1 - Intro", "Informatique/Python", None)])[0].series is None


def test_series_found_in_the_file_name_when_the_title_comes_from_epub_metadata():
    books = [(HAM, "Peter F. Hamilton", "Mindstar", "Romans/Science-fiction", "Greg Mandel - 1 - Mindstar")]
    assert resolve(books)[0] == SeriesInfo("Greg Mandel", 1, "Mindstar")


def test_generic_series_names_and_tome_words_are_tidied():
    assert parse("Quentin Margon Tome - 2 - Les proies") == SeriesInfo("Quentin Margon", 2, "Les proies")
    assert parse("Nouvelles - 12 - Le robot").series is None


def test_an_intermediate_volume_keeps_its_decimal():
    from biblio.series import number, volume_prefix

    assert parse("Les Annales - 2.5 - Interlude") == SeriesInfo("Les Annales", 2.5, "Interlude")
    assert parse("Les Annales - 2,5 - Interlude").index == 2.5
    assert parse("Les Annales - 3 - Suite").index == 3 and isinstance(parse("Les Annales - 3 - Suite").index, int)
    assert number("4.2500000001") == 4.25 and number("x") is None and number(-1) is None
    assert [volume_prefix(n) for n in (2, 2.5, 10, 10.25)] == ["02", "02.5", "10", "10.25"]
