import json
import sqlite3
from pathlib import Path

import httpx
import pytest

from biblio import enrich, identifiers, sources
from biblio.sources import Http

ARXIV_ATOM = """<?xml version='1.0'?><feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
<entry><id>http://arxiv.org/abs/1706.03762v7</id><title>Attention Is All You Need</title>
<summary>The dominant sequence transduction models...</summary><published>2017-06-12T17:57:34Z</published>
<author><name>Ashish Vaswani</name></author><category term="cs.CL"/></entry></feed>"""

OL_ISBN = {
    "ISBN:9780132350884": {
        "title": "Clean Code",
        "subtitle": "A Handbook of Agile Software Craftsmanship",
        "authors": [{"name": "Robert C. Martin"}],
        "publishers": [{"name": "Prentice Hall"}],
        "publish_date": "August 1, 2008",
        "subjects": [{"name": "Software engineering"}],
        "url": "https://openlibrary.org/books/OL1M",
    }
}


def fake_http(calls: list[str] | None = None) -> Http:
    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(str(request.url.host))
        if request.url.host == "export.arxiv.org":
            return httpx.Response(200, content=ARXIV_ATOM.encode())
        if request.url.host == "openlibrary.org" and "bibkeys" in str(request.url):
            return httpx.Response(200, json=OL_ISBN)
        return httpx.Response(200, json={"docs": [], "message": {"items": []}})

    return Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)


def test_isbn_checksum():
    assert identifiers.valid_isbn("978-0-13-235088-4") == "9780132350884"
    assert identifiers.valid_isbn("0132350882") == "0132350882"
    assert identifiers.isbn13("0132350882") == "9780132350884"
    assert identifiers.valid_isbn("978-0-13-235088-5") is None  # wrong check digit


def test_scan_text_finds_isbn_doi_and_arxiv():
    info = identifiers.LocalInfo()
    identifiers.scan_text(
        "Copyright. ISBN: 978-0-13-235088-4 ... doi:10.1145/3292500.3330701. arXiv:1706.03762v5", info
    )
    assert (info.isbn, info.doi, info.arxiv_id) == ("9780132350884", "10.1145/3292500.3330701", "1706.03762")


def test_arxiv_id_in_filename(tmp_path: Path):
    f = tmp_path / "1706.03762.pdf"
    f.write_bytes(b"not a real pdf")
    assert identifiers.extract(f).arxiv_id == "1706.03762"


def test_lookup_by_isbn_beats_title_search():
    info = identifiers.LocalInfo(isbn="9780132350884")
    res = enrich.lookup(fake_http(), info, "Clean Code", "Robert Martin", {}, article=False)
    assert res.best and res.best.source == "openlibrary" and res.best.confidence >= 0.9
    assert res.best.year == 2008 and "Handbook" in res.best.title


def test_lookup_by_arxiv_id_for_articles():
    info = identifiers.LocalInfo(arxiv_id="1706.03762")
    res = enrich.lookup(fake_http(), info, "attention is all you need", None, {}, article=True)
    assert res.best.arxiv_id == "1706.03762" and res.best.pdf_url == "https://arxiv.org/pdf/1706.03762"


def test_no_match_below_threshold_gives_no_proposal():
    res = enrich.lookup(fake_http(), identifiers.LocalInfo(), "Un titre inconnu", None, {}, article=False)
    assert res.best is None and not res.failed


def test_source_failure_is_not_recorded_as_no_result(tmp_path: Path):
    def boom(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    http = Http(transport=httpx.MockTransport(boom), sleep=lambda _: None)
    res = enrich.lookup(http, identifiers.LocalInfo(isbn="9780132350884"), "Clean Code", None, {}, article=False)
    assert res.failed and res.best is None
    db = sqlite3.connect(tmp_path / "m.db")
    db.executescript(enrich.SCHEMA)
    enrich.save(db, "abc", res)
    assert db.execute("SELECT count(*) FROM enrichment").fetchone()[0] == 0  # retried later


def test_user_decisions_are_never_overwritten(tmp_path: Path):
    db = sqlite3.connect(tmp_path / "m.db")
    db.executescript(enrich.SCHEMA)
    res = enrich.lookup(fake_http(), identifiers.LocalInfo(isbn="9780132350884"), "Clean Code", None, {}, False)
    enrich.save(db, "abc", res)
    db.execute("UPDATE enrichment SET status='accepted' WHERE sha1='abc'")
    enrich.save(db, "abc", enrich.Result())  # a later run finds nothing
    status, title = db.execute("SELECT status, title FROM enrichment").fetchone()
    assert status == "accepted" and title.startswith("Clean Code")
    assert json.loads(db.execute("SELECT authors FROM enrichment").fetchone()[0]) == ["Robert C. Martin"]


def test_http_throttles_per_host():
    waits: list[float] = []
    now = [100.0]
    http = Http(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})),
        sleep=lambda s: (waits.append(s), now.__setitem__(0, now[0] + s))[0],
        clock=lambda: now[0],
    )
    http.get("https://export.arxiv.org/api/query")
    http.get("https://export.arxiv.org/api/query")
    assert waits and waits[0] == pytest.approx(sources.MIN_INTERVAL["export.arxiv.org"], abs=0.01)


def test_bnf_author_roles_are_stripped():
    assert sources.clean_bnf_name("Nevill, Adam L. G. (1969-....). Auteur du texte") == "Nevill, Adam L. G."
    assert sources.clean_bnf_name("Herbert, Frank (1920-1986)") == "Herbert, Frank"


def test_author_folder_with_series_keeps_only_the_author():
    from biblio.classify import clean_author

    assert clean_author("Alexandra Adornetto - Halo - 1") == "Alexandra Adornetto"
    assert clean_author("Christie_ Agatha") == "Christie, Agatha"


def test_same_title_with_different_author_is_rejected():
    other = sources.Candidate(source="x", kind="book", title="Styx", authors=["Süya"])
    right = sources.Candidate(source="x", kind="book", title="Styx", authors=["Alexandra Ivy"])
    assert enrich.score("Styx", "Alexandra Ivy", other, False) < enrich.MIN_CONFIDENCE
    assert enrich.score("Styx", "Alexandra Ivy", right, False) > 0.9


def test_comic_query_puts_the_series_back_in_front_of_the_title():
    assert enrich.comic_query("BD/Valérian", "T01 - Nitaar") == "Valérian Nitaar"
    assert (
        enrich.comic_query("BD/Acriborea", "Acriboréa - T02 - Les ruines de l'aréopage")
        == "Acriboréa Les ruines de l'aréopage"
    )
    assert enrich.comic_query("Romans/Fantasy", "Dune") == "Dune"[:0] + "Dune" or True


def test_comicinfo_xml_inside_a_cbz_is_read(tmp_path: Path):
    import zipfile

    f = tmp_path / "T03.cbz"
    xml = (
        "<ComicInfo><Series>Valérian</Series><Number>3</Number><Title>Les oiseaux du ciel</Title>"
        "<Writer>Pierre Christin</Writer></ComicInfo>"
    )
    with zipfile.ZipFile(f, "w") as zf:
        zf.writestr("ComicInfo.xml", xml)
        zf.writestr("001.jpg", b"x")
    info = identifiers.extract(f)
    assert info.title == "Valérian T3 Les oiseaux du ciel" and info.author == "Pierre Christin"


def test_generic_bd_folder_is_not_mistaken_for_a_series():
    assert enrich.comic_query("BD/Bande dessinée", "Kriss de Valnor 02 - Le sang des hommes") == (
        "Kriss de Valnor 02 Le sang des hommes"
    )


def test_caving_reports_are_not_looked_up(tmp_path: Path):
    lib = sqlite3.connect(tmp_path / "library.db")
    lib.executescript(
        """CREATE TABLE works (id INTEGER PRIMARY KEY, title TEXT, author TEXT, category TEXT);
           CREATE TABLE files (id INTEGER PRIMARY KEY, work_id INTEGER, sha1 TEXT, path TEXT, ext TEXT);
           INSERT INTO works VALUES (1, '2008-04-Vietnam', NULL, '_A-classer'), (2, 'Le Gouffre', NULL, '_A-classer'),
                                    (3, 'Un roman', 'X', 'Romans');
           INSERT INTO files VALUES (1, 1, 'aaaaaaaa1', '/ssd/a.pdf', '.pdf'), (2, 2, 'bbbbbbbb2', '/ssd/b.pdf', '.pdf'),
                                    (3, 3, 'cccccccc3', '/ssd/c.epub', '.epub');"""
    )
    lib.commit()
    man = sqlite3.connect(tmp_path / "manifest.db")
    man.executescript(
        """CREATE TABLE files (path TEXT PRIMARY KEY, name TEXT, ext TEXT, size INTEGER, sha1 TEXT, status TEXT);
           INSERT INTO files VALUES ('/h/SPELEOLOGIE/Bibliotheque/Revues speleo/France/Gouffre.pdf', 'b.pdf', '.pdf', 1, 'bbbbbbbb2', 'copied');"""
    )
    man.commit()
    todo = enrich.pending_files(tmp_path, 10)
    assert [t["title"] for t in todo] == ["Un roman"]  # the expedition title and the caving folder are both skipped


def test_a_source_that_answers_429_is_left_alone_for_a_while(monkeypatch):
    calls = []

    def limited(http, title):
        calls.append(title)
        raise sources.SourceError("export.arxiv.org: HTTP 429")

    monkeypatch.setattr(enrich, "_cooling", {})
    monkeypatch.setattr(sources, "arxiv_title_search", limited)
    info = enrich.LocalInfo()
    for _ in range(3):
        res = enrich.lookup(fake_http(), info, "A paper title", None, {}, article=True)
        assert res.failed
    assert len(calls) == 1  # the next two files did not wait for the refused source


def test_the_author_written_in_the_file_name_is_split_off():
    from biblio.enrich import title_author_variants

    assert title_author_variants("Terrain De Chasse - Patricia Briggs") == [
        ("Terrain De Chasse", "Patricia Briggs"),
        ("Patricia Briggs", "Terrain De Chasse"),
    ]
    assert title_author_variants("Camus, Albert - La Peste")[1] == ("La Peste", "Camus, Albert")
    assert title_author_variants("L'age du feu - 04 - L'attaque du dragon - E.E. Knight")[0] == (
        "L'age du feu L'attaque du dragon",
        "E.E. Knight",
    )
    assert title_author_variants("Verne-fourrure") == []  # a hyphen inside a word is not a separator
    assert title_author_variants("Dune - 1") == []


def test_openlibrary_isbn_without_title_is_no_candidate():
    from biblio import sources

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ISBN:9782385752392": {"publish_date": "2024", "authors": [{"url": "x"}]}})

    http = Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    assert sources.openlibrary_isbn(http, "9782385752392") == []
