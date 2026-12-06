from pathlib import Path

from biblio.ti_index import describe, read_index

PAGE = """<html><body>Volume AF 1 - Math&eacute;matiques<br>
¨ A100<br>Topologie<br>11-1993<br>¨ A101<br>Analyse fonctionnelle<br>02-1994<br></body></html>"""


def make_index(tmp_path: Path) -> Path:
    vol = tmp_path / "af" / "af1"
    vol.mkdir(parents=True)
    (tmp_path / "af" / "af.htm").write_bytes(b"<html>Techniques de l'Ing\xe9nieur - AF - SCIENCES FONDAMENTALES</html>")
    (vol / "af1.htm").write_bytes(PAGE.encode("latin-1", "replace"))
    return tmp_path


def test_index_gives_title_year_and_shelf(tmp_path: Path):
    index = read_index(make_index(tmp_path))
    found = describe("a100", index)
    assert found["title"] == "Topologie (A100)"
    assert found["year"] == 1993
    assert found["category"].startswith("Documentation/Techniques-ingenieur/AF - ")
    assert found["category"].count("/") == 3  # the shelf keeps its levels


def test_suffix_and_unknown_codes(tmp_path: Path):
    index = read_index(make_index(tmp_path))
    assert describe("a101doc", index)["title"] == "Analyse fonctionnelle (A101, documentation)"
    assert describe("z9999", index) is None
