import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from biblio import backup, desktop
from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
from biblio.web import app as webapp


def test_prepare_points_every_module_at_the_data_folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "structure.toml").write_text('library_root = "/x"\n')
    data = tmp_path / "appdata"
    desktop.prepare(data)
    import os

    assert os.environ["BIBLIO_DATA"] == str(data) and os.environ["BIBLIO_DB"] == str(data / "library.db")
    assert (data / "structure.toml").read_text() == 'library_root = "/x"\n'  # editable copy of the default rules
    assert "/opt/homebrew/bin" in os.environ["PATH"]


def test_first_run_takes_the_base_from_the_remote_then_the_home_page_opens(tmp_path, monkeypatch):
    data, library = tmp_path / "data", tmp_path / "Bibliotheque"
    (library / "BD").mkdir(parents=True)
    (library / "BD/a.pdf").write_text("x")
    data.mkdir()
    (tmp_path / "structure.toml").write_text('library_root = "/unused"\nunsorted = "_A-classer"\n')
    for var, value in (("BIBLIO_DATA", data), ("BIBLIO_STRUCTURE", tmp_path / "structure.toml")):
        monkeypatch.setenv(var, str(value))
    monkeypatch.delenv("BIBLIO_LIBRARY", raising=False)
    monkeypatch.setenv("BIBLIO_BACKUP", "0")
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    client = TestClient(webapp.app)
    assert client.get("/api/first-run").json()["needed"] is True
    assert "Bienvenue" in client.get("/").text

    def fake_restore(folder, remote, force=False):  # what Dropbox would give: a manifest with relative paths
        man = sqlite3.connect(folder / "manifest.db")
        man.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA)
        man.execute(
            "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES ('/o/a.pdf', 'a.pdf', '.pdf', 1, 's', 'BD/a.pdf', 'copied')"
        )
        man.execute("INSERT INTO classification(path, category, source) VALUES ('/o/a.pdf', 'BD', 'rule')")
        man.commit()
        return folder / "manifest.db"

    monkeypatch.setattr(backup, "remote_names", lambda remote: ["manifest-20261022-000000-other.db.gz"])
    monkeypatch.setattr(backup, "restore", fake_restore)
    assert client.post("/api/first-run", json={"path": str(tmp_path / "absent")}).status_code == 422
    done = client.post("/api/first-run", json={"path": str(library)}).json()
    assert done["files"] == 1 and client.get("/api/first-run").json()["needed"] is False
    assert (
        Path(sqlite3.connect(data / "library.db").execute("SELECT path FROM files").fetchone()[0])
        == library / "BD/a.pdf"
    )
    assert client.post("/api/first-run", json={"path": str(library)}).status_code == 409


def test_server_errors_are_kept_in_a_log_file_of_the_data_folder(tmp_path):
    import logging.config

    logging.config.dictConfig(desktop.log_config(tmp_path))
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        logging.getLogger("uvicorn.error").exception("Exception in ASGI application")
    for handler in logging.getLogger("uvicorn").handlers:
        handler.flush()
    text = (tmp_path / "logs" / "serveur.log").read_text()
    assert "Exception in ASGI application" in text and "RuntimeError: boom" in text
