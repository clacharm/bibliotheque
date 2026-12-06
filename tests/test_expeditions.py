from biblio.expeditions import parse


def test_expedition_title_and_year():
    assert parse("1977-10-Crete") == {"title": "Expédition Crete 1977 (n° 10)", "year": 1977}
    assert parse("1992-01-bis-Abkhasie") == {"title": "Expédition Abkhasie 1992 (n° 1 bis)", "year": 1992}
    assert parse("2007-33-Siera de Beza")["title"] == "Expédition Siera de Beza 2007 (n° 33)"


def test_other_names_are_left_alone():
    assert parse("1963-06-20 Midi Libre") is None  # a full date: a press cutting
    assert parse("1977-17-ocr") is None
    assert parse("Les cavernes") is None


def test_ocr_suffix_is_dropped():
    assert parse("2014-23-Ethiopie.ocr")["title"] == "Expédition Ethiopie 2014 (n° 23)"
