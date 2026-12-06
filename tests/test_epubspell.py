import zipfile
from pathlib import Path

import pytest

from biblio import epubspell

SENTENCES = [
    "Le lendemain, la station était silencieuse depuis longtemps et personne ne répondait aux appels radio.",
    "Il ne pouvait rien faire, sinon attendre l’équipage et espérer que le retour serait bientôt décidé.",
    "— Très bien, dit-il, nous partirons demain matin avant que la lumière ne baisse sur le couloir.",
    "Elle regardait les étoiles par la grande fenêtre en pensant à tout ce qu’il restait à faire aujourd’hui.",
    "C’est-à-dire que personne n’avait vraiment compris pourquoi ils étaient revenus si tard de la ville.",
    "Au bout d’une heure, le vaisseau quitta enfin le port et glissa lentement vers les montagnes de l’est.",
]


def make_book(path: Path, paragraphs: list[str], per_chapter: int = 40) -> Path:
    """A synthetic EPUB: paragraphs are given as inner markup of <p>."""
    chapters = [paragraphs[i : i + per_chapter] for i in range(0, len(paragraphs), per_chapter)] or [[]]
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
            '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        items = "".join(
            f'<item id="c{i}" href="c{i}.xhtml" media-type="application/xhtml+xml"/>' for i in range(len(chapters))
        )
        refs = "".join(f'<itemref idref="c{i}"/>' for i in range(len(chapters)))
        z.writestr(
            "OEBPS/content.opf",
            f'<package xmlns="http://www.idpf.org/2007/opf" version="2.0"><manifest>{items}</manifest>'
            f"<spine>{refs}</spine></package>",
        )
        for i, chapter in enumerate(chapters):
            body = "".join(f"<p>{p}</p>" for p in chapter)
            z.writestr(
                f"OEBPS/c{i}.xhtml",
                f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>rnilitaire</title></head>'
                f"<body><h1>Chapitre {i + 1}</h1>{body}</body></html>",
            )
    return path


def filler(n: int) -> list[str]:
    return [SENTENCES[i % len(SENTENCES)] for i in range(n)]


def suspects(path: Path) -> dict[str, dict]:
    return {s["word"]: s for s in epubspell.analyze(path)["suspects"]}


def test_a_misread_word_is_flagged_with_its_correction_but_a_repeated_name_is_not(tmp_path: Path):
    paragraphs = filler(60)
    paragraphs += [f"Joshua regardait Kingsley, puis Joshua se tut pour la {i}e fois." for i in range(30)]
    paragraphs += ["Le rnilitaire attendait devant la porte du couloir.", "Ils étaient fatigués de cette longue route."]
    found = suspects(make_book(tmp_path / "a.epub", paragraphs))
    assert "rnilitaire" in found
    assert found["rnilitaire"]["suggestions"][0] == {"word": "militaire", "why": "ocr"}
    assert "Joshua" not in found and "Kingsley" not in found
    assert not {"aujourd", "hui", "C", "est", "dire", "l", "3e", "1er"} & set(found)  # elisions and compounds are fine


@pytest.mark.parametrize(
    ("bad", "good", "why"),
    [
        ("equipage", "équipage", "accent"),
        ("cIignotait", "clignotait", "ocr"),
        ("rnaintenant", "maintenant", "ocr"),
        ("vvagon", "wagon", "ocr"),
        ("0rdinateur", "ordinateur", "ocr"),
        ("1umière", "lumière", "ocr"),
        ("meilleurs", None, None),
    ],
)
def test_ocr_confusions_give_the_dictionary_word(tmp_path: Path, bad: str, good: str | None, why: str | None):
    found = suspects(make_book(tmp_path / "a.epub", [*filler(30), f"Ils parlaient du {bad} sans fin."]))
    if good is None:
        assert bad not in found  # a real word is left alone
        return
    assert found[bad]["suggestions"][0] == {"word": good, "why": why}


def test_capital_i_for_l_is_fixed_and_capitalised_only_at_the_start_of_a_sentence(tmp_path: Path):
    paragraphs = [*filler(40), "Ie vaisseau et Ia station.", "Elle ferma Ia porte. Ie jour se levait."]
    found = suspects(make_book(tmp_path / "a.epub", paragraphs))
    assert found["Ie"]["suggestions"][0]["word"] == "le" and found["Ia"]["suggestions"][0]["word"] == "la"
    text = "Ie vaisseau. Elle ferma Ia porte. Ie jour"
    assert epubspell.corrected_text(text, {"Ie": "le", "Ia": "la"}) == "Le vaisseau. Elle ferma la porte. Le jour"


def test_spaces_around_apostrophes_and_split_words_are_found(tmp_path: Path):
    paragraphs = [*filler(40), "Il vit l 'homme près de la porte.", "Il 'y avait un mili taire sur le gratte- ciel."]
    found = suspects(make_book(tmp_path / "a.epub", paragraphs))
    assert found["l '"]["kind"] == "space"
    assert found["l '"]["suggestions"][0]["word"] == "l'"  # the book's own apostrophe is kept
    assert [s["word"] for s in found["Il '"]["suggestions"]][:1] == ["Il n'"]
    assert found["mili taire"]["suggestions"][0] == {"word": "militaire", "why": "coupure"}
    assert [x["word"] for x in found["gratte- ciel"]["suggestions"]] == ["gratte-ciel"]
    assert "mili" not in found and "taire" not in found  # the halves are not reported twice


def test_numbers_roman_numerals_and_acronyms_are_not_misspellings(tmp_path: Path):
    paragraphs = [*filler(40), "En 1914, le XIXe siècle finit à 15h avec la NASA et le 2e régiment du Ier corps."]
    assert not suspects(make_book(tmp_path / "a.epub", paragraphs))


def test_an_unknown_word_repeated_many_times_is_the_books_own_vocabulary(tmp_path: Path):
    paragraphs = [*filler(40)] + ["Le xénomorphe rôdait."] * 8 + ["Un zorglub étrange passa."]
    found = suspects(make_book(tmp_path / "a.epub", paragraphs))
    assert "xénomorphe" not in found  # eight occurrences
    assert "zorglub" in found and found["zorglub"]["count"] == 1  # a single occurrence is a candidate


def test_each_suspect_carries_contexts_and_exact_positions(tmp_path: Path):
    path = make_book(tmp_path / "a.epub", [*filler(5), "Le rnilitaire attendait."])
    result = epubspell.analyze(path)
    s = result["suspects"][0]
    d, p, start, end = s["occurrences"][0]
    raw = dict(epubspell.read_documents(path))[result["docs"][d]]
    assert epubspell.parse_paragraphs(raw)[p].text[start:end] == "rnilitaire"
    assert s["contexts"][0]["before"].endswith("Le ") and s["contexts"][0]["after"].startswith(" attendait")


def test_rewriting_touches_text_nodes_only_even_across_inline_tags():
    raw = (
        '<html><head><title>rnilitaire</title></head><body><p class="rnilitaire" title="rnilitaire">'
        "Un <i>rni</i>litaire &amp; son ami.</p><p>Fin</p></body></html>"
    )
    paragraph = epubspell.parse_paragraphs(raw)[0]
    assert paragraph.text == "Un rnilitaire & son ami."
    new = epubspell.corrected_text(paragraph.text, {"rnilitaire": "militaire"})
    out = epubspell.rewrite_document(raw, {0: new})
    assert out == (
        '<html><head><title>rnilitaire</title></head><body><p class="rnilitaire" title="rnilitaire">'
        "Un <i>mi</i>litaire &amp; son ami.</p><p>Fin</p></body></html>"
    )


def test_a_paragraph_can_be_rewritten_by_hand_and_other_paragraphs_stay_byte_identical():
    raw = "<body><p>Un <b>mot</b> faux.</p>\n<p>Autre &eacute;l&eacute;ment.</p></body>"
    out = epubspell.rewrite_document(raw, {0: "Un mot juste, vraiment."})
    assert out == "<body><p>Un <b>mot</b> juste, vraiment.</p>\n<p>Autre &eacute;l&eacute;ment.</p></body>"
    assert epubspell.rewrite_document(raw, {0: "Un mot faux."}) == raw


def test_text_with_markup_characters_is_escaped_when_written_back():
    out = epubspell.rewrite_document("<body><p>a b</p></body>", {0: "a < b & c"})
    assert out == "<body><p>a &lt; b &amp; c</p></body>"


def test_corrections_replay_on_the_original_without_touching_it(tmp_path: Path):
    src = make_book(tmp_path / "a.epub", [*filler(3), "Le rnilitaire et le rnilitaire."])
    before = src.read_bytes()
    corrections = [{"op": "word", "old": "rnilitaire", "new": "militaire"}]
    dst = tmp_path / "out" / "b.epub"
    assert epubspell.write_corrected(src, dst, corrections) == 1
    assert src.read_bytes() == before
    out = "".join(raw for _, raw in epubspell.read_documents(dst))
    assert "militaire et le militaire" in out and "<title>rnilitaire</title>" in out
    with zipfile.ZipFile(dst) as z:
        assert z.namelist()[0] == "mimetype" and z.getinfo("mimetype").compress_type == zipfile.ZIP_STORED


def test_merge_paragraphs_preserves_italic_links_anchors_and_trims_the_join():
    from xml.etree import ElementTree as ET

    raw = '<html><body><p id="first">  Un <i>mot </i></p>\n<p id="second"><b> suivant</b> et <a href="#first">lien</a>. </p><p>Fin.</p></body></html>'
    merged = epubspell.merge_paragraphs(raw, [0, 1])
    root = ET.fromstring(merged)
    assert len(root.findall(".//p")) == 2
    assert "".join(root.find(".//p").itertext()) == "Un mot suivant et lien."
    assert root.find(".//p/i").text == "mot"
    assert root.find(".//p/span").get("id") == "second"
    assert root.find(".//p/a").get("href") == "#first"
    assert "<p>Fin.</p>" in merged


@pytest.mark.parametrize(
    "raw,indices",
    [
        ("<html><body><h1>Titre</h1><p>Texte.</p></body></html>", [0, 1]),
        ("<html><body><p>Un</p><hr/><p>Deux</p></body></html>", [0, 1]),
        ("<html><body><p>Un</p><p>Deux</p><p>Trois</p></body></html>", [0, 2]),
    ],
)
def test_merging_cannot_erase_titles_scene_breaks_or_unselected_paragraphs(raw, indices):
    with pytest.raises(ValueError):
        epubspell.merge_paragraphs(raw, indices)


def test_merging_two_lines_of_the_same_html_paragraph_cannot_duplicate_its_content():
    raw = '<html><body><p>Un<br/>Deux</p><p>Trois</p></body></html>'
    with pytest.raises(ValueError,match='même paragraphe'):
        epubspell.merge_paragraphs(raw,[0,1])
