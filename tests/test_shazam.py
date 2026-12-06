import json
import zipfile
from pathlib import Path

import httpx

from biblio import shazam
from biblio.sources import Http

SENTENCES = [
    "Le vieux phare dominait la baie depuis plus de deux siècles et personne ne savait plus qui l'avait bâti.",
    "Chaque matin le gardien montait lentement les marches usées pour allumer une lampe que nul bateau ne voyait.",
    "Les tempêtes d'automne arrachaient les volets du village et jetaient du sable jusque dans les cuisines.",
    "Il n'avait jamais quitté cette côte battue par les vents, ni désiré le faire, pas même au printemps.",
]


def epub_with(path: Path, sections: int = 12) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for i in range(sections):
            zf.writestr(f"OEBPS/ch{i:02d}.xhtml", f"<html><body><h1>{i}</h1><p>{SENTENCES[i % 4]}</p></body></html>")
    return path


def fake(handler) -> Http:
    return Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)


def test_passages_come_from_the_body_of_the_book(tmp_path):
    taken = shazam.passages(shazam.book_pages(epub_with(tmp_path / "b.epub")))
    assert len(taken) == 4
    assert all(len(p.split()) == shazam.WORDS for p in taken)
    assert all(any(p in s for s in SENTENCES) for p in taken)


def test_a_book_in_a_few_big_files_is_still_sampled_across_its_text(tmp_path):
    path = tmp_path / "big.epub"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("OEBPS/all.xhtml", "<p>" + " ".join(SENTENCES * 60) + "</p>")
    assert len(shazam.passages(shazam.book_pages(path))) == 4


def test_html_entities_are_decoded_in_passages(tmp_path):
    path = tmp_path / "e.epub"
    with zipfile.ZipFile(path, "w") as zf:
        for i in range(10):
            zf.writestr(f"OEBPS/c{i}.xhtml", "<p>" + SENTENCES[0].replace("et personne", "et&nbsp;personne") + "</p>")
    assert not any("&" in p or "\xa0" in p for p in shazam.passages(shazam.book_pages(path)))


def test_a_tiny_or_unreadable_book_gives_no_passage(tmp_path):
    assert shazam.passages(shazam.book_pages(epub_with(tmp_path / "short.epub", sections=3))) == []
    (tmp_path / "bad.pdf").write_bytes(b"not a pdf")
    assert shazam.book_pages(tmp_path / "bad.pdf") == []


def test_numbers_and_tables_are_not_taken_as_passages():
    assert shazam.passage_from("1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20.") is None
    assert shazam.passage_from("Un mot-\ncoupé en fin de ligne reste lisible quand on le recolle à la ligne suivante ici.")


def ol_hit(title, author):
    return {"_id": "ia123|x", "fields": {"meta_title": [title], "meta_creator": [author], "meta_year": [1999]}}


def test_the_book_found_for_most_passages_wins_over_a_book_that_quotes_one(tmp_path):
    book = epub_with(tmp_path / "b.epub")
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        hits = [ol_hit("Le Gardien du phare", "A. Auteur")]
        if calls["n"] == 1:
            hits.append(ol_hit("Essai sur les phares", "B. Critique"))  # quotes the first passage only
        return httpx.Response(200, json={"hits": {"hits": hits}})

    res = shazam.identify(fake(handler), book)
    assert res.best.title == "Le Gardien du phare" and res.best.authors == ["A. Auteur"]
    assert res.best.confidence == 0.9 and res.info.found["shazam"] == "4 extrait(s) sur 4"
    assert [c.title for c in res.alternatives] == ["Essai sur les phares"]


def test_one_lone_hit_is_only_a_lead(tmp_path):
    book = epub_with(tmp_path / "b.epub")
    answers = iter([[ol_hit("Citation", "X")], [], [], []])
    res = shazam.identify(fake(lambda r: httpx.Response(200, json={"hits": {"hits": next(answers)}})), book)
    assert res.best.title == "Citation" and res.best.confidence == 0.3


def test_google_books_is_asked_only_with_a_key(tmp_path):
    book = epub_with(tmp_path / "b.epub")
    hosts = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.host == "www.googleapis.com":
            body = {"items": [{"volumeInfo": {"title": "Le Gardien du phare", "authors": ["A. Auteur"]}}]}
            return httpx.Response(200, content=json.dumps(body))
        return httpx.Response(200, json={"hits": {"hits": []}})

    assert shazam.identify(fake(handler), book).best is None
    assert "www.googleapis.com" not in hosts
    res = shazam.identify(fake(handler), book, google_key="k")
    assert res.best.title == "Le Gardien du phare" and res.best.source == "googlebooks"


def test_a_quota_error_is_reported_instead_of_a_false_no_result(tmp_path):
    book = epub_with(tmp_path / "b.epub")
    res = shazam.identify(fake(lambda r: httpx.Response(429)), book, google_key="k")
    assert res.best is None and res.failed


def test_formats_without_text_are_left_alone(tmp_path):
    (tmp_path / "x.cbz").write_bytes(b"PK")
    assert shazam.identify(fake(lambda r: httpx.Response(500)), tmp_path / "x.cbz").best is None


def test_a_long_pdf_is_sampled_without_reading_every_page():
    from types import SimpleNamespace

    reads = []

    def page(i):
        def extract_text():
            reads.append(i)
            return SENTENCES[i % 4] + " "

        return SimpleNamespace(extract_text=extract_text)

    pages = shazam.PdfPages.__new__(shazam.PdfPages)  # a 1200-page book, without a real file
    pages.reader, pages.count, pages.cache = SimpleNamespace(pages=[page(i) for i in range(1200)]), 1200, {}
    assert len(pages) == 1200 and reads == []  # the length costs nothing
    taken = shazam.passages(pages)
    assert len(taken) == 4
    assert len(reads) <= shazam.EXCERPTS * 6  # at most a few pages per passage, not twelve hundred
