import json
import sqlite3
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from biblio import build_db, enrich, shazam
from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
from biblio.sources import Candidate, Http
from biblio.web import app as webapp
from biblio.web import articles_api, enrich_api
from tests.test_enrich import ARXIV_ATOM


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    data, inbox = tmp_path / "data", tmp_path / "Nouveautes"
    data.mkdir()
    inbox.mkdir()
    (tmp_path / "structure.toml").write_text('library_root = "/unused"\nunsorted = "_A-classer"\n')
    monkeypatch.setenv("BIBLIO_DATA", str(data))
    monkeypatch.setenv("BIBLIO_INBOX", str(inbox))
    monkeypatch.setenv("BIBLIO_STRUCTURE", str(tmp_path / "structure.toml"))
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA + enrich.SCHEMA)
    m.execute(
        "INSERT INTO files(path, name, ext, size, sha1, dest, status) "
        "VALUES ('/o/c.pdf', 'Clean Code.pdf', '.pdf', 5, 's1', '/d/c.pdf', 'copied')"
    )
    m.execute(
        "INSERT INTO classification(path, category, author, title, source) "
        "VALUES ('/o/c.pdf', 'Informatique/Divers', NULL, NULL, 'rule')"
    )
    m.execute(
        """INSERT INTO enrichment(sha1, status, source, kind, confidence, title, authors, year, publisher,
               isbn, summary, subjects, alternatives, ids)
               VALUES ('s1', 'proposed', 'openlibrary', 'book', 0.95, 'Clean Code',
               '["Robert C. Martin"]', 2008, 'Prentice Hall', '9780132350884', 'A handbook',
               '["Software"]', '[]', '{}')"""
    )
    m.commit()
    build_db.build(data)
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    return TestClient(webapp.app), data, inbox


def test_proposals_listed_with_local_context(env):
    client, *_ = env
    body = client.get("/api/enrich/proposals").json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["title"] == "Clean Code" and item["authors"] == ["Robert C. Martin"]
    assert item["local"]["category"] == "Informatique/Divers"


def test_accepting_a_proposal_enriches_library_and_survives_rebuild(env):
    client, data, _ = env
    assert client.post("/api/enrich/decide", json={"sha1s": ["s1"], "decision": "accepted"}).json() == {
        "updated": 1,
        "applied": 1,
    }
    work = client.get("/api/works/1").json()
    assert work["author"] == "Robert C. Martin"  # missing author filled from the accepted proposal
    assert client.get("/api/search", params={"q": "handbook"}).json()["total"] == 1  # summary is searchable

    build_db.build(data)
    row = sqlite3.connect(data / "library.db").execute("SELECT isbn, year, author FROM works").fetchone()
    assert row == ("9780132350884", 2008, "Robert C. Martin")


def test_rejected_proposal_is_not_applied(env):
    client, data, _ = env
    client.post("/api/enrich/decide", json={"sha1s": ["s1"], "decision": "rejected"})
    assert sqlite3.connect(data / "library.db").execute("SELECT isbn FROM works").fetchone()[0] is None
    assert client.get("/api/enrich/proposals").json()["total"] == 0


def test_accept_all_respects_threshold(env):
    client, *_ = env
    assert client.post("/api/enrich/accept_all", json={"min_conf": 0.99}).json()["updated"] == 0
    assert client.post("/api/enrich/accept_all", json={"min_conf": 0.9}).json()["updated"] == 1


def test_the_threshold_is_adjustable_and_previewed(env):
    client, data, _ = env
    m = sqlite3.connect(data / "manifest.db")
    m.execute("UPDATE enrichment SET confidence = 0.72 WHERE sha1 = 's1'")
    m.commit()
    assert client.get("/api/enrich/count", params={"threshold": 0.9}).json() == {"above": 0, "below": 1}
    assert client.get("/api/enrich/count", params={"threshold": 0.7}).json() == {"above": 1, "below": 0}
    assert client.get("/api/enrich/proposals", params={"max_conf": 0.9}).json()["total"] == 1
    assert client.get("/api/enrich/proposals", params={"max_conf": 0.7}).json()["total"] == 0
    assert client.post("/api/enrich/accept_all", json={"min_conf": 0.7}).json()["updated"] == 1


def test_reject_below_refuses_only_the_weak_proposals(env):
    client, data, _ = env
    m = sqlite3.connect(data / "manifest.db")
    m.execute("UPDATE enrichment SET confidence = 0.55 WHERE sha1 = 's1'")
    m.commit()
    assert client.post("/api/enrich/reject_below", json={"max_conf": 0.5}).json()["updated"] == 0
    assert client.post("/api/enrich/reject_below", json={"max_conf": 0.6}).json()["updated"] == 1


def test_rescore_uses_the_file_name_and_never_trusts_a_missing_id(env):
    _, data, _ = env
    m = sqlite3.connect(data / "manifest.db")
    m.execute(
        "UPDATE enrichment SET confidence = 0.4, title = 'Clean Code : A Handbook', ids = '{\"found\": {}}' WHERE sha1 = 's1'"
    )
    m.commit()
    assert enrich.rescore(data) == {"examined": 1, "changed": 1}
    got = m.execute("SELECT confidence FROM enrichment WHERE sha1 = 's1'").fetchone()[0]
    assert 0.5 < got < 0.95  # a good title match without a known author is a proposal, not a certainty


def fake(handler) -> Http:
    return Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)


def test_article_search_flags_downloadable_results(env, monkeypatch):
    client, *_ = env
    monkeypatch.setattr(
        articles_api, "make_http", lambda: fake(lambda r: httpx.Response(200, content=ARXIV_ATOM.encode()))
    )
    body = client.get("/api/articles/search", params={"q": "attention", "sources": "arxiv"}).json()
    hit = body["results"]["arxiv"][0]
    assert hit["downloadable"] and hit["pdf_url"] == "https://arxiv.org/pdf/1706.03762"
    assert hit["in_library"] is False


def test_download_saves_a_real_pdf_in_the_inbox(env, monkeypatch):
    client, _, inbox = env
    monkeypatch.setattr(
        articles_api, "make_http", lambda: fake(lambda r: httpx.Response(200, content=b"%PDF-1.5 data"))
    )
    body = {
        "pdf_url": "https://arxiv.org/pdf/1706.03762",
        "title": "Attention Is All You Need",
        "authors": ["Ashish Vaswani"],
        "year": 2017,
    }
    saved = Path(client.post("/api/articles/download", json=body).json()["saved"])
    assert saved.parent == inbox / "Articles" and saved.name == "Vaswani - Attention Is All You Need (2017).pdf"


@pytest.mark.parametrize(
    "url", ["http://arxiv.org/pdf/1", "https://127.0.0.1/x.pdf", "https://localhost/x.pdf", "file:///etc/passwd"]
)
def test_download_refuses_unsafe_urls(env, url):
    client, *_ = env
    res = client.post("/api/articles/download", json={"pdf_url": url, "title": "x"})
    assert res.status_code == 422


def test_download_refuses_html_pages(env, monkeypatch):
    client, _, inbox = env
    monkeypatch.setattr(
        articles_api, "make_http", lambda: fake(lambda r: httpx.Response(200, content=b"<html>login</html>"))
    )
    res = client.post("/api/articles/download", json={"pdf_url": "https://example.org/paper", "title": "x"})
    assert res.status_code == 422 and not (inbox / "Articles").exists()


def _found(*_args, **_kwargs):
    cand = Candidate(source="openlibrary", kind="book", title="Clean Code", authors=["Robert C. Martin"], confidence=0.9)
    return enrich.Result(best=cand)


def _wait_for_job(client):
    for _ in range(200):
        if not client.get("/api/enrich/status").json()["running"]:
            return client.get("/api/enrich/status").json()
        time.sleep(0.02)
    raise AssertionError("the job did not finish")


def test_selection_looks_the_chosen_books_up_again_even_after_a_refusal(env, monkeypatch, tmp_path):
    client, data, _ = env
    book = tmp_path / "c.pdf"
    book.write_bytes(b"%PDF-1.4")
    m = sqlite3.connect(data / "manifest.db")
    m.execute("UPDATE files SET dest = ? WHERE sha1 = 's1'", (str(book),))
    m.execute("UPDATE enrichment SET status = 'rejected', title = 'Old' WHERE sha1 = 's1'")
    m.commit()
    build_db.build(data)
    monkeypatch.setattr(enrich_api, "make_http", lambda: None)
    monkeypatch.setattr(enrich, "enrich_file", _found)

    assert client.post("/api/enrich/selection", json={"work_ids": [1]}).json() == {"started": True}
    assert _wait_for_job(client)["counts"] == {"proposed": 1, "none": 0, "skipped": 0, "accepted": 0}
    row = m.execute("SELECT status, title FROM enrichment WHERE sha1 = 's1'").fetchone()
    assert row == ("proposed", "Clean Code")


def test_selection_leaves_an_accepted_proposal_alone(env, monkeypatch, tmp_path):
    client, data, _ = env
    book = tmp_path / "c.pdf"
    book.write_bytes(b"%PDF-1.4")
    m = sqlite3.connect(data / "manifest.db")
    m.execute("UPDATE files SET dest = ? WHERE sha1 = 's1'", (str(book),))
    m.execute("UPDATE enrichment SET status = 'accepted' WHERE sha1 = 's1'")
    m.commit()
    build_db.build(data)
    monkeypatch.setattr(enrich_api, "make_http", lambda: None)
    monkeypatch.setattr(enrich, "enrich_file", lambda *a, **k: pytest.fail("an accepted book must not be searched again"))

    client.post("/api/enrich/selection", json={"work_ids": [1]})
    assert _wait_for_job(client)["counts"]["accepted"] == 1


def test_selection_counts_a_missing_file_as_skipped(env, monkeypatch):
    client, *_ = env  # the file of the fixture does not exist on disk
    monkeypatch.setattr(enrich_api, "make_http", lambda: None)
    client.post("/api/enrich/selection", json={"work_ids": [1]})
    assert _wait_for_job(client)["counts"]["skipped"] == 1


def test_selection_needs_at_least_one_book(env):
    client, *_ = env
    assert client.post("/api/enrich/selection", json={"work_ids": []}).status_code == 422


def test_proposals_can_be_limited_to_some_books(env):
    client, *_ = env
    assert client.get("/api/enrich/proposals", params={"ids": "1"}).json()["total"] == 1
    assert client.get("/api/enrich/proposals", params={"ids": "999"}).json()["total"] == 0
    assert client.get("/api/enrich/proposals", params={"ids": "x"}).json()["total"] == 0


def test_identify_by_reading_proposes_what_the_passages_point_to(env, monkeypatch, tmp_path):
    client, data, _ = env
    book = tmp_path / "c.pdf"
    book.write_bytes(b"%PDF-1.4")
    m = sqlite3.connect(data / "manifest.db")
    m.execute("UPDATE files SET dest = ? WHERE sha1 = 's1'", (str(book),))
    m.execute("DELETE FROM enrichment")
    m.commit()
    build_db.build(data)
    monkeypatch.setattr(enrich_api, "make_http", lambda: None)
    monkeypatch.setattr(shazam, "identify", lambda http, path, key: _found())

    assert client.post("/api/enrich/identify", json={"work_ids": [1]}).json() == {"started": True}
    assert _wait_for_job(client)["counts"]["proposed"] == 1
    assert m.execute("SELECT title FROM enrichment WHERE sha1 = 's1'").fetchone()[0] == "Clean Code"


def _persons(data, work_id=1):
    return sqlite3.connect(data / "library.db").execute(
        "SELECT name FROM work_authors WHERE work_id = ?", (work_id,)
    ).fetchall()


def test_accepting_a_proposal_moves_the_book_to_the_found_author(env):
    client, data, _ = env
    assert _persons(data) == []  # unknown author: listed under nobody
    client.post("/api/enrich/decide", json={"sha1s": ["s1"], "decision": "accepted"})
    assert _persons(data) == [("Robert C. Martin",)]  # the Authors page sees it at once, no rebuild needed


def test_a_placeholder_author_is_replaced_by_the_found_one(env):
    _, data, _ = env
    m = sqlite3.connect(data / "manifest.db")
    m.execute("UPDATE classification SET author = 'Inconnu(e)'")
    m.execute("UPDATE enrichment SET status = 'accepted'")  # a rebuild applies the accepted proposals only
    m.commit()
    build_db.build(data)
    assert sqlite3.connect(data / "library.db").execute("SELECT author FROM works").fetchone()[0] == "Robert C. Martin"
    # and a real author is never overwritten
    m.execute("UPDATE classification SET author = 'Kent Beck'")
    m.commit()
    build_db.build(data)
    assert sqlite3.connect(data / "library.db").execute("SELECT author FROM works").fetchone()[0] == "Kent Beck"


def test_accepting_replaces_a_placeholder_author_in_the_running_library(env):
    client, data, _ = env
    lib = sqlite3.connect(data / "library.db")
    lib.execute("UPDATE works SET author = 'Inconnu(e)', author_key = 'inconnu'")
    lib.commit()
    client.post("/api/enrich/decide", json={"sha1s": ["s1"], "decision": "accepted"})
    assert client.get("/api/works/1").json()["author"] == "Robert C. Martin"


def test_another_candidate_can_be_accepted_in_place_of_the_main_one(env):
    client, data, _ = env
    other = {"source": "bnf", "kind": "book", "title": "Clean Code (autre)", "authors": ["Kent Beck"], "year": 2010,
             "isbn": "9780000000002", "confidence": 0.7, "subjects": []}  # fmt: skip
    m = sqlite3.connect(data / "manifest.db")
    m.execute("UPDATE enrichment SET alternatives = ? WHERE sha1 = 's1'", (json.dumps([other]),))
    m.commit()
    assert client.post("/api/enrich/choose", json={"sha1": "s1", "index": 0}).json() == {"updated": 1, "applied": 1}
    row = m.execute("SELECT status, title, alternatives FROM enrichment WHERE sha1 = 's1'").fetchone()
    assert row[0] == "accepted" and row[1] == "Clean Code (autre)"
    assert [a["title"] for a in json.loads(row[2])] == ["Clean Code"]  # the former main proposal is kept as an alternative
    assert client.get("/api/works/1").json()["author"] == "Kent Beck"


def test_choosing_an_unknown_candidate_is_refused(env):
    client, *_ = env
    assert client.post("/api/enrich/choose", json={"sha1": "s1", "index": 5}).status_code == 422
    assert client.post("/api/enrich/choose", json={"sha1": "nope", "index": 0}).status_code == 404


def test_a_stuck_search_can_be_cancelled_and_a_new_one_started(env, monkeypatch):
    import threading

    client, *_ = env
    release, started, seen = threading.Event(), threading.Event(), []

    def stuck(data, work_ids, on_progress=None, http=None, method=None, on_item=None):
        seen.append(tuple(work_ids))
        on_item("Un livre très long")
        started.set()
        if len(seen) == 1:
            release.wait(5)  # the first search hangs on its book
        on_progress(1, 1, {"proposed": 0})  # raises Cancelled for the cancelled one
        return {}

    monkeypatch.setattr(enrich_api, "make_http", lambda: None)
    monkeypatch.setattr(enrich, "run_selection", stuck)
    assert client.post("/api/enrich/selection", json={"work_ids": [1]}).json() == {"started": True}
    assert started.wait(2)
    status = client.get("/api/enrich/status").json()
    assert status["running"] is True and status["current"] == "Un livre très long"
    assert client.post("/api/enrich/selection", json={"work_ids": [1]}).status_code == 409  # one at a time
    assert client.post("/api/enrich/cancel").json() == {"cancelled": True}
    assert client.get("/api/enrich/status").json()["running"] is False
    started.clear()
    assert client.post("/api/enrich/selection", json={"work_ids": [1]}).json() == {"started": True}  # the way is free
    release.set()  # the old thread wakes up, finds itself cancelled and must not disturb the new search
    assert _wait_for_job(client)["error"] is None
    assert len(seen) == 2
    assert client.post("/api/enrich/cancel").json() == {"cancelled": False}


def test_proposal_of_a_replaced_file_is_hidden_then_reattached(env):
    client, data, _ = env
    lib = sqlite3.connect(data / "library.db")
    lib.execute("UPDATE files SET sha1 = 'new1'")  # the file was replaced: same book, new hash
    lib.commit()
    lib.close()
    body = client.get("/api/enrich/proposals").json()
    assert body["total"] == 0 and body["orphans"] == 1
    assert client.post("/api/enrich/reattach").json() == {"reattached": 1, "obsolete": 0, "unmatched": 0}
    body = client.get("/api/enrich/proposals").json()
    assert body["total"] == 1 and body["orphans"] == 0 and body["items"][0]["sha1"] == "new1"


def test_orphan_proposal_is_obsolete_when_the_book_has_its_own_proposal(env):
    client, data, _ = env
    lib = sqlite3.connect(data / "library.db")
    lib.execute("UPDATE files SET sha1 = 'new1'")
    lib.commit()
    lib.close()
    m = sqlite3.connect(data / "manifest.db")
    m.execute("INSERT INTO enrichment(sha1, status, title) VALUES ('new1', 'accepted', 'Clean Code')")
    m.commit()
    assert client.post("/api/enrich/reattach").json() == {"reattached": 0, "obsolete": 1, "unmatched": 0}
    assert client.get("/api/enrich/proposals").json()["total"] == 0
