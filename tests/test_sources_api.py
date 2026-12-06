import sqlite3
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from biblio import build_db
from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
from biblio.sources import Http
from biblio.web import app as webapp
from biblio.web import sources_api

PAGE = """<html><body>
<a href="/files/Dune.epub">Dune</a> <a href="notes.pdf">Notes</a> <a href="https://other.org/x.pdf">autre</a>
<a href="/about">À propos</a> <a href="/files/fake.pdf">Faux</a></body></html>"""


def handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/books/":
        return httpx.Response(200, text=PAGE)
    if path == "/files/Dune.epub":
        return httpx.Response(200, content=b"PK\x03\x04epub")
    if path == "/books/notes.pdf":
        return httpx.Response(200, content=b"%PDF-1.4 ok")
    if path == "/files/fake.pdf":
        return httpx.Response(200, content=b"<html>login</html>")
    return httpx.Response(404)


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "structure.toml").write_text('library_root = "/x"\nunsorted = "_A-classer"\n')
    monkeypatch.setenv("BIBLIO_DATA", str(data))
    monkeypatch.setenv("BIBLIO_STRUCTURE", str(tmp_path / "structure.toml"))
    (tmp_path / "disk").mkdir()
    monkeypatch.setenv("BIBLIO_INBOX", str(tmp_path / "disk" / "Nouveautes"))
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA)
    m.commit()
    build_db.build(data)
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    monkeypatch.setattr(
        sources_api,
        "make_http",
        lambda: Http(transport=httpx.MockTransport(handler), sleep=lambda _s: None),
    )
    monkeypatch.setattr(sources_api, "PAUSE_BETWEEN_FILES", 0)
    return TestClient(webapp.app), tmp_path


def test_scan_lists_book_links_and_flags_other_sites(env):
    client, _ = env
    res = client.post("/api/sources/scan", json={"url": "https://site.test/books/"}).json()
    names = {b["name"]: b for b in res["books"]}
    assert set(names) == {"Dune.epub", "notes.pdf", "x.pdf", "fake.pdf"}
    assert names["x.pdf"]["same_site"] is False and names["Dune.epub"]["same_site"] is True
    assert client.get("/api/sources").json()[0]["found"] == 4  # remembered for next time


def test_download_saves_to_inbox_and_rejects_fakes_and_other_sites(env):
    client, tmp = env
    urls = [
        "https://site.test/files/Dune.epub",
        "https://site.test/files/fake.pdf",
        "https://other.org/x.pdf",
    ]
    res = client.post(
        "/api/sources/download",
        json={"page_url": "https://site.test/books/", "urls": urls},
    ).json()
    ok, fake, other = res["results"]
    assert Path(ok["saved"]).read_bytes().startswith(b"PK") and "Nouveautes/Web/site.test" in ok["saved"]
    assert "format" in fake["error"] and "autre site" in other["error"].lower()
    assert not list((tmp / "disk").rglob("*.part"))


def test_plain_http_and_ip_links_are_refused(env):
    client, _ = env
    assert client.post("/api/sources/scan", json={"url": "http://site.test/books/"}).status_code == 422
    assert client.post("/api/sources/scan", json={"url": "https://127.0.0.1/books/"}).status_code == 422
