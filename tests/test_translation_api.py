import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from biblio import epub_meta, translate
from biblio.web import app as webapp
from biblio.web import translation_api
from tests.test_translate import FakeClient, RefusingClient, make_epub


@pytest.fixture
def client(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("BIBLIO_DATA", str(data))
    monkeypatch.setattr(translate, "make_client", lambda key: FakeClient())
    monkeypatch.setattr(translate.settings, "load_keys", lambda: {"anthropic": "k"})
    monkeypatch.setattr(translation_api.ollama, "version", lambda: None)  # never the real Ollama in tests
    translation_api.JOB.update(translation_api.FRESH_JOB)
    return TestClient(webapp.app), tmp_path


def make_project(c, tmp_path):
    epub = make_epub(tmp_path / "a.epub")
    r = c.post("/api/translation/projects", json={"name": "livre", "path": str(epub)})
    assert r.status_code == 200, r.text
    return r.json()


def wait_for_job(c):
    for _ in range(100):
        job = c.get("/api/translation/job").json()
        if not job["running"]:
            return job
        time.sleep(0.05)
    raise AssertionError("the job never ended")


def test_a_project_is_created_listed_and_its_part_read(client):
    c, tmp = client
    assert make_project(c, tmp) == {"name": "livre", "parts": 1}
    assert c.post("/api/translation/projects", json={"name": "livre", "path": str(tmp / "a.epub")}).status_code == 400
    listed = c.get("/api/translation/projects").json()
    assert listed[0]["title"] == "Le livre" and listed[0]["variants"] == {}
    part = c.get("/api/translation/projects/livre/part/1").json()
    assert part["rows"][0]["en"] == "Chapitre un" and part["rows"][0]["fr"] is None
    assert c.get("/api/translation/projects/nope").status_code == 404


def test_not_an_epub_is_refused(client):
    c, tmp = client
    (tmp / "x.txt").write_text("x")
    assert c.post("/api/translation/projects", json={"name": "x", "path": str(tmp / "x.txt")}).status_code == 400


def test_estimate_then_run_then_read_the_translation_and_correct_it(client):
    c, tmp = client
    make_project(c, tmp)
    plan = {"model": "sonnet", "variant": "essai"}
    est = c.post("/api/translation/projects/livre/estimate", json=plan).json()
    assert est["todo"] == 1 and est["usd"] > 0 and est["ceiling"] == round(est["usd"] * 2, 2)
    assert c.post("/api/translation/projects/livre/run", json={**plan, "max_usd": 0.0}).status_code == 422
    assert c.post("/api/translation/projects/livre/run", json={**plan, "max_usd": est["usd"] / 10}).status_code == 409
    assert c.post("/api/translation/projects/livre/run", json={**plan, "max_usd": est["ceiling"]}).json() == {
        "started": 1
    }
    job = wait_for_job(c)
    assert job["error"] == "" and job["done"] == 1 and job["usd"] > 0
    part = c.get("/api/translation/projects/livre/part/1?variant=essai").json()
    assert part["rows"][0]["fr"] == "Traduit 1"
    again = c.post("/api/translation/projects/livre/run", json={**plan, "max_usd": 1})
    assert again.status_code == 409  # everything is already done
    fix = c.put(
        "/api/translation/projects/livre/part/1", json={"variant": "essai", "paragraph": 1, "text": "Corrigé <i>a"}
    )
    assert fix.status_code == 200
    assert c.get("/api/translation/projects/livre/part/1?variant=essai").json()["rows"][0]["fr"] == "Corrigé <i>a</i>"
    assert c.get("/api/translation/projects/livre").json()["variants"]["essai"]["parts"]["1"]["usd"] > 0


def test_running_needs_the_api_key(client, monkeypatch):
    c, tmp = client
    make_project(c, tmp)
    monkeypatch.setattr(translate.settings, "load_keys", dict)
    r = c.post("/api/translation/projects/livre/run", json={"model": "opus", "max_usd": 5})
    assert r.status_code == 412


def test_export_writes_the_epub_in_the_chosen_folder(client):
    c, tmp = client
    make_project(c, tmp)
    c.post("/api/translation/projects/livre/run", json={"model": "sonnet", "max_usd": 5})
    wait_for_job(c)
    out = tmp / "out"
    r = c.post(
        "/api/translation/projects/livre/export",
        json={"variant": "sonnet", "layout": "interleaved", "folder": str(out)},
    )
    assert r.status_code == 200 and (out / "livre-sonnet-bilingue.epub").is_file()
    assert c.post("/api/translation/projects/livre/export", json={"variant": "none"}).status_code == 400


def test_the_glossary_is_validated_and_saved(client):
    c, tmp = client
    make_project(c, tmp)
    assert c.put("/api/translation/glossary", json={"text": "[terms\n"}).status_code == 400
    assert c.put("/api/translation/glossary", json={"text": '[terms]\n"a" = "b"\n'}).status_code == 200
    assert '"a" = "b"' in c.get("/api/translation/glossary?name=livre").json()["text"]
    assert c.put("/api/translation/glossary", json={"text": "keep = []\n", "name": "livre"}).status_code == 200
    assert c.get("/api/translation/glossary?name=livre").json()["own"] is True


def test_points_to_check_can_be_acknowledged_one_by_one_or_all_at_once(client):
    c, tmp = client
    make_project(c, tmp)
    plan = {"model": "sonnet", "variant": "essai"}
    c.post("/api/translation/projects/livre/run", json={**plan, "max_usd": 5})
    wait_for_job(c)
    path = translate.project_dir("livre") / "essai.json"
    data = translate.read_json(path)
    data["parts"]["1"]["issues"] = [
        "§1 : italique ou gras perdu",
        "§2 : longueur inhabituelle (50 → 10 caractères)",
        "x",
    ]
    translate.write_json(path, data)
    url = "/api/translation/projects/livre/part/1/acknowledge"
    one = c.post(url, json={"variant": "essai", "issue": "§1 : italique ou gras perdu"})
    assert one.status_code == 200 and one.json()["issues"] == ["§2 : longueur inhabituelle (50 → 10 caractères)", "x"]
    assert c.post(url, json={"variant": "essai", "issue": "inconnu"}).status_code == 404
    assert c.post(url, json={"variant": "essai"}).json()["issues"] == []
    assert c.get("/api/translation/projects/livre").json()["variants"]["essai"]["parts"]["1"]["issues"] == 0
    saved = translate.read_json(path)["parts"]["1"]
    assert saved["acknowledged"][0] == "§1 : italique ou gras perdu" and len(saved["acknowledged"]) == 3
    assert c.post("/api/translation/projects/livre/part/2/acknowledge", json={"variant": "essai"}).status_code == 404


def test_claude_models_are_listed_with_their_full_name(client):
    c, _ = client
    models = {m["id"]: m for m in c.get("/api/translation/models").json()["models"]}
    assert models["fable"]["label"] == "Claude Fable 5.2" and models["fable"]["model"] == "claude-fable-5-2"
    assert models["opus"]["label"] == "Claude Opus 5.5"


def test_claude_models_say_which_models_to_fall_back_on(client):
    c, _ = client
    models = {m["id"]: m for m in c.get("/api/translation/models").json()["models"]}
    assert models["opus"]["fallbacks"] == ["sonnet", "haiku"] and models["haiku"]["fallbacks"] == []


def test_a_refused_paragraph_answers_451_and_its_cost_is_logged(client, monkeypatch):
    c, tmp_path = client
    make_project(c, tmp_path)
    c.post("/api/translation/projects/livre/run", json={"model": "sonnet", "variant": "essai", "max_usd": 5})
    for _ in range(100):
        if not c.get("/api/translation/job").json()["running"]:
            break
        time.sleep(0.05)
    monkeypatch.setattr(translate, "make_client", lambda key: RefusingClient({"claude-opus-5-5"}))
    logged = []
    monkeypatch.setattr(translation_api.ai, "log_usage", lambda man, what, cost: logged.append(cost))
    r = c.post(
        "/api/translation/projects/livre/part/1/paragraph/2/retranslate",
        json={"variant": "essai", "model": "opus", "max_usd": 1},
    )
    assert r.status_code == 451 and "refusé" in r.json()["detail"]
    assert logged and logged[0].input_tokens == 1000


def test_parts_refused_during_a_run_are_listed_in_the_job(client, monkeypatch):
    c, tmp_path = client
    make_project(c, tmp_path)
    monkeypatch.setattr(translate, "make_client", lambda key: RefusingClient({"claude-opus-5-5"}))
    c.post("/api/translation/projects/livre/run", json={"model": "opus", "variant": "essai", "max_usd": 5})
    for _ in range(100):
        j = c.get("/api/translation/job").json()
        if not j["running"]:
            break
        time.sleep(0.05)
    assert j["refused"] == [1] and j["model"] == "opus" and not j["error"]


def test_local_models_are_listed_with_what_is_installed(client, monkeypatch):
    c, _ = client
    assert c.get("/api/translation/models").json()["ollama"] is None
    monkeypatch.setattr(translation_api.ollama, "version", lambda: "0.40.14")
    monkeypatch.setattr(
        translation_api.ollama,
        "installed",
        lambda: [{"name": "translategemma:12b", "size": 8e9}, {"name": "mistral:latest", "size": 4e9}],
    )
    local = {m["id"]: m for m in c.get("/api/translation/models").json()["local"]}
    assert local["translategemma-12b"]["installed"] and not local["hy-mt2-q4"]["installed"]
    assert not local["translategemma-12b"]["glossary"] and local["ollama:mistral:latest"]["installed"]


def test_a_local_estimate_is_free_and_gives_a_duration_and_needs_ollama_to_run(client):
    c, tmp = client
    make_project(c, tmp)
    est = c.post("/api/translation/projects/livre/estimate", json={"model": "hy-mt2-q4"}).json()
    assert est["local"] and est["usd"] == 0 and est["minutes"] is not None and est["variant"] == "hy-mt2-q4"
    run = c.post("/api/translation/projects/livre/run", json={"model": "hy-mt2-q4", "max_usd": 0})
    assert run.status_code == 412 and "Ollama" in run.json()["detail"]
    assert c.post("/api/translation/projects/livre/estimate", json={"model": "nope"}).status_code == 400


def test_the_style_sheet_is_shared_or_kept_for_one_project(client):
    c, tmp = client
    make_project(c, tmp)
    assert "Dialogues" in c.get("/api/translation/style?name=livre").json()["text"]  # the default sheet
    assert c.put("/api/translation/style", json={"text": "Passé simple.\n"}).json()["decisions"] == 1
    assert c.get("/api/translation/style?name=livre").json() | {"path": ""} == {
        "path": "",
        "own": False,
        "text": "Passé simple.\n",
    }
    c.put("/api/translation/style", json={"text": "Vouvoiement.\n", "name": "livre"})
    assert c.get("/api/translation/style?name=livre").json()["own"]


def test_a_validated_part_is_left_out_of_a_redo(client):
    c, tmp = client
    make_project(c, tmp)
    plan = {"model": "sonnet", "variant": "essai"}
    c.post("/api/translation/projects/livre/run", json={**plan, "max_usd": 5})
    wait_for_job(c)
    url = "/api/translation/projects/livre/part/1/validate"
    assert c.post(url, json={"variant": "essai"}).json()["validated"]
    assert c.get("/api/translation/projects/livre/part/1?variant=essai").json()["validated"]
    assert c.get("/api/translation/projects/livre").json()["variants"]["essai"]["parts"]["1"]["validated"]
    est = c.post("/api/translation/projects/livre/estimate", json={**plan, "redo": True}).json()
    assert est["todo"] == 0
    c.post(url, json={"variant": "essai", "validated": False})
    assert c.post("/api/translation/projects/livre/estimate", json={**plan, "redo": True}).json()["todo"] == 1


def test_a_paragraph_pasted_from_a_web_site_creates_the_part_and_is_checked(client):
    c, tmp = client
    make_project(c, tmp)
    c.put("/api/translation/glossary", json={"text": '[terms]\n"partit" = "s\'en alla"\n', "name": "livre"})
    url = "/api/translation/projects/livre/part/1"
    body = {"variant": "google", "paragraph": 2, "text": "Il dit non et partit.", "origin": "google"}
    r = c.put(url, json=body)
    assert r.status_code == 200 and r.json()["complete"] is False
    assert any("devait être rendu" in i for i in r.json()["issues"])
    part = c.get(url + "?variant=google").json()
    assert [row["fr"] for row in part["rows"]][:3] == [None, "Il dit non et partit.", None]
    assert part["origins"] == {"2": "google"}
    flag = next(f for f in part["flags"] if "devait être rendu" in f["issue"])
    assert flag["paragraphs"] == [2] and flag["marks"][0]["side"] == "en"
    issue = flag["issue"]
    c.post(url + "/acknowledge", json={"variant": "google", "issue": issue})
    again = c.put(url, json={**body, "text": "Il dit <i>non</i> et partit."}).json()
    assert issue not in again["issues"]  # acknowledged: not raised again
    listed = c.get("/api/translation/projects").json()[0]["variants"]["google"]
    assert listed["done"] == 0  # unfinished
    assert c.get("/api/translation/projects/livre").json()["variants"]["google"]["parts"]["1"]["missing"] == 3
    assert (
        c.post("/api/translation/projects/livre/estimate", json={"model": "sonnet", "variant": "google"}).json()["todo"]
        == 1
    )
    assert c.put(url, json={**body, "origin": "pirate"}).status_code == 400
    assert c.put(url, json={**body, "text": "  "}).status_code == 400
    assert c.put(url, json={**body, "paragraph": 9}).status_code == 404


def test_one_paragraph_sent_again_needs_its_ceiling_and_is_only_a_proposal(client):
    c, tmp = client
    make_project(c, tmp)
    c.post("/api/translation/projects/livre/run", json={"model": "sonnet", "variant": "essai", "max_usd": 5})
    wait_for_job(c)
    base = "/api/translation/projects/livre/part/1/paragraph/2"
    body = {"variant": "essai", "model": "sonnet"}
    est = c.post(base + "/estimate", json=body).json()
    assert est["local"] is False and est["usd"] > 0 and est["ceiling"] >= est["usd"]
    assert c.post(base + "/retranslate", json=body).status_code == 409
    r = c.post(base + "/retranslate", json={**body, "max_usd": est["ceiling"], "note": "plus court"})
    assert r.status_code == 200 and r.json()["text"] == "Traduit 2"
    assert c.post(base + "/retranslate", json={**body, "model": "hy-mt2-q4"}).status_code == 412  # no Ollama


def test_the_export_says_how_many_parts_went_in_and_in_how_many_chapters(client):
    c, tmp = client
    make_project(c, tmp)
    c.post("/api/translation/projects/livre/run", json={"model": "sonnet", "max_usd": 5})
    wait_for_job(c)
    r = c.post("/api/translation/projects/livre/export", json={"variant": "sonnet", "layout": "columns"}).json()
    assert (
        r["parts"] == r["total_parts"] == 1 and r["sections"] == 1 and r["with_issues"] == 1
    )  # a part with points to check still goes in


def test_find_then_replace_one_match_or_all_of_them_and_undo(client):
    c, tmp = client
    make_project(c, tmp)
    c.put("/api/translation/glossary", json={"text": '[terms]\n"partit" = "s\'en alla"\n', "name": "livre"})
    url = "/api/translation/projects/livre"
    for k, text in ((2, "Il dit <i>non</i> et partit."), (3, "Deuxième ligne, il partit.")):
        c.put(url + "/part/1", json={"variant": "google", "paragraph": k, "text": text, "origin": "google"})
    find = {"variant": "google", "query": "PARTIT", "replacement": "s'en alla"}
    found = c.post(url + "/search", json=find).json()
    assert found["total"] == 2 and found["paragraphs"] == 2 and found["parts"] == 1
    first = found["hits"][0]
    assert (first["part"], first["paragraph"], first["match"], first["replaced"]) == (1, 2, "partit", "s'en alla")
    assert first["before"] == "Il dit non et " and first["after"] == "."
    assert c.post(url + "/search", json={**find, "side": "en"}).json()["total"] == 1  # the original
    assert c.post(url + "/search", json={**find, "query": "(", "regex": True}).status_code == 400

    one = {**find, "only": [[1, 2, first["start"]]]}
    r = c.post(url + "/replace", json=one).json()
    assert r["replaced"] == 1 and r["undo"] == [{"part": 1, "paragraph": 2, "text": "Il dit <i>non</i> et partit."}]
    part = c.get(url + "/part/1?variant=google").json()
    assert [row["fr"] for row in part["rows"]][1:3] == ["Il dit <i>non</i> et s'en alla.", "Deuxième ligne, il partit."]
    assert not any(i.startswith("§2 ") for i in part["issues"])  # checked again: the glossary is now respected
    assert c.post(url + "/replace", json=one).status_code == 409  # that match is gone

    every = c.post(url + "/replace", json=find).json()
    assert every["replaced"] == 1 and every["paragraphs"] == 1
    assert c.post(url + "/search", json=find).json()["total"] == 0
    assert c.post(url + "/restore", json={"variant": "google", "texts": every["undo"]}).json() == {"restored": 1}
    assert c.post(url + "/search", json=find).json()["total"] == 1

    assert c.post(url + "/replace", json={**find, "side": "en"}).status_code == 400  # the original is never changed
    translation_api.JOB.update(running=True, name="livre", variant="google")
    assert c.post(url + "/replace", json=find).status_code == 409  # not while that version is being translated


def test_a_translation_goes_into_the_library_next_to_its_original_and_is_replaced_when_put_again(tmp_path, monkeypatch):
    import hashlib
    import sqlite3

    from biblio import build_db, series
    from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
    from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA

    data, library = tmp_path / "data", tmp_path / "Bibliotheque"
    data.mkdir()
    shelf = library / "Romans/Science-fiction/Un Auteur"
    shelf.mkdir(parents=True)
    (tmp_path / "structure.toml").write_text(f'library_root = "{library}"\nunsorted = "_A-classer"\n')
    for var, value in (("DATA", data), ("STRUCTURE", tmp_path / "structure.toml"), ("LIBRARY", library)):
        monkeypatch.setenv(f"BIBLIO_{var}", str(value))
    original = make_epub(shelf / "Le-livre.epub")
    man = sqlite3.connect(data / "manifest.db")
    man.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA)
    sha = hashlib.sha1(original.read_bytes()).hexdigest()
    man.execute(
        "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES (?, ?, '.epub', 1, ?, ?, 'copied')",
        (str(original), original.name, sha, str(original)),
    )
    man.execute(
        "INSERT INTO classification(path, category, author, title, source, status) "
        "VALUES (?, 'Romans/Science-fiction', 'Un Auteur', 'Le livre', 'test', 'accepted')",
        (str(original),),
    )
    man.commit()
    man.close()
    build_db.build(data, tmp_path / "structure.toml")
    lib = sqlite3.connect(data / "library.db")
    key = f"{build_db.author_key('Un Auteur')}|{series.fold('La Saga')}"  # as build_db makes it
    lib.execute("UPDATE works SET series = 'La Saga', series_index = 2, series_key = ?, year = 2014", (key,))
    lib.commit()
    translation_api.JOB.update(translation_api.FRESH_JOB)
    c = TestClient(webapp.app)
    assert c.post("/api/translation/projects", json={"name": "livre", "path": str(original)}).status_code == 200
    url = "/api/translation/projects/livre"
    c.put(url + "/part/1", json={"variant": "web", "paragraph": 2, "text": "Il dit non.", "origin": "google"})

    first = c.post(url + "/library", json={"variant": "web", "layout": "fr", "only_translated": False})
    assert first.status_code == 200, first.text
    r = first.json()
    assert r["updated"] is False and r["title"] == "Le livre — traduction" and r["series"] == "La Saga"
    placed = Path(r["path"])
    assert placed.parent == shelf and placed.is_file()
    work = lib.execute(
        "SELECT title, category, language, series, series_index, series_key FROM works WHERE id = ?", (r["work_id"],)
    ).fetchone()
    assert work[:5] == ("Le livre — traduction", "Romans/Science-fiction", "fr", "La Saga", 2)
    assert work[5] == r["series_key"] == key  # in the original's series
    assert epub_meta.read_meta(placed)["series"] == "La Saga"

    c.put(url + "/part/1", json={"variant": "web", "paragraph": 3, "text": "Deuxième.", "origin": "main"})
    again = c.post(url + "/library", json={"variant": "web", "layout": "fr", "only_translated": False}).json()
    assert again["updated"] is True and again["path"] == r["path"] and again["work_id"] == r["work_id"]
    assert lib.execute("SELECT count(*) FROM files WHERE work_id = ?", (r["work_id"],)).fetchone()[0] == 1
    assert c.get(url + "/library").json()["web/fr"]["path"] == r["path"]
    assert list(c.get(url).json()["variants"]) == ["web"]  # where it went is not a version
    bad = {"variant": "library", "paragraph": 1, "text": "x"}
    assert c.put(url + "/part/1", json=bad).status_code == 400

    build_db.build(data, tmp_path / "structure.toml")  # rebuilt from manifest.db: the translation stays as it was put
    lib = sqlite3.connect(data / "library.db")
    rebuilt = lib.execute("SELECT language, series, series_index FROM works WHERE title = 'Le livre — traduction'")
    assert rebuilt.fetchone() == ("fr", "La Saga", 2)
    assert lib.execute("SELECT year FROM works WHERE title = 'Le livre — traduction'").fetchone() == (2014,)


def test_a_conversation_is_estimated_then_answered_and_its_lines_can_be_added(client, monkeypatch):
    c, tmp_path = client
    make_project(c, tmp_path)
    c.post("/api/translation/projects/livre/run", json={"model": "sonnet", "variant": "essai", "max_usd": 5})
    for _ in range(100):
        if not c.get("/api/translation/job").json()["running"]:
            break
        time.sleep(0.05)
    from tests.test_translate import ChatClient

    answer = {"reply": "D'accord.", "translation": "", "glossary": [{"en": "Roci", "fr": ""}], "style": ["Amos jure."]}
    monkeypatch.setattr(translate, "make_client", lambda key: ChatClient(answer))
    logged = []
    monkeypatch.setattr(translation_api.ai, "log_usage", lambda man, what, cost: logged.append(cost))
    url = "/api/translation/projects/livre/part/1/paragraph/2/chat"
    body = {"variant": "essai", "model": "opus", "messages": [{"role": "user", "content": "Et Roci ?"}]}
    est = c.post(url + "/estimate", json=body).json()
    assert est["usd"] > 0 and est["ceiling"] >= est["usd"]
    assert c.post(url, json=body).status_code == 409  # no ceiling
    r = c.post(url, json=body | {"max_usd": est["ceiling"]}).json()
    assert r["reply"] == "D'accord." and r["translation"] == "" and logged
    bad = body | {"messages": [{"role": "assistant", "content": "x"}], "max_usd": 1}
    assert c.post(url, json=bad).status_code == 422  # a conversation starts and ends with the reader

    r = c.post("/api/translation/projects/livre/glossary/add", json={"en": "Roci", "fr": ""})
    assert r.status_code == 200 and r.json()["shared"] is True
    assert c.post("/api/translation/projects/livre/glossary/add", json={"en": "Roci", "fr": ""}).status_code == 409
    r = c.post("/api/translation/projects/livre/style/add", json={"line": "Amos jure."})
    assert r.status_code == 200
    assert "Amos jure." in c.get("/api/translation/style?name=livre").json()["text"]
