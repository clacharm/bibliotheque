import socket
import sqlite3
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from biblio import build_db, opds, opds_server
from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
from biblio.web import app as webapp
from biblio.web import opds_app, opds_settings_api

ATOM = "{http://www.w3.org/2005/Atom}"
TOKEN = "secret-token-123"


@pytest.fixture
def lib(tmp_path: Path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "structure.toml").write_text('library_root = "/x"\nunsorted = "_A-classer"\n')
    monkeypatch.setenv("BIBLIO_DATA", str(data))
    monkeypatch.setenv("BIBLIO_STRUCTURE", str(tmp_path / "structure.toml"))
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA)
    books = [  # title, author, category, extensions
        ("Dune", "Frank Herbert", "Romans/Science-fiction", [".epub", ".pdf"]),
        ("Le Messie de Dune", "Frank Herbert", "Romans/Science-fiction", [".epub"]),
        ("Cuisine facile", "Anne Martin", "Cuisine", [".pdf"]),
        ("Roman rangé en haut", "Jean Dupont", "Romans", [".mobi"]),
    ]
    n = 0
    for title, author, category, exts in books:
        for ext in exts:
            n += 1
            src = tmp_path / f"{n}{ext}"
            src.write_bytes(f"book {n}".encode() * 50)
            m.execute(
                "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES (?, ?, ?, 9, ?, ?, 'copied')",
                (f"/o/{n}{ext}", src.name, ext, f"{n:040d}", str(src)),
            )
            m.execute(
                "INSERT INTO classification(path, category, author, title, source) VALUES (?, ?, ?, ?, 'rule')",
                (f"/o/{n}{ext}", category, author, title),
            )
    m.commit()
    build_db.build(data)
    db = sqlite3.connect(data / "library.db")
    db.execute("UPDATE works SET series = 'Dune', series_key = 'dune', series_index = 1 WHERE title = 'Dune'")
    db.execute("UPDATE works SET series = 'Dune', series_key = 'dune', series_index = 2 WHERE title LIKE 'Le Messie%'")
    db.commit()
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    opds_server.save(data, {"enabled": True, "port": 8061, "token": TOKEN})
    return TestClient(opds_app.app), data


def entries(res) -> list[ET.Element]:
    return ET.fromstring(res.content).findall(f"{ATOM}entry")


def titles(res) -> list[str]:
    return [e.findtext(f"{ATOM}title") for e in entries(res)]


def test_every_address_needs_the_token(lib):
    client, _ = lib
    assert client.get("/opds/wrong/").status_code == 404
    assert client.get("/opds/wrong/file/1/x.epub").status_code == 404
    assert client.get("/").status_code == 404 and client.get("/api/stats").status_code == 404  # nothing else is served


def test_no_token_set_means_no_catalogue(lib):
    client, data = lib
    opds_server.save(data, {"enabled": False, "port": 8061, "token": ""})
    assert client.get("/opds/-/").status_code == 404 and client.get("/opds//").status_code == 404


def test_root_offers_the_four_entries_and_a_search(lib):
    client, _ = lib
    res = client.get(f"/opds/{TOKEN}/")
    assert res.status_code == 200 and "kind=navigation" in res.headers["content-type"]
    assert titles(res) == ["Rayons", "Auteurs", "Séries", "Derniers ajouts"]
    root = ET.fromstring(res.content)
    search = [l for l in root.findall(f"{ATOM}link") if l.get("rel") == "search"]
    assert f"/opds/{TOKEN}/search?q={{searchTerms}}" in search[0].get("href")


def test_shelves_list_subshelves_then_books(lib):
    client, _ = lib
    top = client.get(f"/opds/{TOKEN}/shelf")
    assert titles(top) == ["Cuisine", "Romans"]
    romans = client.get(f"/opds/{TOKEN}/shelf", params={"c": "Romans"})
    assert titles(romans) == ["Science-fiction", "Roman rangé en haut"]  # sub-shelf first, then the books on the shelf
    sf = client.get(f"/opds/{TOKEN}/shelf", params={"c": "Romans/Science-fiction"})
    assert titles(sf) == ["Dune (tome 1)", "Le Messie de Dune (tome 2)"]


def test_a_book_has_one_link_per_format_and_a_cover(lib):
    client, _ = lib
    found = entries(client.get(f"/opds/{TOKEN}/search", params={"q": "dune"}))
    entry = next(e for e in found if e.findtext(f"{ATOM}title") == "Dune (tome 1)")
    links = {(l.get("rel"), l.get("type")) for l in entry.findall(f"{ATOM}link")}
    assert ("http://opds-spec.org/acquisition", "application/epub+zip") in links
    assert ("http://opds-spec.org/acquisition", "application/pdf") in links
    assert ("http://opds-spec.org/image", "image/jpeg") in links
    assert entry.findtext(f"{ATOM}author/{ATOM}name") == "Frank Herbert"


def test_authors_and_series(lib):
    client, _ = lib
    names = titles(client.get(f"/opds/{TOKEN}/authors"))
    assert names == ["Anne Martin", "Frank Herbert", "Jean Dupont"]
    key = next(
        l.get("href")
        for l in entries(client.get(f"/opds/{TOKEN}/authors"))[1].findall(f"{ATOM}link")
        if l.get("rel") == "subsection"
    )
    assert titles(client.get(key)) == ["Dune (tome 1)", "Le Messie de Dune (tome 2)"]
    series = client.get(f"/opds/{TOKEN}/series")
    assert titles(series) == ["Dune"]
    href = entries(series)[0].find(f"{ATOM}link").get("href")
    assert titles(client.get(href)) == ["Dune (tome 1)", "Le Messie de Dune (tome 2)"]  # in volume order


def test_search_and_recent(lib):
    client, _ = lib
    assert titles(client.get(f"/opds/{TOKEN}/search", params={"q": "cuisine"})) == ["Cuisine facile"]
    assert titles(client.get(f"/opds/{TOKEN}/search", params={"q": "zzzz"})) == []
    assert titles(client.get(f"/opds/{TOKEN}/search", params={"q": "   "})) == []
    assert titles(client.get(f"/opds/{TOKEN}/recent"))[0] == "Roman rangé en haut"  # last added first
    assert client.get(f"/opds/{TOKEN}/opensearch.xml").status_code == 200


def test_long_lists_are_paged_with_next_and_previous_links(lib, monkeypatch):
    client, _ = lib
    monkeypatch.setattr(opds, "PAGE", 2)
    first = ET.fromstring(client.get(f"/opds/{TOKEN}/recent").content)
    rels = {l.get("rel"): l.get("href") for l in first.findall(f"{ATOM}link")}
    assert "next" in rels and "previous" not in rels and len(first.findall(f"{ATOM}entry")) == 2
    second = ET.fromstring(client.get(rels["next"]).content)
    rels2 = {l.get("rel"): l.get("href") for l in second.findall(f"{ATOM}link")}
    assert "previous" in rels2 and "next" not in rels2 and len(second.findall(f"{ATOM}entry")) == 2


def test_download_by_id_with_the_right_type_and_a_safe_name(lib, tmp_path):
    client, _ = lib
    found = entries(client.get(f"/opds/{TOKEN}/search", params={"q": "dune"}))
    entry = next(e for e in found if e.findtext(f"{ATOM}title") == "Dune (tome 1)")
    href = next(l.get("href") for l in entry.findall(f"{ATOM}link") if l.get("type") == "application/epub+zip")
    res = client.get(href)
    assert res.status_code == 200 and res.headers["content-type"] == "application/epub+zip"
    assert "attachment" in res.headers["content-disposition"] and res.content.startswith(b"book")
    assert client.get(f"/opds/{TOKEN}/file/9999/x.epub").status_code == 404
    # the name in the address is only what the reader displays: accents and spaces are fine, it never picks the file
    named = client.get(f"/opds/{TOKEN}/file/1/Fran%C3%A7ois%20L%27%C3%A9tat.epub")
    assert named.status_code == 200 and named.content.startswith(b"book")
    assert "Fran%C3%A7ois%20L%27%C3%A9tat.epub" in named.headers["content-disposition"]
    for sneaky in ("..%2F..%2Fetc%2Fpasswd", "..", "%2e%2e/%2e%2e/etc/passwd"):
        res = client.get(f"/opds/{TOKEN}/file/1/{sneaky}")
        assert b"root:" not in res.content


def test_download_when_the_disk_is_unplugged(lib, tmp_path):
    client, data = lib
    db = sqlite3.connect(data / "library.db")
    db.execute("UPDATE files SET path = '/nowhere/x.epub' WHERE id = 1")
    db.commit()
    res = client.get(f"/opds/{TOKEN}/file/1/x.epub")
    assert res.status_code == 503 and "disque" in res.json()["detail"]


def test_settings_turn_the_catalogue_on_with_a_fresh_token(lib, monkeypatch):
    _, data = lib
    opds_server.save(data, {"enabled": False, "port": 8061, "token": ""})
    calls = []
    monkeypatch.setattr(opds_server.runner, "start", lambda port: calls.append(("start", port)))
    monkeypatch.setattr(opds_server.runner, "stop", lambda: calls.append(("stop",)))
    monkeypatch.setattr(opds_server, "lan_addresses", lambda: ["192.168.1.20"])
    app = TestClient(webapp.app)
    off = app.get("/api/opds").json()
    assert off["enabled"] is False and off["urls"] == []
    on = app.put("/api/opds", json={"enabled": True}).json()
    token = opds_server.load(data)["token"]
    assert len(token) >= 20 and on["urls"] == [f"http://192.168.1.20:8061/opds/{token}/"]
    assert app.put("/api/opds", json={"enabled": True}).json()["urls"] == on["urls"]  # same token while it stays on
    renewed = app.put("/api/opds", json={"enabled": True, "new_token": True}).json()
    assert renewed["urls"] != on["urls"]
    assert app.put("/api/opds", json={"enabled": False}).json()["urls"] == []
    assert app.put("/api/opds", json={"enabled": False, "new_token": True}).status_code == 422
    assert calls == [("start", 8061)] * 3 + [("stop",)]
    mode = (data / "opds.json").stat().st_mode & 0o777
    assert mode == 0o600  # the token is a secret


def test_the_server_really_answers_on_the_network_port(lib):
    _, data = lib
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    opds_server.runner.start(port)
    try:
        for _ in range(50):
            if opds_server.runner.running:
                break
            time.sleep(0.1)
        assert opds_server.runner.running
        ok = httpx.get(f"http://127.0.0.1:{port}/opds/{TOKEN}/", timeout=5)
        assert ok.status_code == 200 and "Rayons" in ok.text
        assert httpx.get(f"http://127.0.0.1:{port}/opds/nope/", timeout=5).status_code == 404
    finally:
        opds_server.runner.stop()
    assert not opds_server.runner.running
