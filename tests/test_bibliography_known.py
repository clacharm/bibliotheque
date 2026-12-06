import sqlite3

from biblio import bibliography, series


def work(i, title, series_name=None, index=None):
    key = f"colfer e|{series.fold(series_name)}" if series_name else None
    return {"id": i, "title": title, "series": series_name, "series_index": index, "series_key": key, "year": None}


ENTRIES = [
    {"title": "Artemis Fowl", "series": "Artemis Fowl", "series_index": 1, "year": 2001},
    {"title": "Artemis Fowl : l'incident de l'Arctique", "series": "Artemis Fowl", "series_index": 2, "year": 2002},
    {"title": "Le Code éternité", "series": "Artemis Fowl", "series_index": 3, "year": 2003},
]


def test_a_recognised_book_missing_from_its_series_is_flagged_with_the_values_to_apply():
    owned = [work(1, "Artemis Fowl"), work(2, "Artemis Fowl : l'incident de l'Arctique", "Artemis Fowl", 2)]
    result = bibliography.build(owned, ENTRIES)
    items = {i["work"]["id"]: i for g in result["series"] for i in g["items"] if i["kind"] == "owned"}
    assert items[1]["known"]["fields"] == ["series", "series_index"] and items[1]["known"]["series"] == "Artemis Fowl"
    assert items[1]["known"]["series_index"] == 1
    assert items[2]["known"] is None  # already in the series with the right number


def test_a_wrong_or_missing_volume_number_is_flagged_but_keeps_the_book_s_series():
    owned = [work(3, "Le Code éternité", "L'Artemis Fowl de Cédric", 9)]
    items = bibliography.build(owned, ENTRIES)["series"][0]["items"]
    known = next(i["known"] for i in items if i["kind"] == "owned")
    assert known["fields"] == ["series_index"] and known["series"] == "L'Artemis Fowl de Cédric"
    assert known["series_index"] == 3


def test_books_without_a_bibliography_series_are_not_flagged():
    result = bibliography.build([work(4, "Cendrillon")], [{"title": "Cendrillon", "series": None}])
    assert result["alone"][0]["known"] is None


def test_a_series_set_by_hand_joins_the_detected_series_of_the_same_name():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE works (id INTEGER PRIMARY KEY, series_key TEXT)")
    db.executemany(
        "INSERT INTO works(series_key) VALUES (?)",
        [("colfer e|artemis fowl",), ("colfer e|artemis fowl",), ("~|artemis fowl",), ("~|autre",), (None,)],
    )
    series.unify_series_keys(db)
    assert [r[0] for r in db.execute("SELECT series_key FROM works ORDER BY id")] == [
        "colfer e|artemis fowl", "colfer e|artemis fowl", "colfer e|artemis fowl", "~|autre", None,
    ]  # fmt: skip
    db.execute("INSERT INTO works(series_key) VALUES ('hamilton p|artemis fowl')")  # two authors, one name: left alone
    db.execute("INSERT INTO works(series_key) VALUES ('~|artemis fowl')")
    series.unify_series_keys(db)
    assert db.execute("SELECT series_key FROM works WHERE id = 7").fetchone()[0] == "~|artemis fowl"
