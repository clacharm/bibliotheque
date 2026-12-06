import json
import os
import stat
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from biblio import enrich, identifiers, settings, sources
from biblio.sources import Http, SourceError
from biblio.web import app as webapp


def http_with(handler) -> Http:
    return Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)


COMICVINE = {
    "status_code": 1,
    "results": [
        {"name": "Valérian", "start_year": "1967", "publisher": {"name": "Dargaud"},
         "deck": "<p>Space <b>agents</b></p>", "site_detail_url": "https://comicvine.gamespot.com/valerian/4050-1/"}
    ],
}  # fmt: skip

ANILIST = {
    "data": {"Page": {"media": [
        {"title": {"romaji": "Berserk", "english": "Berserk", "native": "ベルセルク"}, "startDate": {"year": 1989},
         "description": "Guts &amp; Griffith", "siteUrl": "https://anilist.co/manga/30002", "genres": ["Action"],
         "staff": {"edges": [{"node": {"name": {"full": "Kentarou Miura"}}}]}}
    ]}}
}  # fmt: skip


def test_comicvine_candidates_and_invalid_key():
    ok = http_with(lambda r: httpx.Response(200, json=COMICVINE))
    c = sources.comicvine_search(ok, "KEY", "valerian")[0]
    assert (c.title, c.year, c.publisher, c.summary) == ("Valérian", 1967, "Dargaud", "Space agents")
    bad = http_with(lambda r: httpx.Response(200, json={"status_code": 100, "error": "Invalid API Key", "results": []}))
    with pytest.raises(SourceError):
        sources.comicvine_search(bad, "nope", "valerian")


def test_anilist_candidates_use_a_post_without_any_key():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"], seen["auth"] = request.method, request.headers.get("authorization")
        return httpx.Response(200, json=ANILIST)

    c = sources.anilist_search(http_with(handler), "Berserk")[0]
    assert (c.title, c.year, c.authors, c.subjects) == ("Berserk", 1989, ["Kentarou Miura"], ["Action"])
    assert seen == {"method": "POST", "auth": None}


def test_manga_lookup_uses_anilist_and_comic_lookup_needs_a_key_for_comicvine():
    hosts = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.host == "graphql.anilist.co":
            return httpx.Response(200, json=ANILIST)
        if request.url.host == "comicvine.gamespot.com":
            return httpx.Response(200, json=COMICVINE)
        return httpx.Response(200, json={"docs": []})

    info = identifiers.LocalInfo()
    manga = enrich.lookup(http_with(handler), info, "Berserk", None, {}, False, "manga")
    assert manga.best and manga.best.source == "anilist" and "comicvine.gamespot.com" not in hosts
    hosts.clear()
    enrich.lookup(http_with(handler), info, "Valérian", None, {}, False, "comic")
    assert "comicvine.gamespot.com" not in hosts  # no key: the source is simply skipped
    enrich.lookup(http_with(handler), info, "Valérian", None, {"comicvine": "K"}, False, "comic")
    assert "comicvine.gamespot.com" in hosts


def test_keys_file_is_private_and_environment_wins(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("BIBLIO_SECRETS", str(tmp_path / "secrets.toml"))
    for env in ("COMICVINE_API_KEY", "GOOGLE_BOOKS_API_KEY", "OPENALEX_API_KEY"):
        monkeypatch.delenv(env, raising=False)
    settings.save_key("comicvine", ' abc"def\\ghi ')  # awkward characters survive the round trip
    assert settings.load_keys() == {"comicvine": 'abc"def\\ghi'}
    assert stat.S_IMODE(os.stat(tmp_path / "secrets.toml").st_mode) == 0o600
    monkeypatch.setenv("COMICVINE_API_KEY", "from-env")
    assert settings.load_keys()["comicvine"] == "from-env"
    monkeypatch.delenv("COMICVINE_API_KEY")
    settings.save_key("comicvine", None)
    assert settings.load_keys() == {}
    with pytest.raises(KeyError):
        settings.save_key("nope", "x")


def test_settings_api_never_returns_the_key(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("BIBLIO_SECRETS", str(tmp_path / "secrets.toml"))
    for env in ("COMICVINE_API_KEY", "GOOGLE_BOOKS_API_KEY", "OPENALEX_API_KEY"):
        monkeypatch.delenv(env, raising=False)
    client = TestClient(webapp.app)
    assert client.put("/api/settings/comicvine", json={"value": "0123456789abcdef"}).json()["set"] is True
    body = client.get("/api/settings").json()
    assert "0123456789abcdef" not in json.dumps(body)
    assert body["keys"]["comicvine"] == {"set": True, "hint": "…cdef", "get_url": body["keys"]["comicvine"]["get_url"]}
    assert client.put("/api/settings/unknown", json={"value": "x"}).status_code == 404


def test_a_refused_key_is_a_failure_not_an_empty_result():
    """A 400/403 from a book source means the source failed or refused us; recording 'not found' would be a lie."""
    import httpx
    import pytest

    from biblio import sources
    from biblio.sources import Http, SourceError

    def http(status):
        return Http(transport=httpx.MockTransport(lambda r: httpx.Response(status, json={})), sleep=lambda _: None)

    for status in (400, 401, 403):
        with pytest.raises(SourceError, match=str(status)):
            sources.google_books(http(status), "bad-key", None, "Dune", "Frank Herbert")
        with pytest.raises(SourceError, match=str(status)):
            sources.crossref_search(http(status), "Dune", None)
    assert sources.google_books(http(404), "k", None, "Dune", None) == []  # nothing there is still just nothing
    assert sources.crossref_doi(http(404), "10.1/none") == []
