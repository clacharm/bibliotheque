import json
import sqlite3
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from biblio import ai, build_db
from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
from biblio.web import app as webapp

TITLE_PAGE = (
    "Le Gardien du phare roman Alice Martin Éditions de la Baie première édition 2011 ISBN 978-2-07-036822-8 "
    "tous droits réservés"
)


def pdf_bytes(text: str | None) -> bytes:
    """A one-page PDF; `text` None gives a blank page (what a scan looks like without its image)."""
    stream = f"BT /F1 12 Tf 72 700 Td ({text}) Tj ET" if text else ""
    objs = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
            "/Resources << /Font << /F1 5 0 R >> >> >>"
        ),
        f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    return out + f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()


class FakeClient:
    def __init__(self, answer: dict):
        self.answer, self.calls, self.messages = answer, [], self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            stop_reason="end_turn",
            usage=SimpleNamespace(input_tokens=1200, output_tokens=150),
            content=[SimpleNamespace(type="text", text=json.dumps(self.answer))],
        )


ANSWER = {
    "title": "Le Gardien du phare", "subtitle": "", "authors": ["Alice Martin"], "translator": "",
    "publisher": "Éditions de la Baie", "collection": "", "series": "", "volume": "", "year": "2011",
    "isbn": "9782070368228", "language": "fr", "readable": True,
}  # fmt: skip


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "structure.toml").write_text('library_root = "/x"\nunsorted = "_A-classer"\n')
    monkeypatch.setenv("BIBLIO_DATA", str(data))
    monkeypatch.setenv("BIBLIO_STRUCTURE", str(tmp_path / "structure.toml"))
    monkeypatch.setenv("BIBLIO_SECRETS", str(tmp_path / "secrets.toml"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    text_pdf, scan_pdf, epub, cbz = tmp_path / "text.pdf", tmp_path / "scan.pdf", tmp_path / "b.epub", tmp_path / "c.cbz"
    text_pdf.write_bytes(pdf_bytes(TITLE_PAGE))
    scan_pdf.write_bytes(pdf_bytes(None))
    with zipfile.ZipFile(epub, "w") as zf:
        zf.writestr("OEBPS/title.xhtml", f"<html><body><p>{TITLE_PAGE}</p></body></html>")
    cbz.write_bytes(b"PK")
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA)
    for i, (p, ext) in enumerate(((text_pdf, ".pdf"), (scan_pdf, ".pdf"), (epub, ".epub"), (cbz, ".cbz")), 1):
        m.execute(
            "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES (?, ?, ?, 9, ?, ?, 'copied')",
            (str(p), p.name, ext, f"{i:040d}", str(p)),
        )
        m.execute(
            "INSERT INTO classification(path, category, author, title, source) VALUES (?, 'Romans/Divers', NULL, ?, 'rule')",
            (str(p), p.stem),
        )
    m.commit()
    build_db.build(data)
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    return TestClient(webapp.app), data, monkeypatch


def file_id(data: Path, name: str) -> int:
    return sqlite3.connect(data / "library.db").execute("SELECT id FROM files WHERE path LIKE ?", (f"%/{name}",)).fetchone()[0]


def test_the_cost_of_a_page_is_announced_before_anything_is_sent(env):
    client, data, _ = env
    text = client.post("/api/ai/page/estimate", json={"file_id": file_id(data, "text.pdf"), "pages": [1]}).json()
    scan = client.post("/api/ai/page/estimate", json={"file_id": file_id(data, "scan.pdf"), "pages": [1]}).json()
    assert text["pages"] == [{"number": 1, "kind": "text"}] and scan["pages"] == [{"number": 1, "kind": "image"}]
    assert 0 < text["cost"]["usd"] < 0.001  # a page of text costs a fraction of a cent
    assert scan["cost"]["input_tokens"] - text["cost"]["input_tokens"] > ai.IMAGE_TOKENS - 200
    assert text["key_set"] is False


def test_reading_needs_a_key_and_the_confirmed_ceiling(env):
    client, data, monkeypatch = env
    body = {"file_id": file_id(data, "text.pdf"), "pages": [1], "max_usd": 0.01}
    assert client.post("/api/ai/page", json=body).status_code == 412  # no key yet
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    fake = FakeClient(ANSWER)
    monkeypatch.setattr(ai, "make_client", lambda key: fake)
    assert client.post("/api/ai/page", json={**body, "max_usd": 0.0000001}).status_code == 409  # more than shown
    assert fake.calls == []
    assert "max_usd" in client.post("/api/ai/page", json={k: v for k, v in body.items() if k != "max_usd"}).text


def test_reading_a_page_returns_the_fields_and_logs_the_spending(env):
    client, data, monkeypatch = env
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    fake = FakeClient(ANSWER)
    monkeypatch.setattr(ai, "make_client", lambda key: fake)
    res = client.post("/api/ai/page", json={"file_id": file_id(data, "text.pdf"), "pages": [1], "max_usd": 0.01}).json()
    assert res["fields"]["title"] == "Le Gardien du phare" and res["fields"]["authors"] == ["Alice Martin"]
    assert res["cost"]["input_tokens"] == 1200 and res["cost"]["usd"] == pytest.approx(0.000195)
    call = fake.calls[0]
    assert call["model"] == "claude-haiku-5-5" and "temperature" not in call
    assert "Gardien du phare" in call["messages"][0]["content"][0]["text"]  # the text layer, not an image
    status = client.get("/api/ai/status").json()
    assert status["key_set"] and status["calls"] == 1 and status["usd"] == pytest.approx(0.000195, abs=1e-4)


def test_a_scanned_page_is_sent_as_an_image(env):
    client, data, monkeypatch = env
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    fake = FakeClient(ANSWER)
    monkeypatch.setattr(ai, "make_client", lambda key: fake)
    client.post("/api/ai/page", json={"file_id": file_id(data, "scan.pdf"), "pages": [1], "max_usd": 0.01})
    kinds = [b["type"] for b in fake.calls[0]["messages"][0]["content"]]
    assert "image" in kinds
    image = next(b for b in fake.calls[0]["messages"][0]["content"] if b["type"] == "image")
    assert image["source"]["media_type"] == "image/jpeg" and image["source"]["data"]


def test_an_epub_is_read_from_its_first_sections(env):
    client, data, _ = env
    est = client.post("/api/ai/page/estimate", json={"file_id": file_id(data, "b.epub")}).json()
    assert est["pages"] == [{"number": None, "kind": "text"}]


def test_other_formats_and_missing_pages_are_refused_politely(env):
    client, data, _ = env
    assert client.post("/api/ai/page/estimate", json={"file_id": file_id(data, "c.cbz")}).status_code == 422
    assert client.post("/api/ai/page/estimate", json={"file_id": file_id(data, "text.pdf"), "pages": [9]}).status_code == 422
    assert client.post("/api/ai/page/estimate", json={"file_id": file_id(data, "text.pdf"), "pages": [1] * 5}).status_code == 422


def test_cost_arithmetic():
    cost = ai.Cost(1_000_000, 1_000_000)
    assert cost.usd == pytest.approx(ai.PRICE_IN + ai.PRICE_OUT)
    assert ai.estimate(text_chars=0, images=0, output_tokens=0).input_tokens == ai.OVERHEAD_TOKENS
    assert ai.estimate(requests=3).output_tokens == 900


class ThinkingClient:
    """First answer cut short (the model used its room thinking), second one complete."""

    def __init__(self):
        self.calls, self.messages = [], self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        cut = len(self.calls) == 1
        return SimpleNamespace(
            stop_reason="max_tokens" if cut else "end_turn",
            usage=SimpleNamespace(input_tokens=1000, output_tokens=4096 if cut else 200),
            content=[SimpleNamespace(type="text", text="{" if cut else json.dumps(ANSWER))],
        )


def test_an_answer_cut_short_is_asked_again_with_more_room_and_both_are_counted(env):
    _, _, monkeypatch = env
    fake = ThinkingClient()
    monkeypatch.setattr(ai, "make_client", lambda key: fake)
    data, cost = ai.ask("k", "system", [ai.text_block("x")], {"type": "object"}, max_tokens=800)
    assert data["title"] == "Le Gardien du phare"
    assert [c["max_tokens"] for c in fake.calls] == [ai.MIN_OUTPUT, ai.MIN_OUTPUT * 4]  # the floor, then four times that
    assert cost.input_tokens == 2000 and cost.output_tokens == 4296


def test_it_gives_up_when_even_the_larger_limit_is_not_enough(env):
    _, _, monkeypatch = env

    class AlwaysCut(ThinkingClient):
        def create(self, **kwargs):
            r = super().create(**kwargs)
            r.stop_reason, r.content = "max_tokens", [SimpleNamespace(type="text", text="{")]
            return r

    monkeypatch.setattr(ai, "make_client", lambda key: AlwaysCut())
    with pytest.raises(ai.AIError, match="incomplète"):
        ai.ask("k", "system", [ai.text_block("x")], {"type": "object"})
