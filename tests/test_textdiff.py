import zipfile
from pathlib import Path

from biblio import textdiff

CONTAINER = (
    '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
    '<rootfile full-path="c.opf" media-type="application/oebps-package+xml"/></rootfiles></container>'
)


def make(path: Path, chapters: list[list[str]]) -> Path:
    items = "".join(
        f'<item id="c{i}" href="c{i}.xhtml" media-type="application/xhtml+xml"/>' for i in range(len(chapters))
    )
    refs = "".join(f'<itemref idref="c{i}"/>' for i in range(len(chapters)))
    opf = (
        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f"<dc:title>T</dc:title></metadata><manifest>{items}</manifest><spine>{refs}</spine></package>"
    )
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", CONTAINER)
        z.writestr("c.opf", opf)
        for i, paras in enumerate(chapters):
            z.writestr(f"c{i}.xhtml", "<html><body>" + "".join(f"<p>{p}</p>" for p in paras) + "</body></html>")
    return path


def test_same_text_in_another_packaging_is_identical_whatever_the_quotes(tmp_path):
    a = make(tmp_path / "a.epub", [["Chapitre un", "Il dit : « l'ombre » — puis partit."], ["Fin du livre"]])
    b = make(tmp_path / "b.epub", [["Chapitre un", 'Il dit : "l’ombre" – puis partit.', "Fin du livre"]])
    r = textdiff.compare(a, b)
    assert r["similarity"] == 1.0 and r["differences"] == []


def test_differences_name_what_each_copy_has_alone_and_where(tmp_path):
    common = ["Premier paragraphe du livre, assez long pour compter.", "Deuxième paragraphe du livre."]
    a = make(tmp_path / "a.epub", [["Prologue", *common], ["Épilogue", "Texte final."]])
    b = make(tmp_path / "b.epub", [["Prologue", *common]])
    r = textdiff.compare(a, b)
    assert r["counts"] == {"changed": 0, "only_a": 1, "only_b": 0}
    assert r["differences"][0]["a"].startswith("Épilogue") and r["differences"][0]["a_where"] == "Épilogue"
    assert 0.5 < r["similarity"] < 1 and r["only_a_words"] == 3
    assert [s["title"] for s in r["a"]["sections"]] == ["Prologue", "Épilogue"] and r["b"]["words"] == 13


def test_a_changed_paragraph_is_listed_with_both_versions(tmp_path):
    a = make(tmp_path / "a.epub", [["Titre", "Il faisait beau ce matin-là."]])
    b = make(tmp_path / "b.epub", [["Titre", "Il faisait gris ce matin-là."]])
    d = textdiff.compare(a, b)["differences"]
    assert len(d) == 1 and d[0]["kind"] == "changed" and "beau" in d[0]["a"] and "gris" in d[0]["b"]


def test_only_the_changed_words_are_flagged_and_the_rest_is_cut_short(tmp_path):
    long = " ".join(f"mot{i}" for i in range(40))
    a = make(tmp_path / "a.epub", [["Titre", f"{long} Behemoth gris fin {long}"]])
    b = make(tmp_path / "b.epub", [["Titre", f"{long} Behemoth beau fin {long}"]])
    d = textdiff.compare(a, b)["differences"][0]
    flagged_a = [t for t, on in d["a_parts"] if on]
    flagged_b = [t for t, on in d["b_parts"] if on]
    assert flagged_a == ["gris"] and flagged_b == ["beau"]
    assert d["a_parts"][0] == ["…", False] and d["a_parts"][-1] == ["…", False]
