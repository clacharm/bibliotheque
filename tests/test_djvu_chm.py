import shutil
import sqlite3
import subprocess
import textwrap
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from biblio import build_db, chm
from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
from biblio.web import app as webapp

REAL_SEVEN_ZIP = chm._seven_zip  # the fixture replaces it
HAS_DJVU = bool(shutil.which("cjb2") and shutil.which("djvm") and shutil.which("ddjvu") and shutil.which("djvused"))

# a stand-in for 7-Zip: unpacks a fixed little book into the folder given with -o
FAKE_7Z = textwrap.dedent(
    """\
    #!/bin/bash
    for a in "$@"; do case "$a" in -o*) out="${a#-o}";; esac; done
    mkdir -p "$out/Docs" "$out/IMG"
    printf '<html><body><h1>Caf\\xe9 chapitre</h1><img src="IMG/a.png"><script>alert(1)</script></body></html>' > "$out/Docs/Intro.HTM"
    printf '<html><body>deux</body></html>' > "$out/Docs/Two.htm"
    printf 'PNGDATA' > "$out/IMG/a.png"
    printf '<svg onload="alert(1)"/>' > "$out/IMG/x.svg"
    cat > "$out/book.hhc" <<'HHC'
    <UL>
      <LI><OBJECT type="text/sitemap"><param name="Name" value="Introduction"><param name="Local" value="Docs\\Intro.htm#top"></OBJECT>
      <UL>
        <LI><OBJECT type="text/sitemap"><param name="Name" value="Deux &amp; demi"><param name="Local" value="Docs/Two.htm"></OBJECT>
      </UL>
    </UL>
    HHC
    """
)


def make_djvu(path: Path, pages: int = 2) -> None:
    parts = []
    for i in range(pages):
        pbm = path.with_name(f"p{i}.pbm")
        Image.new("1", (300 + i * 10, 200)).save(pbm)
        out = path.with_name(f"p{i}.djvu")
        subprocess.run(["cjb2", str(pbm), str(out)], check=True, capture_output=True)
        parts.append(str(out))
    subprocess.run(["djvm", "-c", str(path), *parts], check=True, capture_output=True)


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "structure.toml").write_text('library_root = "/x"\nunsorted = "_A-classer"\n')
    monkeypatch.setenv("BIBLIO_DATA", str(data))
    monkeypatch.setenv("BIBLIO_STRUCTURE", str(tmp_path / "structure.toml"))
    fake = tmp_path / "fake7z"
    fake.write_text(FAKE_7Z)
    fake.chmod(0o755)
    monkeypatch.setattr(chm, "_seven_zip", lambda: str(fake))
    djvu_file, chm_file = tmp_path / "scan.djvu", tmp_path / "old.chm"
    if HAS_DJVU:
        make_djvu(djvu_file)
    else:
        djvu_file.write_bytes(b"AT&TFORM")
    chm_file.write_bytes(b"ITSF")
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA)
    for i, (p, ext) in enumerate(((djvu_file, ".djvu"), (chm_file, ".chm"))):
        m.execute(
            "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES (?, ?, ?, 9, ?, ?, 'copied')",
            (str(p), p.name, ext, f"{i + 1:040d}", str(p)),
        )
    m.commit()
    build_db.build(data)
    monkeypatch.setattr(webapp, "DB_PATH", data / "library.db")
    ids = {r[1]: r[0] for r in sqlite3.connect(data / "library.db").execute("SELECT id, ext FROM files")}
    return TestClient(webapp.app), ids


@pytest.mark.skipif(not HAS_DJVU, reason="djvulibre is not installed")
def test_djvu_pages_are_counted_and_drawn_one_by_one(env):
    client, ids = env
    did = ids[".djvu"]
    assert client.get(f"/api/djvu/{did}/pages").json() == {"count": 2}
    page = client.get(f"/api/djvu/{did}/page/1")
    assert page.status_code == 200 and page.headers["content-type"] == "image/png"  # black and white scan
    assert page.content.startswith(b"\x89PNG")
    assert client.get(f"/api/djvu/{did}/page/2").status_code == 404
    assert client.get(f"/api/djvu/{ids['.chm']}/pages").status_code == 422  # not a DJVU


def test_djvu_without_djvulibre_says_what_to_install(env, monkeypatch):
    client, ids = env
    monkeypatch.setattr("biblio.djvu.shutil.which", lambda _: None)
    res = client.get(f"/api/djvu/{ids['.djvu']}/pages")
    assert res.status_code == 422 and "brew install djvulibre" in res.json()["detail"]


def test_chm_contents_follow_the_book_and_start_on_the_first_entry(env):
    client, ids = env
    body = client.get(f"/api/chm/{ids['.chm']}/toc").json()
    assert body["start"] == "Docs\\Intro.htm"
    assert [(i["title"], i["level"]) for i in body["items"]] == [("Introduction", 0), ("Deux & demi", 1)]


def test_chm_pages_are_decoded_and_locked_down(env):
    client, ids = env
    res = client.get(f"/api/chm/{ids['.chm']}/site/Docs\\Intro.htm")  # a name in another case and with a backslash
    assert res.status_code == 200 and "Café chapitre" in res.text  # Windows-1252 turned into UTF-8
    assert (
        "script-src 'none'" in res.headers["content-security-policy"]
        and "sandbox" in res.headers["content-security-policy"]
    )
    img = client.get(f"/api/chm/{ids['.chm']}/site/img/A.PNG")
    assert img.status_code == 200 and img.headers["content-type"] == "image/png"
    svg = client.get(f"/api/chm/{ids['.chm']}/site/IMG/x.svg")
    assert svg.headers["content-type"] == "application/octet-stream"  # never displayed: it could carry a script


def test_chm_cannot_read_outside_the_book(env, tmp_path):
    client, ids = env
    (tmp_path / "data" / "secret.txt").write_text("secret")
    for bad in ("../../../secret.txt", "..%2F..%2Fsecret.txt", "Docs/../../secret.txt", "nope.htm"):
        assert client.get(f"/api/chm/{ids['.chm']}/site/{bad}").status_code == 404


def test_chm_unpacking_failure_leaves_no_half_book(env, tmp_path, monkeypatch):
    client, ids = env
    bad = tmp_path / "fail7z"
    bad.write_text("#!/bin/bash\nexit 2\n")
    bad.chmod(0o755)
    monkeypatch.setattr(chm, "_seven_zip", lambda: str(bad))
    res = client.get(f"/api/chm/{ids['.chm']}/toc")
    assert res.status_code == 422 and "illisible" in res.json()["detail"]
    assert not list((tmp_path / "data" / "cache" / "chm").rglob("*.part"))


def test_chm_without_7zip_says_what_to_install(env, monkeypatch):
    client, ids = env
    monkeypatch.setattr(chm, "_seven_zip", REAL_SEVEN_ZIP)
    monkeypatch.setattr("biblio.chm.shutil.which", lambda _: None)
    res = client.get(f"/api/chm/{ids['.chm']}/toc")
    assert res.status_code == 422 and "7-Zip" in res.json()["detail"]
