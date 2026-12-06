import json
import re
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from biblio import ai, ai_batch, build_db
from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
from biblio.web import app as webapp

BOOKS = [  # file name, category, author
    ("Terrain De Chasse - Patricia Briggs.epub", "Romans/Fantasy", None),
    ("Camus, Albert - La Peste.epub", "Romans/Litterature", "Inconnu(e)"),
    ("Dune.epub", "Romans/Science-fiction", "Frank Herbert"),
    ("Bricolage facile.pdf", "_A-classer", None),
]


class BatchClient:
    """Answers each request from a table {book id: answer}, found by reading the numbered lines of the request."""

    def __init__(self, answers: dict[str, dict]):
        self.answers, self.calls, self.messages = answers, [], self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        text = kwargs["messages"][0]["content"][0]["text"]
        items = []
        for line in text.splitlines()[1:]:
            wid, _, _ = line.partition(" | ")
            stem = re.search(r"fichier : (.*?) \| dossier", line).group(1)
            items.append({"id": int(wid), **self.answers[stem]})
        return SimpleNamespace(
            stop_reason="end_turn",
            usage=SimpleNamespace(input_tokens=900, output_tokens=120),
            content=[SimpleNamespace(type="text", text=json.dumps({"items": items}))],
        )


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "structure.toml").write_text('library_root = "/x"\nunsorted = "_A-classer"\n')
    monkeypatch.setenv("BIBLIO_DATA", str(data))
    monkeypatch.setenv("BIBLIO_STRUCTURE", str(tmp_path / "structure.toml"))
    monkeypatch.setenv("BIBLIO_SECRETS", str(tmp_path / "secrets.toml"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA)
    for i, (name, category, author) in enumerate(BOOKS, 1):
        path = tmp_path / "lib" / category / name
        m.execute(
            "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES (?, ?, ?, 9, ?, ?, 'copied')",
            (str(path), name, path.suffix, f"{i:040d}", str(path)),
        )
        m.execute(
            "INSERT INTO classification(path, category, author, title, source) VALUES (?, ?, ?, NULL, 'rule')",
            (str(path), category, author),
        )
    m.commit()
    build_db.build(data)
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    ai_batch_state = webapp.app  # noqa: F841 - the app (and its job state) is fresh per test module import
    return TestClient(webapp.app), data, monkeypatch


def work_id(data: Path, stem: str) -> int:
    return sqlite3.connect(data / "library.db").execute(
        "SELECT w.id FROM works w JOIN files f ON f.work_id = w.id WHERE f.path LIKE ?", (f"%/{stem}.%",)
    ).fetchone()[0]


def wait(client) -> dict:
    for _ in range(300):
        job = client.get("/api/ai/job").json()
        if not job["running"]:
            return job
        time.sleep(0.02)
    raise AssertionError("the job did not finish")


NAMES = {
    "Terrain De Chasse - Patricia Briggs": {"title": "Terrain de chasse", "author": "Patricia Briggs", "series": "Mercy Thompson", "volume": "2", "sure": True},
    "Camus, Albert - La Peste": {"title": "La Peste", "author": "Albert Camus", "series": "", "volume": "", "sure": True},
    "Dune": {"title": "Dune", "author": "Frank Herbert", "series": "", "volume": "", "sure": True},  # nothing to change
    "Bricolage facile": {"title": "Bricolage facile", "author": "", "series": "", "volume": "", "sure": False},
}  # fmt: skip


def test_the_cost_of_a_batch_is_announced_first(env):
    client, data, _ = env
    ids = [work_id(data, "Dune"), work_id(data, "Bricolage facile")]
    est = client.post("/api/ai/batch/names/estimate", json={"work_ids": ids}).json()
    assert est["books"] == 2 and est["requests"] == 1 and est["key_set"] is False
    assert 0 < est["cost"]["usd"] < 0.001
    many = client.post("/api/ai/batch/names/estimate", json={"scope": "unknown_authors"}).json()
    assert many["books"] == 3  # the two without author and the 'Inconnu(e)' one
    assert client.post("/api/ai/batch/names/estimate", json={}).status_code == 422


def test_a_batch_needs_a_key_and_never_exceeds_the_confirmed_cost(env):
    client, data, monkeypatch = env
    body = {"work_ids": [work_id(data, "Dune")], "max_usd": 0.01}
    assert client.post("/api/ai/batch/names", json=body).status_code == 412
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    fake = BatchClient(NAMES)
    monkeypatch.setattr(ai, "make_client", lambda key: fake)
    assert client.post("/api/ai/batch/names", json={**body, "max_usd": 1e-9}).status_code == 409
    assert fake.calls == []


def test_suggestions_are_stored_for_review_and_unsure_ones_dropped(env):
    client, _, monkeypatch = env
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    fake = BatchClient(NAMES)
    monkeypatch.setattr(ai, "make_client", lambda key: fake)
    assert client.post("/api/ai/batch/names", json={"scope": "unknown_authors", "max_usd": 0.01}).json()["books"] == 3
    job = wait(client)
    assert job["error"] is None and job["result"]["suggestions"] == 2 and job["result"]["cost"]["input_tokens"] == 900
    got = client.get("/api/ai/suggestions", params={"feature": "names"}).json()
    by_name = {i["name"]: i for i in got["items"]}
    assert set(by_name) == {"Terrain De Chasse - Patricia Briggs", "Camus, Albert - La Peste"}
    briggs = by_name["Terrain De Chasse - Patricia Briggs"]
    assert briggs["suggested"] == {"title": "Terrain de chasse", "author": "Patricia Briggs", "series": "Mercy Thompson", "series_index": 2}
    assert briggs["work"]["author"] is None
    assert got["pending"] == {"names": 2}
    # the 'unsure' book was asked once: a second whole-library run does not send (nor pay for) it again
    assert client.post("/api/ai/batch/names/estimate", json={"scope": "unknown_authors"}).status_code == 422


def test_accepting_applies_the_chosen_fields_to_the_book_and_the_author_index(env):
    client, data, monkeypatch = env
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setattr(ai, "make_client", lambda key: BatchClient(NAMES))
    client.post("/api/ai/batch/names", json={"scope": "unknown_authors", "max_usd": 0.01})
    wait(client)
    items = client.get("/api/ai/suggestions").json()["items"]
    briggs = next(i for i in items if i["name"].startswith("Terrain"))
    camus = next(i for i in items if i["name"].startswith("Camus"))
    res = client.post("/api/ai/suggestions/accept", json={"items": [
        {"sha1": briggs["sha1"], "feature": "names", "fields": {"author": "Patricia Briggs", "series": "Mercy Thompson", "series_index": 2}},
        {"sha1": camus["sha1"], "feature": "names", "fields": {"author": "Albert Camus"}},
    ]}).json()  # fmt: skip
    assert res == {"applied": 2, "errors": []}
    work = client.get(f"/api/works/{briggs['work']['id']}").json()
    assert work["author"] == "Patricia Briggs" and work["series"] == "Mercy Thompson" and work["title"] == briggs["work"]["title"]
    lib = sqlite3.connect(data / "library.db")
    assert lib.execute("SELECT name FROM work_authors WHERE work_id = ?", (camus["work"]["id"],)).fetchall() == [("Albert Camus",)]
    assert client.get("/api/ai/suggestions").json()["total"] == 0  # nothing left to review


def test_rejecting_keeps_the_book_untouched(env):
    client, _, monkeypatch = env
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setattr(ai, "make_client", lambda key: BatchClient(NAMES))
    client.post("/api/ai/batch/names", json={"scope": "unknown_authors", "max_usd": 0.01})
    wait(client)
    item = client.get("/api/ai/suggestions").json()["items"][0]
    client.post("/api/ai/suggestions/reject", json={"items": [{"sha1": item["sha1"], "feature": "names"}]})
    assert client.get(f"/api/works/{item['work']['id']}").json()["author"] == item["work"]["author"]
    assert client.get("/api/ai/suggestions", params={"status": "rejected"}).json()["total"] == 1


def test_a_category_outside_the_known_list_is_discarded(env):
    client, _, monkeypatch = env
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    answers = {**{k: {"category": "", "sure": True} for k in NAMES}, "Bricolage facile": {"category": "Bricolage/Maison", "sure": True}}
    fake = BatchClient(answers)
    monkeypatch.setattr(ai, "make_client", lambda key: fake)
    client.post("/api/classify/assign", json={"category": "Bricolage/Maison", "work_ids": []})  # no-op, keeps the route warm
    assert "Bricolage/Maison" not in client.get("/api/classify/targets").json()
    client.post("/api/ai/batch/classify", json={"scope": "unsorted", "max_usd": 0.01})
    wait(client)
    assert client.get("/api/ai/suggestions", params={"feature": "classify"}).json()["total"] == 0
    assert "Catégories possibles" in fake.calls[0]["system"] and "Romans/Fantasy" in fake.calls[0]["system"]


def test_the_run_stops_at_the_ceiling_and_keeps_what_is_done(env, tmp_path):
    _, data, monkeypatch = env
    lib = sqlite3.connect(data / "library.db")
    lib.row_factory = sqlite3.Row
    book = dict(lib.execute("SELECT w.id, w.title, w.author, w.category, w.series, w.series_index, f.sha1, f.path FROM works w JOIN files f ON f.work_id = w.id LIMIT 1").fetchone())
    books = [{**book, "id": 1000 + i, "sha1": f"{i:040d}x"} for i in range(ai_batch.BATCH * 3)]  # three batches
    stems = {Path(b["path"]).stem: {"title": "T", "author": "A", "series": "", "volume": "", "sure": True} for b in books}
    monkeypatch.setattr(ai, "make_client", lambda key: BatchClient(stems))
    result = ai_batch.run("k", data / "manifest.db", ai_batch.FEATURES["names"], books, None, [], max_usd=1e-9)
    assert result["stopped"] and "Plafond" in result["stopped"]
    assert result["cost"]["input_tokens"] == 900  # one batch was sent, the next ones were not


# ---- judging proposals --------------------------------------------------------------------------------------------
class JudgeClient:
    def __init__(self, verdicts: dict[int, tuple[str, str]]):
        self.verdicts, self.calls, self.messages = verdicts, [], self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        text = kwargs["messages"][0]["content"][0]["text"]
        items = [
            {"id": int(line.split(" | ")[0]), "verdict": self.verdicts[int(line.split(" | ")[0])][0], "reason": self.verdicts[int(line.split(" | ")[0])][1]}
            for line in text.splitlines()[1:]
        ]
        return SimpleNamespace(
            stop_reason="end_turn",
            usage=SimpleNamespace(input_tokens=500, output_tokens=60),
            content=[SimpleNamespace(type="text", text=json.dumps({"items": items}))],
        )


def with_proposals(data: Path) -> list[str]:
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(ai_batch.SCHEMA + "")
    from biblio import enrich

    m.executescript(enrich.SCHEMA)
    shas = [f"{i:040d}" for i in (1, 2)]
    for sha, title, authors in zip(shas, ("Terrain de chasse", "Le magicien d'Oz : spectacle pour enfants"), ('["Patricia Briggs"]', '["Didier Perrer"]'), strict=True):
        m.execute(
            "INSERT INTO enrichment(sha1, status, source, kind, confidence, title, authors, ids) VALUES (?, 'proposed', 'bnf', 'book', 0.7, ?, ?, '{\"found\": {}}')",
            (sha, title, authors),
        )
    m.commit()
    return shas


def test_judging_announces_the_cost_then_stores_the_verdicts_with_the_proposals(env):
    client, data, monkeypatch = env
    shas = with_proposals(data)
    est = client.post("/api/ai/judge/estimate", json={"sha1s": shas}).json()
    assert est["items"] == 2 and est["requests"] == 1 and 0 < est["cost"]["usd"] < 0.001
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    fake = JudgeClient({1: ("same", "Même roman, même auteur."), 2: ("edition", "Adaptation théâtrale.")})
    monkeypatch.setattr(ai, "make_client", lambda key: fake)
    assert client.post("/api/ai/judge", json={"sha1s": shas, "max_usd": 1e-9}).status_code == 409
    assert fake.calls == []
    res = client.post("/api/ai/judge", json={"sha1s": shas, "max_usd": est["cost"]["usd"]}).json()
    assert res["verdicts"][shas[0]] == {"verdict": "same", "reason": "Même roman, même auteur."}
    shown = client.get("/api/enrich/proposals").json()["items"]
    assert {i["sha1"]: i["ids"]["ai"]["verdict"] for i in shown} == {shas[0]: "same", shas[1]: "edition"}
    assert shown[0]["ids"]["found"] == {}  # what was already stored with the proposal is kept
    sent = fake.calls[0]["messages"][0]["content"][0]["text"]
    assert "mon fichier : Terrain De Chasse - Patricia Briggs" in sent and "fiche : Terrain de chasse" in sent


def test_nothing_to_judge_is_refused(env):
    client, *_ = env
    assert client.post("/api/ai/judge/estimate", json={"sha1s": ["nope"]}).status_code == 422


# ---- advice on duplicates -----------------------------------------------------------------------------------------
class AdviceClient:
    def __init__(self, answer: dict):
        self.answer, self.calls, self.messages = answer, [], self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            stop_reason="end_turn",
            usage=SimpleNamespace(input_tokens=700, output_tokens=90),
            content=[SimpleNamespace(type="text", text=json.dumps(self.answer))],
        )


def test_advice_on_duplicates_announces_its_cost_and_only_names_known_files(env):
    client, data, monkeypatch = env
    ids = [work_id(data, "Dune"), work_id(data, "Bricolage facile")]
    est = client.post("/api/ai/duplicates/estimate", json={"work_ids": ids}).json()
    assert est["works"] == 2 and 0 < est["cost"]["usd"] < 0.001
    files = [r[0] for r in sqlite3.connect(data / "library.db").execute("SELECT id FROM files ORDER BY id")]
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    fake = AdviceClient({"verdict": "same", "reason": "Même roman.", "title": "Dune", "author": "Frank Herbert", "keep_files": [files[2], 9999]})
    monkeypatch.setattr(ai, "make_client", lambda key: fake)
    assert client.post("/api/ai/duplicates", json={"work_ids": ids, "max_usd": 1e-9}).status_code == 409
    res = client.post("/api/ai/duplicates", json={"work_ids": ids, "max_usd": est["cost"]["usd"]}).json()
    assert res["advice"]["verdict"] == "same" and res["advice"]["keep_files"] == [files[2]]  # 9999 is not one of these books' files
    sent = fake.calls[0]["messages"][0]["content"][0]["text"]
    assert "Dune.epub" in sent and "Bricolage facile.pdf" in sent
    assert client.post("/api/ai/duplicates/estimate", json={"work_ids": [ids[0]]}).status_code == 422


def test_advice_with_reading_sends_the_figures_of_each_file_and_returns_the_table(env):
    client, data, monkeypatch = env
    ids = [work_id(data, "Dune"), work_id(data, "Bricolage facile")]
    plain = client.post("/api/ai/duplicates/estimate", json={"work_ids": ids}).json()
    read = client.post("/api/ai/duplicates/estimate", json={"work_ids": ids, "read": True}).json()
    assert read["cost"]["usd"] > plain["cost"]["usd"]
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    fake = AdviceClient({"verdict": "same", "reason": "Même roman.", "title": "", "author": "", "keep_files": [], "differences": "L'un est abrégé."})
    monkeypatch.setattr(ai, "make_client", lambda key: fake)
    res = client.post("/api/ai/duplicates", json={"work_ids": ids, "max_usd": read["cost"]["usd"], "read": True}).json()
    assert res["advice"]["differences"] == "L'un est abrégé."
    assert "lecture :" in fake.calls[0]["messages"][0]["content"][0]["text"]
    assert {row["ext"] for row in res["profiles"]} == {".epub", ".pdf"}


# ---- title pages of several books, without opening them ------------------------------------------------------------
class PageClient:
    def __init__(self, fields: dict):
        self.fields, self.calls, self.messages = fields, [], self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            stop_reason="end_turn",
            usage=SimpleNamespace(input_tokens=800, output_tokens=150),
            content=[SimpleNamespace(type="text", text=json.dumps(self.fields))],
        )


FIELDS = {"title": "Dune", "subtitle": "", "authors": ["Frank Herbert"], "translator": "", "publisher": "Robert Laffont", "collection": "",
          "series": "Cycle de Dune", "volume": "1", "year": "1970", "isbn": "978-2-221-03123-4", "language": "fr", "readable": True}  # fmt: skip


def test_title_pages_of_chosen_books_are_read_for_a_fraction_of_a_cent(env, tmp_path):
    client, data, monkeypatch = env
    pdf = tmp_path / "lib" / "Romans" / "Science-fiction" / "Dune.epub"
    pdf.parent.mkdir(parents=True, exist_ok=True)
    with __import__("zipfile").ZipFile(pdf, "w") as zf:
        zf.writestr("OEBPS/t.xhtml", "<p>Dune Frank Herbert Robert Laffont 1970 ISBN 978-2-221-03123-4</p>")
    ids = [work_id(data, "Dune"), work_id(data, "Bricolage facile")]  # the second file does not exist on disk
    est = client.post("/api/ai/batch/titlepage/estimate", json={"work_ids": ids}).json()
    assert est["books"] == 1 and len(est["skipped"]) == 1 and "absent" in est["skipped"][0]
    assert 0 < est["cost"]["usd"] < 0.001
    assert client.post("/api/ai/batch/titlepage/estimate", json={"scope": "unknown_authors"}).status_code == 422  # a selection is needed

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    fake = PageClient(FIELDS)
    monkeypatch.setattr(ai, "make_client", lambda key: fake)
    body = {"work_ids": ids, "max_usd": est["cost"]["usd"]}
    assert client.post("/api/ai/batch/titlepage", json={**body, "max_usd": 1e-9}).status_code == 409
    assert fake.calls == []
    assert client.post("/api/ai/batch/titlepage", json=body).json()["started"] is True
    job = wait(client)
    assert job["error"] is None and job["result"]["suggestions"] == 1 and job["result"]["skipped"] == est["skipped"]
    item = client.get("/api/ai/suggestions", params={"feature": "titlepage"}).json()["items"][0]
    assert item["suggested"] == {"publisher": "Robert Laffont", "year": 1970, "isbn": "9782221031234", "language": "fr",
                                 "series": "Cycle de Dune", "series_index": 1}  # title and author already right: not repeated  # fmt: skip
    res = client.post("/api/ai/suggestions/accept", json={"items": [{"sha1": item["sha1"], "feature": "titlepage", "fields": item["suggested"]}]})
    assert res.json() == {"applied": 1, "errors": []}
    work = client.get(f"/api/works/{item['work']['id']}").json()
    assert work["publisher"] == "Robert Laffont" and work["year"] == 1970 and work["isbn"] == "9782221031234"


def test_a_running_batch_can_be_stopped_and_keeps_what_was_done(env):
    client, data, monkeypatch = env
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    lib = sqlite3.connect(data / "library.db")
    lib.row_factory = sqlite3.Row
    book = dict(lib.execute("SELECT w.id, w.title, w.author, w.category, w.series, w.series_index, f.sha1, f.path FROM works w JOIN files f ON f.work_id = w.id LIMIT 1").fetchone())
    books = [{**book, "id": 2000 + i, "sha1": f"{i:040d}y"} for i in range(ai_batch.BATCH * 3)]
    stems = {Path(b["path"]).stem: {"title": "T", "author": "A", "series": "", "volume": "", "sure": True} for b in books}
    monkeypatch.setattr(ai, "make_client", lambda key: BatchClient(stems))
    sent = []
    result = ai_batch.run("k", data / "manifest.db", ai_batch.FEATURES["names"], books, None, [], 1.0,
                          on_progress=lambda i, n, c: sent.append(i), should_stop=lambda: len(sent) >= 1)  # fmt: skip
    assert sent == [1] and result["stopped"].startswith("Arrêté") and result["cost"]["input_tokens"] == 900
    assert client.post("/api/ai/cancel").json() == {"cancelling": False}  # nothing running through the API now


def test_compare_api_refuses_what_is_not_an_epub_or_unknown(env):
    client, data, _ = env
    rows = dict(sqlite3.connect(data / "library.db").execute("SELECT ext, id FROM files").fetchall())
    assert client.get("/api/compare", params={"a": rows[".pdf"], "b": rows[".epub"]}).status_code == 422
    assert client.get("/api/compare", params={"a": rows[".epub"], "b": rows[".epub"]}).status_code == 422
    assert client.get("/api/compare", params={"a": 99999, "b": rows[".epub"]}).status_code == 404
