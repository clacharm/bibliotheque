import sqlite3
from pathlib import Path

from biblio import libpath


def test_relative_and_resolve_round_trip(tmp_path):
    lib = tmp_path / "Bibliotheque"
    assert libpath.relative(lib / "BD/Asterix.pdf", lib) == "BD/Asterix.pdf"
    assert libpath.resolve("BD/Asterix.pdf", lib) == str(lib / "BD/Asterix.pdf")
    assert libpath.relative("/elsewhere/x.pdf", lib) == "/elsewhere/x.pdf"  # outside: kept
    assert libpath.resolve("/elsewhere/x.pdf", lib) == "/elsewhere/x.pdf"  # an old absolute path still works
    assert libpath.resolve(None, lib) is None


def test_the_setting_of_this_machine_wins_over_the_shared_structure(tmp_path, monkeypatch):
    monkeypatch.delenv("BIBLIO_LIBRARY", raising=False)
    structure = tmp_path / "structure.toml"
    structure.write_text('library_root = "/Volumes/SSD/Bibliotheque_Cedric"\n')
    assert libpath.source(tmp_path, structure) == (Path("/Volumes/SSD/Bibliotheque_Cedric"), "structure")
    libpath.set_root(Path("/home/me/Dropbox/Bibliotheque_Cedric"), tmp_path)
    assert libpath.source(tmp_path, structure) == (Path("/home/me/Dropbox/Bibliotheque_Cedric"), "machine")
    monkeypatch.setenv("BIBLIO_LIBRARY", "/tmp/x")
    assert libpath.source(tmp_path, structure)[1] == "environnement"


def test_migration_makes_library_paths_relative_and_leaves_the_others(tmp_path):
    db = sqlite3.connect(tmp_path / "manifest.db")
    db.execute("CREATE TABLE files(path TEXT, dest TEXT)")
    db.execute("CREATE TABLE moves(src TEXT, dst TEXT)")
    db.executemany(
        "INSERT INTO files VALUES (?, ?)",
        [("a", "/Vol/Lib_100%/BD/a.pdf"), ("b", "/Vol/Livres_la_totales/b.pdf"), ("c", "Romans/c.epub")],
    )
    db.execute("INSERT INTO moves VALUES ('/Vol/Livres_la_totales/b.pdf', '/Vol/Lib_100%/BD/b.pdf')")
    db.commit()
    db.close()
    assert libpath.migrate(tmp_path, Path("/Vol/Lib_100%"), dry_run=True)["files.dest"] == 1
    libpath.migrate(tmp_path, Path("/Vol/Lib_100%"), dry_run=False)
    db = sqlite3.connect(tmp_path / "manifest.db")
    assert [r[0] for r in db.execute("SELECT dest FROM files ORDER BY path")] == [
        "BD/a.pdf", "/Vol/Livres_la_totales/b.pdf", "Romans/c.epub",
    ]  # fmt: skip
    assert db.execute("SELECT src, dst FROM moves").fetchone() == ("/Vol/Livres_la_totales/b.pdf", "BD/b.pdf")


def test_changing_the_library_folder_repoints_every_book(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
    from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
    from biblio.web import app as webapp

    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "structure.toml").write_text('library_root = "/unused"\nunsorted = "_A-classer"\n')
    for var, value in (("BIBLIO_DATA", data), ("BIBLIO_STRUCTURE", tmp_path / "structure.toml")):
        monkeypatch.setenv(var, str(value))
    monkeypatch.delenv("BIBLIO_LIBRARY", raising=False)
    man = sqlite3.connect(data / "manifest.db")
    man.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA)
    man.execute(
        "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES ('/o/cc.pdf', 'cc.pdf', '.pdf', 9, 's1', "
        "'Informatique/Divers/cc.pdf', 'copied')"
    )
    man.execute(
        "INSERT INTO classification(path, category, source) VALUES ('/o/cc.pdf', 'Informatique/Divers', 'rule')"
    )
    man.commit()
    man.close()
    for name in ("ssd", "dropbox"):
        (tmp_path / name / "Informatique/Divers").mkdir(parents=True)
        (tmp_path / name / "Informatique/Divers/cc.pdf").write_text("x")
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    client = TestClient(webapp.app)
    for name in ("ssd", "dropbox"):
        state = client.put("/api/settings/library", json={"path": str(tmp_path / name)}).json()
        assert state["found"] == state["sample"] == 1 and state["origin"] == "machine"
        path = sqlite3.connect(data / "library.db").execute("SELECT path FROM files").fetchone()[0]
        assert path == str(tmp_path / name / "Informatique/Divers/cc.pdf")
    assert client.put("/api/settings/library", json={"path": str(tmp_path / "absent")}).status_code == 422


def test_a_library_root_starting_with_a_tilde_is_the_home_folder(tmp_path, monkeypatch):
    monkeypatch.delenv("BIBLIO_LIBRARY", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    structure = tmp_path / "structure.toml"
    structure.write_text('library_root = "~/Dropbox/Bibliotheque"\n', encoding="utf-8")
    assert libpath.source(tmp_path / "data", structure) == (tmp_path / "Dropbox" / "Bibliotheque", "structure")
