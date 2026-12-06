import pytest
from fastapi.testclient import TestClient

from biblio import readonly
from biblio.web import app as webapp


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("BIBLIO_DATA", str(tmp_path))
    monkeypatch.delenv("BIBLIO_READONLY", raising=False)
    monkeypatch.setattr(webapp, "DB_PATH", tmp_path / "library.db")
    return TestClient(webapp.app)


def test_refusal_rules_let_reading_and_sending_through():
    assert not readonly.refuses("GET", "/api/works/1")
    assert not readonly.refuses("POST", "/api/open/3") and not readonly.refuses("POST", "/api/send")
    assert not readonly.refuses("PUT", "/api/settings/read-only")
    for method, path in [("PATCH", "/api/works/1"), ("POST", "/api/enrich/run"), ("PUT", "/api/settings/anthropic"),
                         ("POST", "/api/import/commit"), ("DELETE", "/api/paper/4"), ("POST", "/api/ai/batch/names")]:  # fmt: skip
        assert readonly.refuses(method, path), path


def test_the_mode_is_read_from_the_machine_setting_and_the_environment(client, tmp_path, monkeypatch):
    assert client.get("/api/mode").json() == {"read_only": False}
    res = client.put("/api/settings/read-only", json={"read_only": True})
    assert res.json() == {"read_only": True} and "read_only" in (tmp_path / "local.toml").read_text()
    assert client.get("/api/mode").json() == {"read_only": True}
    assert client.put("/api/settings/read-only", json={"read_only": False}).json() == {
        "read_only": False
    }  # still reachable
    monkeypatch.setenv("BIBLIO_READONLY", "1")
    assert client.get("/api/mode").json() == {"read_only": True}


def test_in_read_only_mode_changes_get_a_403_and_the_rest_is_untouched(client, monkeypatch):
    monkeypatch.setenv("BIBLIO_READONLY", "1")
    monkeypatch.setattr(webapp.webbrowser, "open", lambda url: True)  # never open a real browser from a test
    for method, path in [("patch", "/api/works/1"), ("post", "/api/enrich/run"), ("put", "/api/settings/anthropic"),
                         ("post", "/api/ai/cancel"), ("post", "/api/cover-web/1/apply")]:  # fmt: skip
        res = getattr(client, method)(path, json={})
        assert res.status_code == 403 and "lecture seule" in res.json()["detail"], path
    assert client.get("/api/version").status_code == 200
    assert client.post("/api/open-url?url=https://example.org").status_code != 403
    monkeypatch.setenv("BIBLIO_READONLY", "0")
    assert client.post("/api/enrich/cancel").status_code != 403  # editable again
