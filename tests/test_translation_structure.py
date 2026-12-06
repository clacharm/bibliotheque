import pytest

from biblio import translate, translation_structure
from biblio.web import translation_api
from tests.test_translation_api import client  # noqa: F401


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("BIBLIO_DATA", str(tmp_path))
    folder = translate.project_dir("livre")
    folder.mkdir(parents=True)
    parts = [
        {
            "id": i,
            "section": "chapter.xhtml" if i < 4 else "next.xhtml",
            "title": f"Partie {i}",
            "words": 2,
            "blocks": [["p", f"Source {i}"], ["hr", ""], ["p", f"Fin {i}"]],
        }
        for i in range(1, 5)
    ]
    book = {"title": "Livre", "author": "Auteur", "parts": parts}
    translate.write_json(folder / "source.json", book)
    for variant in ["opus", "manuel"]:
        translate.write_json(
            folder / f"{variant}.json",
            {
                "model": "web",
                "parts": {
                    str(i): {
                        "paragraphs": [f"{variant} début {i}", f"{variant} fin {i}"],
                        "issues": ["§2 : à revoir"],
                        "origins": {"2": "main"},
                        "acknowledged": ["§1 : vu"],
                        "usd": 0.1,
                        "input_tokens": 10,
                        "output_tokens": 20,
                        "reused": 0,
                        "validated": True,
                    }
                    for i in [1, 3, 4]
                },
            },
        )
    return folder


def test_merge_preserves_alignment_flags_origins_and_every_version(project):
    result = translation_structure.change("livre", "merge", [1, 2, 3])
    assert result["parts"] == 2
    book = translate.load_book("livre")
    assert len(book["parts"][0]["blocks"]) == 9
    assert book["parts"][1]["id"] == 2 and book["parts"][1]["section"] == "next.xhtml"
    for v in ["opus", "manuel"]:
        got = translate.load_variant("livre", v)["parts"]
        assert got["1"]["paragraphs"] == [f"{v} début 1", f"{v} fin 1", "", "", f"{v} début 3", f"{v} fin 3"]
        assert got["1"]["issues"] == ["§2 : à revoir", "§6 : à revoir"]
        assert got["1"]["acknowledged"] == ["§1 : vu", "§5 : vu"]
        assert got["1"]["origins"] == {"2": "main", "6": "main"}
        assert not got["1"]["validated"] and got["1"]["input_tokens"] == 20
        assert got["2"]["paragraphs"][-1] == f"{v} fin 4"


def test_delete_renumbers_translations_and_undo_restores_the_entire_project(project):
    before = translation_structure.documents("livre")
    translation_structure.change("livre", "delete", [1, 2])
    assert translate.load_variant("livre", "opus")["parts"]["1"]["paragraphs"][-1] == "opus fin 3"
    translation_structure.undo("livre")
    assert translation_structure.documents("livre") == before
    # Undo itself is reversible, without deleting any backup.
    translation_structure.undo("livre")
    assert len(translate.load_book("livre")["parts"]) == 2


def test_insert_keeps_versions_aligned_and_can_create_a_new_chapter(project):
    translation_structure.change(
        "livre",
        "insert",
        [],
        after=1,
        title="Ajout",
        text="Premier & suivant.\n\nDernier <i>mot</i>.",
        new_chapter=True,
    )
    book = translate.load_book("livre")
    assert book["parts"][1]["blocks"][0] == ["h1", "Ajout"]
    assert "added-" in book["parts"][1]["section"]
    assert book["parts"][1]["blocks"][1][1] == "Premier &amp; suivant."
    assert set(translate.load_variant("livre", "opus")["parts"]) == {"1", "4", "5"}
    assert translate.load_variant("livre", "opus")["parts"]["4"]["paragraphs"][-1] == "opus fin 3"


@pytest.mark.parametrize(
    ("action", "ids"), [("merge", [1, 3]), ("merge", [3, 4]), ("delete", [1, 2, 3, 4]), ("delete", [99])]
)
def test_invalid_operations_leave_all_documents_untouched(project, action, ids):
    before = translation_structure.documents("livre")
    with pytest.raises(translate.TranslateError):
        translation_structure.change("livre", action, ids)
    assert translation_structure.documents("livre") == before


def test_structure_route_refuses_changes_during_a_translation(client):  # noqa: F811
    c, _tmp = client
    folder = translate.project_dir("livre")
    folder.mkdir(parents=True)
    translate.write_json(folder / "source.json", {"title": "Livre", "author": "", "parts": []})
    translation_api.JOB["running"] = True
    try:
        assert (
            c.post("/api/translation/projects/livre/structure", json={"action": "insert", "text": "Hello"}).status_code
            == 409
        )
    finally:
        translation_api.JOB["running"] = False
