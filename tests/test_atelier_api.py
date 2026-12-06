import json
import sqlite3
from pathlib import Path

from biblio import epubwork
from tests.test_editor_api import (
    env,  # noqa: F401 - the same library, book and data directory
    sha1,
)


def url(ids, path=""):
    return f"/api/atelier/{ids['.epub']}{path}"


def test_overview_lists_chapters_and_the_tools(env):  # noqa: F811
    client, ids, *_ = env
    res = client.get(url(ids)).json()
    names = [f["name"] for f in res["files"]]
    assert names[0] == "OEBPS/c0.xhtml" and res["files"][0]["chapter"] and "OEBPS/content.opf" in names
    assert res["ops"] == [] and not res["dirty"] and res["problems"] == {}
    assert {c["id"] for c in res["cleaners"]} >= {"double_spaces", "join_broken_paragraphs"}
    assert client.get(f"/api/atelier/{ids['.pdf']}").status_code == 422


def test_file_text_and_original_and_preview_are_served(env):  # noqa: F811
    client, ids, *_ = env
    page = client.get(url(ids, "/file"), params={"name": "OEBPS/c0.xhtml"}).json()
    assert "<h1>Chapitre 1</h1>" in page["text"] and page["kind"] == "html" and not page["changed"]
    raw = client.get(url(ids, "/raw/OEBPS/c0.xhtml"))
    assert raw.status_code == 200 and raw.headers["content-type"].startswith("text/html")
    assert "default-src 'none'" in raw.headers["content-security-policy"]  # no script can run in the preview
    assert client.get(url(ids, "/raw/nothing.xhtml")).status_code == 404


def test_search_replace_history_and_undo(env):  # noqa: F811
    client, ids, *_ = env
    body = {"pattern": "rnilitaire", "replace": "militaire", "regex": False, "scope": "text"}
    found = client.post(url(ids, "/search"), json=body).json()
    assert found["total"] == 4  # 2 paragraphs + the <title> of the 2 chapters
    assert found["files"][0]["matches"][0]["becomes"] == "militaire"
    assert client.post(url(ids, "/replace"), json={**body, "expected": 9}).status_code == 409
    state = client.post(url(ids, "/replace"), json={**body, "expected": 4}).json()
    assert state["dirty"] and state["ops"][0]["count"] == 4 and state["files"][0]["changed"]
    assert client.post(url(ids, "/search"), json=body).json()["total"] == 0  # searches the working copy
    assert client.post(url(ids, "/replace"), json=body).status_code == 422  # nothing left to replace
    assert client.post(url(ids, "/search"), json={"pattern": "(x"}).status_code == 422
    state = client.delete(url(ids, "/ops/0")).json()
    assert state["ops"] == [] and not state["dirty"]
    assert client.post(url(ids, "/search"), json=body).json()["total"] == 4
    assert client.delete(url(ids, "/ops/5")).status_code == 404


def test_cleaners_preview_then_apply(env):  # noqa: F811
    client, ids, *_ = env
    counts = client.post(url(ids, "/clean/preview"), json={"ids": ["apostrophes", "double_spaces"]}).json()["counts"]
    assert counts["double_spaces"] == 0
    state = client.post(url(ids, "/clean"), json={"ids": ["space_before_comma"]})
    assert state.status_code == 422  # nothing to do: no useless operation in the history
    assert client.post(url(ids, "/clean"), json={"ids": ["unknown"]}).status_code == 422


def test_hand_edit_of_a_file_and_going_back_to_the_original(env):  # noqa: F811
    client, ids, *_ = env
    original = client.get(url(ids, "/file"), params={"name": "OEBPS/c0.xhtml"}).json()["text"]
    edited = original.replace("<h1>Chapitre 1</h1>", "<h1>Premier</h1>")
    state = client.post(url(ids, "/file"), json={"name": "OEBPS/c0.xhtml", "content": edited}).json()
    assert state["ops"][0]["op"] == "file" and state["dirty"]
    got = client.get(url(ids, "/file"), params={"name": "OEBPS/c0.xhtml"}).json()
    assert "Premier" in got["text"] and got["changed"]
    old = client.get(url(ids, "/file"), params={"name": "OEBPS/c0.xhtml", "original": True}).json()
    assert "Chapitre 1" in old["text"]
    state = client.post(url(ids, "/file"), json={"name": "OEBPS/c0.xhtml", "content": original}).json()
    assert state["ops"] == []


def test_saving_writes_a_new_book_and_keeps_the_original(env):  # noqa: F811
    client, ids, source, data, library = env
    before = source.read_bytes()
    assert client.post(url(ids, "/save")).status_code == 422  # nothing to save
    client.post(url(ids, "/replace"), json={"pattern": "rnilitaire", "replace": "militaire", "regex": False})
    client.post(url(ids, "/css"), json={"preset": "roman"})
    res = client.post(url(ids, "/save")).json()
    out = Path(res["path"])

    assert source.read_bytes() == before
    assert out.name == "Dune (nettoyé).epub" and out.parent == library / "_EPUB-corriges" / "Frank Herbert" / "Dune"
    files = epubwork.load(out)
    assert b"militaire" in files["OEBPS/c0.xhtml"] and "OEBPS/Styles/atelier.css" in files
    assert not epubwork.malformed(files)

    man = sqlite3.connect(data / "manifest.db")
    assert man.execute("SELECT status FROM classification WHERE path = ?", (str(out),)).fetchone() == ("accepted",)
    assert man.execute("SELECT 1 FROM hidden_files WHERE sha1 = ?", (sha1(source),)).fetchone()
    lib = sqlite3.connect(data / "library.db")
    assert [r[0] for r in lib.execute("SELECT path FROM files WHERE ext = '.epub'")] == [str(out)]
    side = json.loads(next((data / "atelier").glob("*.json")).read_text())
    assert [o["op"] for o in side["ops"]] == ["replace", "css"] and side["output"]["path"] == str(out)

    # reopened on its own result, the workshop works on the original again: operations are still there
    again = client.get(f"/api/atelier/{res['file_id']}").json()
    assert [o["op"] for o in again["ops"]] == ["replace", "css"] and not again["dirty"]


def test_markup_broken_by_a_replacement_blocks_saving_unless_forced(env):  # noqa: F811
    client, ids, *_ = env
    state = client.post(
        url(ids, "/replace"), json={"pattern": "</body>", "replace": "", "regex": False, "scope": "html"}
    ).json()
    assert "OEBPS/c0.xhtml" in state["problems"]
    blocked = client.post(url(ids, "/save"))
    assert blocked.status_code == 409 and "XML valide" in blocked.json()["detail"]
    assert client.post(url(ids, "/save"), json={"force": True}).status_code == 200


def test_paragraph_editor_preserves_markup_and_rejects_stale_edits(env):  # noqa: F811
    from xml.etree import ElementTree as ET

    client, ids, *_ = env
    name = "OEBPS/c0.xhtml"
    file = client.get(url(ids, "/file"), params={"name": name}).json()
    target = file["paragraphs"][1]
    edited = target["text"].replace("lendemain", "surlendemain") + " Stone & Sibbets < 3."
    body = {"name": name, "index": target["index"], "expected": target["text"], "text": edited}
    assert client.post(url(ids, "/paragraph"), json=body).status_code == 200
    raw = client.get(url(ids, "/file"), params={"name": name}).json()["text"]
    ET.fromstring(raw)
    assert "&amp; Sibbets &lt; 3." in raw
    assert raw.replace("surlendemain", "lendemain").replace(" Stone &amp; Sibbets &lt; 3.", "") == file["text"]
    assert client.post(url(ids, "/paragraph"), json=body).status_code == 409


def test_paragraph_correction_keeps_inline_links_and_italics(env):  # noqa: F811
    client, ids, *_ = env
    name = "OEBPS/c0.xhtml"
    file = client.get(url(ids, "/file"), params={"name": name}).json()
    content = file["text"].replace("<h1>Chapitre 1</h1>", '<h1 id="chapter">Chapitre <i>1</i></h1>')
    client.post(url(ids, "/file"), json={"name": name, "content": content})
    assert (
        client.post(
            url(ids, "/paragraph"), json={"name": name, "index": 0, "expected": "Chapitre 1", "text": "Chapitre 2"}
        ).status_code
        == 200
    )
    raw = client.get(url(ids, "/file"), params={"name": name}).json()["text"]
    assert '<h1 id="chapter">Chapitre <i>2</i></h1>' in raw


def test_selected_paragraphs_are_joined_with_one_space_and_merge_is_undoable(env):  # noqa: F811
    client, ids, *_ = env
    name = "OEBPS/c0.xhtml"
    file = client.get(url(ids, "/file"), params={"name": name}).json()
    rows = file["paragraphs"][1:3]
    body = {"name": name, "indices": [p["index"] for p in rows], "expected": [p["text"] for p in rows]}
    response = client.post(url(ids, "/paragraphs/merge"), json=body)
    assert response.status_code == 200
    current = client.get(url(ids, "/file"), params={"name": name}).json()
    assert len(current["paragraphs"]) == len(file["paragraphs"]) - 1
    assert current["paragraphs"][1]["text"] == rows[0]["text"] + " " + rows[1]["text"]
    assert client.post(url(ids, "/paragraphs/merge"), json=body).status_code == 409
    client.delete(url(ids, "/ops/0"))
    assert client.get(url(ids, "/file"), params={"name": name}).json()["text"] == file["text"]


def test_workshop_score_analyses_unsaved_working_copy_and_points_to_bad_xml(env):  # noqa: F811
    client, ids, *_ = env
    name = "OEBPS/c0.xhtml"
    raw = client.get(url(ids, "/file"), params={"name": name}).json()["text"]
    client.post(url(ids, "/file"), json={"name": name, "content": raw.replace("Chapitre 1", "Stone & Sibbets")})
    result = client.get(url(ids, "/score")).json()
    issue = next(i for i in result["issues"] if i["id"] == "xml")
    assert issue["locations"][0]["file"] == name and "Stone & Sibbets" in issue["locations"][0]["snippet"]
