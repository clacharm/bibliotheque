import time
from pathlib import Path

import pytest

from biblio.web import enrich_api
from biblio.web.import_auto_api import Packaging, compare
from tests.test_import import (
    env,  # noqa: F401 - library with « Dune » (epub) by Frank Herbert
    make_epub,
)


def run(client, action: str, **body) -> dict:
    assert client.post(f"/api/import/auto/{action}", json=body or None).status_code == 200
    for _ in range(200):
        state = client.get("/api/import/auto/status").json()
        if not state["running"]:
            assert not state["error"], state["error"]
            return state
        time.sleep(0.05)
    raise AssertionError("the job never ended")


def plan(client) -> dict[str, dict]:
    return {i["name"]: i for i in client.get("/api/import/auto/plan").json()["items"]}


def test_quality_rules_for_the_same_format():
    old = Packaging(".pdf", 1_000_000)
    assert compare(Packaging(".pdf", 1_000_000), old)[0] == "poubelle"
    assert compare(Packaging(".pdf", 1_100_000), old)[0] == "poubelle"  # a little bigger is not better
    assert compare(Packaging(".pdf", 1_500_000), old)[0] == "remplacer"
    same_text = [1, 2, 3, 4]
    book = Packaging(".epub", 500_000, cover=False, opf=900, chars=100_000, sketch=same_text)
    assert compare(Packaging(".epub", 510_000, True, 900, 100_000, same_text), book)[0] == "remplacer"  # gets a cover
    assert compare(Packaging(".epub", 490_000, False, 900, 90_000, same_text), book)[0] == "poubelle"  # shorter text
    assert compare(Packaging(".epub", 510_000, False, 900, 120_000, same_text), book)[0] == "remplacer"  # fuller text
    other = Packaging(".epub", 510_000, False, 900, 100_000, [100, 200, 300, 400])
    assert compare(other, book)[0] == "verifier"  # another text altogether


def test_analysis_decides_and_changes_nothing_then_apply_sorts_the_inbox(env, trash):  # noqa: F811
    client, inbox, library, data, existing = env
    make_epub(inbox / "Dune copie.epub", "Dune", "Frank Herbert")  # same book, same size as the library's
    shutil_copy = inbox / "Dune identique.epub"
    shutil_copy.write_bytes(existing.read_bytes())  # the very same file
    make_epub(inbox / "Dune bigger.epub", "Dune", "Frank Herbert", extra=b"x" * 50_000)  # same book, much bigger
    (inbox / "Dune.pdf").write_bytes(b"%PDF-1.4 dune" * 5000)  # another format of a book held as epub
    make_epub(inbox / "Neuromancer.epub", "Neuromancer", "William Gibson", extra=b"a" * 100)
    make_epub(
        inbox / "Neuromancer v2.epub", "Neuromancer", "William Gibson", extra=b"a" * 9000
    )  # two copies in the inbox
    make_epub(inbox / "Dune autre auteur.epub", "Dune", "Quelqu'un d'Autre", extra=b"y" * 80_000)

    state = run(client, "analyse", online=False)
    assert state["plan"] == 7
    assert state["stage"] == "Terminé" and not state["stopping"] and state["elapsed"] > 0
    assert sum(state["counts"].values()) == 7 and len(state["recent"]) == 7  # live tally kept for the page
    assert state["dups_inbox"] >= 1
    got = plan(client)
    assert got["Dune identique.epub"]["decision"] == "poubelle" and "identique" in got["Dune identique.epub"]["reason"]
    assert got["Dune copie.epub"]["decision"] == "poubelle"
    assert got["Dune bigger.epub"]["decision"] == "remplacer" and got["Dune bigger.epub"]["existing"]["file_id"]
    assert got["Dune.pdf"]["decision"] == "autre_format"
    assert {got["Neuromancer.epub"]["decision"], got["Neuromancer v2.epub"]["decision"]} == {"importer", "poubelle"}
    assert got["Neuromancer v2.epub"]["decision"] == "importer"  # the bigger of the two copies is kept
    assert got["Dune autre auteur.epub"]["decision"] == "verifier"
    assert (
        len(list(inbox.glob("*"))) == 7 and not (inbox.parent / "Nouveautes_traites" / "importes").exists()
    )  # nothing moved
    report = client.get("/api/import/auto/report").json()
    assert "# Import : analyse" in report["markdown"] and Path(report["path"]).is_file()

    run(client, "apply")
    assert not list(inbox.glob("*"))  # the doubtful one is put aside, with its reason
    aside = inbox.parent / "Nouveautes_a_verifier"
    assert [p.name for p in aside.glob("*.epub")] == ["Dune autre auteur.epub"] and (aside / "raisons.json").is_file()
    traites = inbox.parent / "Nouveautes_traites"
    assert {p.name for p in trash.iterdir()} >= {  # imported originals and the bin: all in the Mac's trash
        "Neuromancer v2.epub", "Dune bigger.epub", "Dune identique.epub", "Neuromancer.epub",
    }  # fmt: skip
    assert not (traites / "importes").exists() and not (traites / "poubelle").exists()  # only reports are kept
    assert any((traites / "rapports").glob("*-applique.md"))
    assert existing.is_file()  # the replaced version is hidden, never deleted

    books = client.get("/api/search", params={"q": "dune"}).json()["items"]
    dune = next(b for b in books if b["title"] == "Dune")
    sizes = sorted(f["size"] for f in dune["files"] if f["ext"] == ".epub")
    assert len(sizes) == 1 and sizes[0] > 50_000  # the bigger epub replaced the old one
    assert any(f["ext"] == ".pdf" for f in dune["files"])  # the pdf came in as another format
    assert any(
        b["title"] == "Neuromancer" for b in client.get("/api/search", params={"q": "neuromancer"}).json()["items"]
    )


def test_online_completion_gives_the_title_and_author_to_match_on(env, monkeypatch):  # noqa: F811
    import httpx

    from biblio.sources import Http

    client, inbox, *_ = env
    make_epub(
        inbox / "fichier-sans-nom.epub", "Dune", "F. Herbert", extra=b"z" * 70_000
    )  # only an initial and the surname

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "openlibrary.org":
            doc = {
                "title": "Dune",
                "author_name": ["Frank Herbert"],
                "first_publish_year": 1965,
                "isbn": ["9782266233200"],
            }
            return httpx.Response(200, json={"docs": [doc]})
        return httpx.Response(404)

    monkeypatch.setattr(
        enrich_api, "make_http", lambda: Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    )
    run(client, "analyse", online=True)
    item = plan(client)["fichier-sans-nom.epub"]
    assert item["author"] == "Frank Herbert" and item["meta"]["source"] == "openlibrary"
    assert item["decision"] == "remplacer"  # recognised as the library's Dune, and much bigger


def test_decisions_can_be_changed_before_applying_and_refused_when_unknown(env, trash):  # noqa: F811
    client, inbox, *_ = env
    make_epub(inbox / "Neuromancer.epub", "Neuromancer", "William Gibson")
    run(client, "analyse", online=False)
    path = plan(client)["Neuromancer.epub"]["path"]
    assert client.post("/api/import/auto/decide", json={"path": path, "decision": "poubelle"}).status_code == 200
    assert client.post("/api/import/auto/decide", json={"path": path, "decision": "nope"}).status_code == 422
    run(client, "apply")
    assert (trash / "Neuromancer.epub").is_file() and not (inbox / "Neuromancer.epub").exists()


@pytest.mark.parametrize("action", ["apply"])
def test_apply_needs_an_analysis_first(env, action):  # noqa: F811
    client, *_ = env
    from biblio.web import import_auto_api

    import_auto_api.PLAN["items"] = []
    assert client.post(f"/api/import/auto/{action}").status_code == 409


def test_reports_can_be_listed_read_and_opened_but_only_ours(env, monkeypatch):  # noqa: F811
    import subprocess

    client, inbox, *_ = env
    make_epub(inbox / "Neuromancer.epub", "Neuromancer", "William Gibson")
    run(client, "analyse", online=False)
    reports = client.get("/api/reports").json()["reports"]
    assert reports and reports[0]["kind"] == "import" and reports[0]["name"].endswith("-analyse.md")
    path = reports[0]["path"]
    assert "# Import : analyse" in client.get("/api/reports/read", params={"path": path}).json()["markdown"]
    called = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: called.append(cmd))
    assert client.post("/api/reports/open", json={"path": path}).status_code == 200
    assert client.post("/api/reports/open", json={"path": path, "reveal": True}).status_code == 200
    assert called[0][:2] == ["open", "-t"] and called[1][:2] == ["open", "-R"]
    assert client.post("/api/reports/open", json={"path": "/etc/hosts"}).status_code == 404
    assert client.get("/api/reports/read", params={"path": str(inbox / "Neuromancer.epub")}).status_code == 404
    assert len(called) == 2  # nothing outside the report folders was ever opened


def test_copy_numbers_group_duplicates_in_inbox():
    from biblio.web import import_auto_api as ia

    assert ia.without_copy_number("Dune (1)") == "Dune"
    assert ia.without_copy_number("Dune - copie 2") == "Dune"
    assert ia.without_copy_number("Harry Potter 2") == "Harry Potter 2"  # a volume number is not a copy

    def item(name, size):
        return {"name": name, "title": name.rsplit(".", 1)[0], "author": None, "ext": ".pdf", "size": size,
                "decision": "importer", "reason": ""}  # fmt: skip

    items = [item("Dune.pdf", 100), item("Dune (1).pdf", 200), item("Autre.pdf", 50)]
    ia.settle_inbox_duplicates(items)
    assert [i["decision"] for i in items] == ["poubelle", "importer", "importer"]
    assert items[0]["group"] == "Dune (1).pdf"


def test_zip_archives_are_unfolded_and_non_books_are_listed_as_ignored(env):  # noqa: F811
    import zipfile

    client, inbox, library, data, existing = env
    make_epub(inbox / "Neuromancer.epub", "Neuromancer", "William Gibson")
    with zipfile.ZipFile(inbox / "Pack.zip", "w") as zf:
        zf.writestr("tome 1.pdf", b"%PDF-1.4 one" * 100)
        zf.writestr("../evil.pdf", b"%PDF-1.4 evil")
        zf.writestr("notes.txt", b"not a book")
    (inbox / "Non confirmé 1.crdownload").write_bytes(b"half")
    (inbox / "Shadow Storms 3,2 mb · 20 aug at 11 19 am").write_bytes(b"x")
    (inbox / "Cassé.zip").write_bytes(b"this is not a zip")

    state = run(client, "analyse", online=False)
    assert state["ignored"] == 3  # the crdownload, the unnamed file and the broken zip
    assert (inbox / "Pack" / "tome 1.pdf").is_file() and not (inbox.parent / "evil.pdf").exists()
    assert (
        not (inbox / "Pack.zip").exists()
        and (inbox.parent / f"{inbox.name}_traites" / "archives" / "Pack.zip").is_file()
    )
    assert (inbox / "Cassé.zip").exists()  # kept in place, the report says why
    assert "tome 1.pdf" in plan(client)
    text = client.get("/api/import/auto/report").json()["markdown"]
    assert "Archives dépliées" in text and "1 livre(s) extrait(s)" in text and "Fichiers ignorés (3)" in text
    assert "téléchargement interrompu" in text


def test_live_mode_moves_each_book_as_it_is_analysed_and_keeps_the_rest(env):  # noqa: F811
    client, inbox, library, data, existing = env
    make_epub(inbox / "Neuromancer.epub", "Neuromancer", "William Gibson", extra=b"a" * 100)
    make_epub(inbox / "Neuromancer (1).epub", "Neuromancer", "William Gibson", extra=b"a" * 100)  # same book twice
    (inbox / "Dune.pdf").write_bytes(b"%PDF-1.4 dune" * 5000)
    state = run(client, "analyse", online=False, live=True)
    assert state["moved"] >= 2
    left = {p.name for p in inbox.rglob("*") if p.is_file()}
    assert "Neuromancer.epub" not in left and "Neuromancer (1).epub" not in left  # one imported, the copy in the bin
    assert client.get("/api/search", params={"q": "Neuromancer"}).json()["total"] == 1
    assert all(i["decision"] == "verifier" for i in plan(client).values())  # only what needs a look stays in the plan
    assert list((inbox.parent / f"{inbox.name}_traites" / "rapports").glob("*-applique.md"))


def make_cbz(path: Path, pages: int, side: int, comicinfo: str = "") -> None:
    import io
    import zipfile

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (side, side), "white").save(buf, "JPEG")
    with zipfile.ZipFile(path, "w") as zf:
        for n in range(pages):
            zf.writestr(f"page{n:03d}.jpg", buf.getvalue() + bytes([n]))
        if comicinfo:
            zf.writestr("ComicInfo.xml", comicinfo)


def test_comics_are_compared_by_pages_then_definition(tmp_path):
    from biblio import comicfile
    from biblio.web.import_auto_api import describe

    mine, more, sharp, cut, other = (tmp_path / f"{n}.cbz" for n in ("mine", "more", "sharp", "cut", "other"))
    make_cbz(mine, 40, 400)
    make_cbz(more, 48, 400)
    make_cbz(sharp, 40, 800)
    make_cbz(cut, 30, 400)
    make_cbz(other, 80, 400)
    assert comicfile.read(mine).pages == 40 and comicfile.read(sharp).pixels == 800 * 800
    old = describe(mine)
    assert compare(describe(more), old)[0] == "remplacer" and "plus de pages" in compare(describe(more), old)[1]
    assert compare(describe(sharp), old) == ("remplacer", "mêmes pages, en meilleure définition")
    assert compare(describe(cut), old)[0] == "poubelle" and "incomplète" in compare(describe(cut), old)[1]
    assert compare(describe(other), old)[0] == "verifier"
    assert compare(describe(old_copy := mine), describe(old_copy))[0] == "poubelle"  # same size


def test_comicinfo_names_the_book_and_a_broken_archive_is_left(env):  # noqa: F811
    client, inbox, library, data, existing = env
    info = "<ComicInfo><Series>Valérian</Series><Number>3</Number><Title>Le Pays sans étoile</Title><Writer>Pierre Christin</Writer></ComicInfo>"
    make_cbz(inbox / "scan001.cbz", 20, 300, info)
    (inbox / "cassee.cbz").write_bytes(b"not an archive at all")
    run(client, "analyse", online=False)
    got = plan(client)
    assert (
        got["scan001.cbz"]["title"] == "Valérian T3 Le Pays sans étoile"
        and got["scan001.cbz"]["author"] == "Pierre Christin"
    )
    assert got["scan001.cbz"]["decision"] == "importer" and got["scan001.cbz"]["pages"] == 20
    assert got["cassee.cbz"]["decision"] == "verifier" and "corrompu" in got["cassee.cbz"]["reason"]


def test_fake_and_broken_epubs_are_caught_before_anything_else(env, monkeypatch, trash):  # noqa: F811
    import zipfile

    from biblio.web import import_auto_api as ia

    monkeypatch.setattr(ia, "AUDIO_MIN_SIZE", 3000)  # a real audiobook is far above 100 MB

    client, inbox, library, data, existing = env
    with zipfile.ZipFile(inbox / "Tome 3 Etincelle.epub", "w") as zf:  # an audiobook under an .epub name
        for n in range(5):
            zf.writestr(f"Chap {n:02d}.mp3", b"ID3" + bytes(1000))
    (inbox / "Cassé.epub").write_bytes(b"PK nothing here")
    with zipfile.ZipFile(inbox / "Vide.epub", "w") as zf:
        zf.writestr("readme.txt", "no book in here")
    make_epub(inbox / "Neuromancer.epub", "Neuromancer", "William Gibson")
    run(client, "analyse", online=False)
    got = plan(client)
    assert got["Tome 3 Etincelle.epub"]["decision"] == "audio" and "audio" in got["Tome 3 Etincelle.epub"]["reason"]
    assert got["Cassé.epub"]["decision"] == "verifier" and got["Vide.epub"]["decision"] == "verifier"
    assert got["Neuromancer.epub"]["decision"] == "importer"
    run(client, "apply")
    traites = inbox.parent / f"{inbox.name}_traites"
    assert (trash / "Tome 3 Etincelle.epub").is_file() and not (inbox / "Tome 3 Etincelle.epub").exists()
    aside = inbox.parent / f"{inbox.name}_a_verifier"
    assert (aside / "Cassé.epub").is_file() and (aside / "Vide.epub").is_file()  # put aside to be looked at
    assert not (inbox / "Cassé.epub").exists()


def test_small_archives_of_audio_are_not_taken_for_audiobooks(tmp_path):
    import zipfile

    from biblio.web.import_auto_api import epub_problem

    small = tmp_path / "small.epub"
    with zipfile.ZipFile(small, "w") as zf:
        for n in range(5):
            zf.writestr(f"{n}.mp3", b"ID3" + bytes(100))
    assert epub_problem(small)[0] == "verifier"  # under 100 MB: not an audiobook, but still not an EPUB


def test_an_online_only_dropbox_file_is_not_waited_for_forever(tmp_path, monkeypatch):
    from biblio.web import import_auto_api as auto

    book = tmp_path / "a.epub"
    book.write_bytes(b"x")
    assert auto.available(book)
    assert not auto.available(tmp_path / "missing.epub")

    class Online:
        st_flags = auto.DATALESS

    monkeypatch.setattr(auto.os, "stat", lambda path: Online())
    monkeypatch.setattr("builtins.open", lambda *a, **k: __import__("time").sleep(5))  # Dropbox never answers
    assert not auto.available(book, wait=0.05)
