import pytest

from biblio import findreplace, translate
from biblio.findreplace import Query


def test_the_shown_text_maps_back_to_the_stored_markup():
    plain, starts, ends = findreplace.text_map("Il dit <i>non</i> &amp; part.<br/>Fin")
    assert plain == "Il dit non & part.\nFin"
    a, b = plain.index("&"), plain.index("&") + 1
    assert "Il dit <i>non</i> &amp; part.<br/>Fin"[starts[a] : ends[b - 1]] == "&amp;"


@pytest.mark.parametrize(
    ("query", "text", "found"),
    [
        (Query("holden"), "Holden et holden", ["Holden", "holden"]),
        (Query("holden", case=True), "Holden et holden", ["holden"]),
        (Query("eleve", accents=True), "L'élève lève", ["élève"]),
        (Query("élève"), "L'eleve", []),
        (Query("Holden !"), "Holden !", ["Holden !"]),  # any space matches a narrow no-break space
        (Query("l'eau"), "l’eau", ["l’eau"]),  # and a straight apostrophe the curly one
        (Query("an", word=True), "an, ans, Jean, l'an", ["an", "an"]),
        (Query(r"\d+ ans", regex=True), "Il a 32 ans", ["32 ans"]),
        (Query("a.b"), "a.b axb", ["a.b"]),  # not a regular expression unless asked
    ],
)
def test_what_a_search_finds(query, text, found):
    assert [plain[s:e] for plain, s, e, _ in findreplace.matches(text, query)] == found


def test_a_bad_query_is_refused():
    with pytest.raises(translate.TranslateError):
        findreplace.pattern(Query(""))
    with pytest.raises(translate.TranslateError):
        findreplace.pattern(Query("(", regex=True))
    with pytest.raises(translate.TranslateError):
        findreplace.replaced("ab", Query("(a)", regex=True), r"\2")


def test_a_replacement_keeps_the_markup_around_and_the_groups_of_the_original():
    text = "Il vit <i>Ilus</i> &amp; Naomi."
    assert findreplace.replaced(text, Query("ilus"), "Ilos") == ("Il vit <i>Ilos</i> &amp; Naomi.", 1)
    swap = Query(r"(\w+) & (\w+)", regex=True)
    assert findreplace.replaced(text, swap, r"\2 & \1") == ("Il vit <i>Naomi &amp; Ilus</i>.", 1)
    # accents ignored to find, the original's own letters given back by a group
    assert findreplace.replaced("Élle", Query(r"(e)lle", regex=True, accents=True), r"\1x") == ("Éx", 1)
    assert findreplace.replaced("a x b", Query("x"), "<b> & ligne\nsuite") == ("a &lt;b&gt; &amp; ligne<br/>suite b", 1)


def test_only_the_chosen_matches_are_replaced():
    assert findreplace.replaced("a a a", Query("a"), "b", keep=lambda s: s != 2) == ("b a b", 2)
