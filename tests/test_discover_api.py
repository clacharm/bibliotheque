from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from biblio.web import app as webapp


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    import sqlite3

    from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
    from biblio.web import import_api

    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("BIBLIO_DATA", str(data))
    monkeypatch.setenv("BIBLIO_INBOX", str(tmp_path / "Nouveautes"))
    (tmp_path / "Nouveautes").mkdir()
    key = tmp_path / "CLE"
    (key / "Livres").mkdir(parents=True)
    (key / "Livres" / "a.epub").write_bytes(b"A" * 100)
    (key / "Livres" / "b.pdf").write_bytes(b"B" * 200)
    (key / "Livres" / "notes.txt").write_bytes(b"x")
    (key / ".hidden.epub").write_bytes(b"h")
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(MANIFEST_SCHEMA)
    m.execute(
        "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES ('/o/b.pdf', 'b.pdf', '.pdf', 200, ?, '/d/b.pdf', 'copied')",
        (import_api.sha1_of(key / "Livres" / "b.pdf"),),
    )
    m.commit()
    return TestClient(webapp.app), key, tmp_path


def test_scan_lists_books_by_extension_and_flags_the_known_ones(env):
    client, key, _ = env
    r = client.post("/api/discover/scan", json={"directory": str(key)}).json()
    assert r["total"] == 2 and r["new"] == 1 and r["by_ext"] == {".epub": 1, ".pdf": 1}
    assert {i["name"]: i["in_library"] for i in r["items"]} == {"a.epub": False, "b.pdf": True}
    only = client.post("/api/discover/scan", json={"directory": str(key), "extensions": ["pdf"]}).json()
    assert [i["name"] for i in only["items"]] == ["b.pdf"]


def test_copy_never_moves_and_stays_inside_the_scanned_folder(env):
    client, key, tmp = env
    ok = str(key / "Livres" / "a.epub")
    r = client.post("/api/discover/copy", json={"directory": str(key), "paths": [ok, "/etc/passwd"]}).json()
    assert r["copied"] == 1 and "refusé" in r["results"][1]["error"]
    assert (key / "Livres" / "a.epub").exists()
    assert (tmp / "Nouveautes/Trouves/CLE/Livres/a.epub").read_bytes() == b"A" * 100
    again = client.post("/api/discover/copy", json={"directory": str(key), "paths": [ok]}).json()
    assert again["copied"] == 0


def test_missing_or_system_folders_are_refused(env):
    client, _, tmp = env
    assert client.post("/api/discover/scan", json={"directory": str(tmp / "nope")}).status_code == 404
    assert client.post("/api/discover/scan", json={"directory": "/usr"}).status_code == 422  # /usr existe sur macOS et Linux
