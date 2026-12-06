import sqlite3
import time

from biblio.filenames import target_name
from tests.test_import import env  # noqa: F401 - library with « Dune » (epub) by Frank Herbert, outside the library root


def test_names_are_plain_ascii_with_or_without_series():
    assert (
        target_name("Eoin Colfer", "Artemis Fowl : L'Éveil", None, None, ".EPUB")
        == "Eoin-Colfer_Artemis-Fowl-L-Eveil.epub"
    )
    assert target_name("Colfer, Eoin", "Le Complot", "Artemis Fowl", 3, ".epub").endswith("_Artemis-Fowl_03.epub")
    assert (
        target_name("Inconnu(e)", "Œuvres — complètes ☃", None, None, ".pdf") == "Auteur-inconnu_OEuvres-completes.pdf"
    )
    assert target_name(None, "", None, None, ".epub") == "Auteur-inconnu_Sans-titre.epub"
    assert target_name("A et B", "T", "Série", None, ".epub") == "A_T_Serie.epub"  # no number: the series name alone


def wait(client) -> dict:
    for _ in range(200):
        state = client.get("/api/rename/status").json()
        if not state["running"]:
            assert not state["error"], state["error"]
            return state
        time.sleep(0.05)
    raise AssertionError("the job never ended")


def test_rename_in_bulk_follows_manifest_and_library_and_can_be_undone(env):  # noqa: F811
    client, _inbox, _library, data, existing = env
    folder = existing.parent

    only_validated = client.post("/api/rename/preview", json={"scope": "validated"}).json()
    assert only_validated["to_rename"] == 0 and only_validated["left"]["métadonnées non validées"] == 1
    unread = client.post("/api/rename/preview", json={}).json()  # default: only EPUBs known to match their record
    assert unread["to_rename"] == 0 and unread["left"]["EPUB non vérifié"] == 1
    assert client.post("/api/meta/check", json={}).status_code == 200
    for _ in range(200):
        if not client.get("/api/meta/status").json()["running"]:
            break
        time.sleep(0.05)
    matching = client.post("/api/rename/preview", json={}).json()
    assert matching["to_rename"] == 1 and matching["left"]["EPUB différent de la fiche"] == 0

    shown = client.post("/api/rename/preview", json={"scope": "all"}).json()
    assert (
        shown["sample"] == [{"from": "Dune.epub", "to": "Frank-Herbert_Dune.epub"}] and existing.exists()
    )  # preview only

    assert client.post("/api/rename/apply", json={"scope": "all"}).status_code == 200
    state = wait(client)
    renamed = folder / "Frank-Herbert_Dune.epub"
    assert renamed.is_file() and not existing.exists() and state["last_batch_count"] == 1
    man = sqlite3.connect(data / "manifest.db")
    assert man.execute("SELECT dest FROM files").fetchone()[0] == str(renamed)
    lib = sqlite3.connect(data / "library.db")
    assert lib.execute("SELECT path FROM files").fetchone()[0] == str(renamed)
    assert client.get("/api/search", params={"q": "Frank-Herbert_Dune"}).json()["total"] >= 0
    assert client.post("/api/rename/preview", json={"scope": "all"}).json()["to_rename"] == 0  # nothing left to do

    assert client.post("/api/rename/undo").status_code == 200
    state = wait(client)
    assert existing.is_file() and not renamed.exists() and state["last_batch"] is None
    assert sqlite3.connect(data / "manifest.db").execute("SELECT dest FROM files").fetchone()[0] == str(existing)
    assert client.get("/api/rename/report").status_code == 200


def test_bulk_default_skips_epubs_that_differ_from_their_record(env):  # noqa: F811
    client, _inbox, _library, data, existing = env
    lib = sqlite3.connect(data / "library.db")
    lib.execute("UPDATE works SET meta_diff = 1")  # the EPUB says something else than the record
    lib.commit()
    man = sqlite3.connect(data / "manifest.db")
    man.executescript(meta_sync_schema())
    sha = man.execute("SELECT sha1 FROM files").fetchone()[0]
    man.execute("INSERT INTO epub_state(sha1, opf) VALUES (?, '{}')", (sha,))
    man.commit()
    shown = client.post("/api/rename/preview", json={}).json()
    assert shown["to_rename"] == 0 and shown["left"]["EPUB différent de la fiche"] == 1
    assert existing.is_file()


def meta_sync_schema() -> str:
    from biblio import meta_sync

    return meta_sync.SCHEMA
