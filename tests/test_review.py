import zipfile
from pathlib import Path

from biblio.diagnose import diagnose
from biblio.salvage import drop_pages, salvage_zip
from tests.test_import import env, make_epub  # noqa: F401
from tests.test_import_auto import make_cbz, run


def cut(src: Path, dst: Path, keep: float) -> None:
    raw = src.read_bytes()
    dst.write_bytes(raw[: int(len(raw) * keep)])


def with_page(path: Path) -> None:
    """The minimal test EPUBs have no text page, which the diagnosis rightly reports."""
    with zipfile.ZipFile(path, "a") as zf:
        zf.writestr("ch1.xhtml", "<html><body><p>Il était une fois.</p></body></html>")


def big_epub(path: Path) -> None:
    make_epub(path, "Dune", "Frank Herbert", extra=b"".join(bytes([i % 251]) * 40 for i in range(4000)))
    with_page(path)


def test_diagnosis_says_why_a_file_is_broken(tmp_path):
    empty = tmp_path / "a.epub"
    empty.write_bytes(b"")
    assert "vide" in diagnose(empty)["problems"][0]
    zeros = tmp_path / "b.epub"
    zeros.write_bytes(bytes(5000))
    assert "zéros" in diagnose(zeros)["problems"][0]
    web = tmp_path / "c.epub"
    web.write_bytes(b"<!DOCTYPE html><html><head><title>Connexion requise</title></head></html>")
    assert "page web" in diagnose(web)["problems"][0] and "Connexion requise" in diagnose(web)["problems"][0]
    rar = tmp_path / "d.cbz"
    rar.write_bytes(b"Rar!\x1a\x07\x00" + bytes(100))
    assert "RAR" in diagnose(rar)["problems"][0]
    pdf = tmp_path / "e.pdf"
    pdf.write_bytes(b"%PDF-1.4\n" + b"x" * 3000)
    assert "coupé" in diagnose(pdf)["problems"][0]
    good = tmp_path / "f.epub"
    make_epub(good, "Dune", "Frank Herbert")
    with_page(good)
    assert diagnose(good)["ok"]


def test_a_cut_epub_is_diagnosed_then_salvaged(tmp_path):
    whole = tmp_path / "whole.epub"
    big_epub(whole)
    part = tmp_path / "part.epub"
    cut(whole, part, 0.6)
    found = diagnose(part)
    assert not found["ok"] and "coupée" in found["problems"][0]
    fixed = tmp_path / "fixed.epub"
    kept, lost = salvage_zip(part, fixed, epub=True)
    assert kept >= 1 and zipfile.is_zipfile(fixed)
    with zipfile.ZipFile(fixed) as zf:
        assert zf.namelist()[0] == "mimetype" and zf.testzip() is None


def test_drop_pages_and_missing_pages_are_reported(tmp_path):
    cbz = tmp_path / "bd.cbz"
    make_cbz(cbz, 5, 50)
    out = tmp_path / "bd2.cbz"
    assert drop_pages(cbz, out, {0, 4}) == 3
    empty = tmp_path / "vide.cbz"
    with zipfile.ZipFile(empty, "w") as zf:
        zf.writestr("note.txt", "x")
    assert "Aucune image" in diagnose(empty)["problems"][0]


def test_review_api_lists_reads_edits_repairs_and_decides(env, trash):  # noqa: F811
    client, inbox, library, data, existing = env
    whole = inbox.parent / "src.epub"
    big_epub(whole)
    cut(whole, inbox / "Coupé.epub", 0.6)
    make_epub(inbox / "Dune autre auteur.epub", "Dune", "Quelqu'un d'Autre", extra=b"y" * 80_000)
    with_page(inbox / "Dune autre auteur.epub")
    make_cbz(inbox / "bd.cbz", 4, 60)
    run(client, "analyse", online=False)
    run(client, "apply")
    listing = client.get("/api/review/list").json()
    names = {i["name"]: i for i in listing["items"]}
    assert {"Coupé.epub", "Dune autre auteur.epub"} <= set(names) and "coupée" in names["Coupé.epub"]["reason"]

    ok = names["Dune autre auteur.epub"]["path"]
    info = client.get("/api/review/info", params={"path": ok}).json()
    assert info["diagnosis"]["ok"] and info["library"] and info["read_as"] == "epub"
    assert client.get("/api/review/file", params={"path": ok}).status_code == 200
    assert client.get("/api/review/file", params={"path": str(data / "library.db")}).status_code == 403

    edited = client.post("/api/review/meta", json={"path": ok, "title": "Dune (autre)", "author": "Quelqu'un d'Autre"})
    assert edited.status_code == 200 and "title" in edited.json()["changed"]
    assert (inbox.parent / "Nouveautes_a_verifier" / "_originaux" / "Dune autre auteur.epub").is_file()

    broken = names["Coupé.epub"]["path"]
    fixed = client.post("/api/review/repair", json={"path": broken}).json()
    assert fixed["kept"] >= 1 and Path(fixed["path"]).is_file() and not Path(broken).exists()

    assert client.post("/api/review/action", json={"path": fixed["path"], "action": "trash"}).status_code == 200
    assert any("réparé" in p.name for p in trash.iterdir())
    done = client.post("/api/review/action", json={"path": ok, "action": "import"})
    assert done.status_code == 200 and "Importé" in done.json()["message"]
    assert not client.get("/api/review/list").json()["items"]


def test_formats_page_is_served(env):  # noqa: F811
    client = env[0]
    page = client.get("/formats")
    assert page.status_code == 200 and "AZW3" in page.text and "CBZ" in page.text


def wait_audit(client) -> dict:
    import time

    for _ in range(200):
        st = client.get("/api/audit/status").json()
        if not st["running"]:
            assert not st["error"], st["error"]
            return st
        time.sleep(0.05)
    raise AssertionError("the check never ended")


def test_library_audit_lists_the_broken_files_and_caches(env):  # noqa: F811
    client, inbox, library, data, existing = env
    cut(existing, existing.with_name("Cassé.epub"), 0.5)  # a file the library holds that is cut
    assert client.post("/api/audit/library/start", json={}).status_code == 200
    st = wait_audit(client)
    assert st["total"] >= 1 and st["library_found"] >= 1
    found = client.get("/api/audit/results", params={"kind": "library"}).json()["items"]
    assert all(i["problems"] for i in found) and any("Dune" in i["title"] for i in found)
    client.post("/api/audit/library/start", json={})
    assert wait_audit(client)["skipped"] >= 1  # unchanged files are not read again


def test_legacy_originals_are_matched_by_hash_then_trashed_or_sent_back(env, trash):  # noqa: F811
    client, inbox, library, data, existing = env
    parked = inbox.parent / f"{inbox.name}_traites" / "importes"
    parked.mkdir(parents=True)
    (parked / "Dune.epub").write_bytes(existing.read_bytes())  # same hash as the library's file
    make_epub(parked / "Inconnu.epub", "Inconnu", "Personne", extra=b"z" * 500)
    poubelle = inbox.parent / f"{inbox.name}_traites" / "poubelle"
    poubelle.mkdir()
    (poubelle / "Reste.epub").write_bytes(b"jamais touche")
    assert client.post("/api/audit/legacy/start").status_code == 200
    st = wait_audit(client)
    assert st["legacy_safe"] == 1 and st["legacy_unknown"] == 1
    moved = client.post("/api/audit/legacy/trash").json()
    assert moved["moved"] == 1 and (trash / "Dune.epub").is_file() and not (parked / "Dune.epub").exists()
    back = client.post("/api/audit/legacy/back").json()
    assert back["moved"] == 1 and (inbox / "a_reanalyser" / "Inconnu.epub").is_file()
    assert (poubelle / "Reste.epub").is_file()  # the bin folder is never touched
