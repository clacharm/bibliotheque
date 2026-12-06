import time
import zipfile

from biblio import epub_meta
from tests.test_import import (
    env,  # noqa: F401 - library with « Dune » (epub) by Frank Herbert
)


def job(client, action: str, **body) -> dict:
    assert client.post(f"/api/meta/{action}", json=body).status_code == 200
    for _ in range(300):
        state = client.get("/api/meta/status").json()
        if not state["running"]:
            assert not state["error"], state["error"]
            return state
        time.sleep(0.05)
    raise AssertionError("the job never ended")


def dune(client):
    book = next(b for b in client.get("/api/search", params={"q": "dune"}).json()["items"] if b["title"] == "Dune")
    return book["id"], next(f for f in book["files"] if f["ext"] == ".epub")["id"]


def test_a_difference_is_shown_validated_by_hand_and_written_into_the_epub(env, tmp_path):  # noqa: F811
    client, _, _, data, existing = env
    work_id, file_id = dune(client)
    assert client.get(f"/api/meta/file/{file_id}").json()["differences"] == []  # library and book agree

    client.patch(
        f"/api/works/{work_id}", json={"year": 1965, "publisher": "Pocket", "language": "fr"}
    )  # edits in the library
    got = client.get(f"/api/meta/file/{file_id}").json()
    assert got["differences"] == ["year", "publisher", "language"] and got["epub"]["year"] is None
    assert (
        next(b for b in client.get("/api/search", params={"q": "dune"}).json()["items"] if b["id"] == work_id)[
            "meta_diff"
        ]
        == 1
    )

    res = client.post(f"/api/meta/work/{work_id}/validate")
    assert (
        res.status_code == 200 and res.json()["validated"] and res.json()["changed"] >= 3 and not res.json()["problems"]
    )
    now = epub_meta.read_meta(existing)
    assert now["year"] == 1965 and now["publisher"] == "Pocket" and now["language"] == "fr" and now["title"] == "Dune"
    assert not (data / "epub-originaux").exists()  # checked by hand: certain, so no copy of the original takes room
    with zipfile.ZipFile(existing) as z:
        assert z.testzip() is None
    again = client.get(f"/api/meta/file/{file_id}").json()
    assert again["differences"] == [] and again["validated"] and again["written_at"]
    assert (
        next(b for b in client.get("/api/search", params={"q": "dune"}).json()["items"] if b["id"] == work_id)[
            "meta_diff"
        ]
        == 0
    )
    assert client.post(f"/api/meta/work/{work_id}/validate").json()["changed"] == 0  # nothing left to write


def test_the_library_wide_check_flags_and_the_write_job_only_touches_validated_books(env):  # noqa: F811
    client, _, _, _, existing = env
    work_id, _ = dune(client)
    client.patch(
        f"/api/works/{work_id}", json={"publisher": "Robert Laffont", "year": 1970}
    )  # accepted by hand: validated
    state = job(client, "check")
    assert state["read"] == 1 and state["flagged"] == 1
    assert "diffèrent" in client.get("/api/meta/report").json()["markdown"]

    state = job(client, "write", accept_from=None)
    assert state["flagged"] == 0 and state["written"] == 1
    assert epub_meta.read_meta(existing)["publisher"] == "Robert Laffont"
    assert "réécrits" in client.get("/api/meta/report").json()["markdown"].lower()
    state = job(client, "write", accept_from=None)
    assert "EPUB réécrits : **0**" in client.get("/api/meta/report").json()["markdown"]


def test_non_epub_files_and_unknown_files_are_refused(env):  # noqa: F811
    client, *_ = env
    assert client.get("/api/meta/file/9999").status_code == 404
    assert client.post("/api/meta/work/9999/validate").status_code == 404


def test_an_original_is_kept_only_when_the_metadata_is_not_certain(env):  # noqa: F811
    import sqlite3

    client, _, _, data, existing = env
    work_id, file_id = dune(client)
    sha = sqlite3.connect(data / "library.db").execute("SELECT sha1 FROM files WHERE id = ?", (file_id,)).fetchone()[0]
    client.patch(f"/api/works/{work_id}", json={"publisher": "Pocket"})
    man = sqlite3.connect(data / "manifest.db")
    man.execute(
        "UPDATE enrichment SET source = 'openlibrary', confidence = 0.6 WHERE sha1 = ?", (sha,)
    )  # accepted, but unsure
    man.commit()
    before = existing.read_bytes()
    job(client, "write", accept_from=None)
    kept = list((data / "epub-originaux").glob("*.epub"))
    assert len(kept) == 1 and kept[0].read_bytes() == before and epub_meta.read_meta(existing)["publisher"] == "Pocket"
    man.execute("UPDATE enrichment SET confidence = 0.95 WHERE sha1 = ?", (sha,))  # sure: nothing more to keep
    man.commit()
    client.patch(f"/api/works/{work_id}", json={"publisher": "Folio"})
    man.execute("UPDATE enrichment SET source = 'openlibrary', confidence = 0.95 WHERE sha1 = ?", (sha,))
    man.commit()
    job(client, "write", accept_from=None)
    assert (
        len(list((data / "epub-originaux").glob("*.epub"))) == 1
        and epub_meta.read_meta(existing)["publisher"] == "Folio"
    )


def test_a_limit_stops_a_run_early_and_the_next_one_goes_on(env):  # noqa: F811
    client, _, _, _, existing = env
    work_id, _ = dune(client)
    client.patch(f"/api/works/{work_id}", json={"publisher": "Pocket"})
    state = job(client, "check", limit=1)
    assert state["read"] == 1
    state = job(client, "write", accept_from=None, limit=1)
    assert state["written"] == 1 and epub_meta.read_meta(existing)["publisher"] == "Pocket"
    job(client, "write", accept_from=None, limit=1)
    assert (
        "EPUB réécrits : **0**" in client.get("/api/meta/report").json()["markdown"]
    )  # known up to date: not opened again
