import io
import zipfile

import httpx
from PIL import Image

from biblio import cover_web, epubwork
from biblio.covers import epub_cover
from biblio.sources import Http
from biblio.web import cover_web_api
from tests.test_editor_api import (
    env,  # noqa: F401 - the same library, book and data directory
)


def picture(width=300, height=450, colour=(180, 40, 40), fmt="PNG") -> bytes:
    img = Image.new("RGB", (width, height), colour)
    for x in range(0, width, 7):  # stripes: a blank picture is refused as a placeholder
        for y in range(min(40, height)):
            img.putpixel((x, y), (255, 255, 255))
    out = io.BytesIO()
    img.save(out, fmt)
    return out.getvalue()


def fake(handler) -> Http:
    return Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)


def web(request: httpx.Request) -> httpx.Response:
    host, path = request.url.host, request.url.path
    if host == "covers.openlibrary.org" and "/isbn/" in path:
        return httpx.Response(200, content=picture(400, 600), headers={"content-type": "image/jpeg"})
    if host == "covers.openlibrary.org":
        return httpx.Response(200, content=picture(300, 450, (40, 40, 180)), headers={"content-type": "image/jpeg"})
    if host == "www.googleapis.com":
        link = "http://books.google.com/books/content?id=X&zoom=1&edge=curl"
        return httpx.Response(200, json={"items": [{"volumeInfo": {"imageLinks": {"thumbnail": link}}}]})
    if host == "books.google.com":
        assert "zoom=0" in str(request.url) and "edge=curl" not in str(request.url)
        return httpx.Response(200, content=picture(250, 380, (40, 160, 40)), headers={"content-type": "image/png"})
    if host == "openlibrary.org":
        return httpx.Response(200, json={"docs": [{"cover_i": 7}]})
    return httpx.Response(404)


def test_find_offers_every_distinct_cover_largest_first():
    covers = cover_web.find(fake(web), "Dune", "Frank Herbert", "9782266233200")
    assert covers[0].source == "Open Library" and len(covers) == 3
    assert covers[0].width == 400 and all(c.jpeg[:2] == b"\xff\xd8" for c in covers)  # all re-encoded as JPEG


def test_placeholders_and_small_images_are_refused():
    def handler(request):
        if request.url.host == "covers.openlibrary.org":
            return httpx.Response(200, content=picture(1, 1), headers={"content-type": "image/gif"})
        return httpx.Response(404)

    assert cover_web.find(fake(handler), "Dune", None, "9782266233200") == []
    assert cover_web.as_jpeg(picture(100, 100)) is None
    assert cover_web.as_jpeg(picture(600, 300)) is None  # landscape
    blank = io.BytesIO()
    Image.new("RGB", (300, 450), (255, 255, 255)).save(blank, "PNG")
    assert cover_web.as_jpeg(blank.getvalue()) is None


def epub_with(opf: str, extra: dict[str, bytes] | None = None) -> epubwork.Files:
    return {
        "mimetype": b"application/epub+zip",
        "META-INF/container.xml": b'<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
        b'<rootfile full-path="OEBPS/content.opf"/></rootfiles></container>',
        "OEBPS/content.opf": opf.encode(),
        **(extra or {}),
    }


OPF = (
    '<package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
    '<dc:title>T</dc:title><meta name="cover" content="old"/></metadata><manifest>'
    '<item id="old" href="old.png" media-type="image/png" properties="cover-image"/>'
    '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav cover-image"/>'
    "</manifest><spine/></package>"
)


def test_set_cover_declares_the_new_image_and_replaces_the_old_declaration(tmp_path):
    jpeg = cover_web.as_jpeg(picture())[0]
    out = epubwork.set_cover(epub_with(OPF, {"OEBPS/old.png": picture(80, 120)}), jpeg)
    opf = out["OEBPS/content.opf"].decode()
    assert opf.count('properties="cover-image"') == 1 and 'id="cover-web"' in opf
    assert 'properties="nav"' in opf and opf.count('name="cover"') == 1 and 'content="cover-web"' in opf
    assert out["OEBPS/cover-web.jpg"] == jpeg
    again = epubwork.set_cover(out, jpeg)  # a second cover replaces the first one
    assert again["OEBPS/content.opf"].decode().count('id="cover-web"') == 1
    path = tmp_path / "b.epub"
    epubwork.dump(out, path)
    assert epub_cover(path) is not None  # the app's own cover reader finds it


def test_search_preview_and_save_into_a_new_epub(env, monkeypatch):  # noqa: F811
    client, ids, *_ = env
    monkeypatch.setattr(cover_web_api, "make_http", lambda: fake(web))
    found = client.get(f"/api/cover-web/{ids['.epub']}/search").json()
    assert len(found["covers"]) >= 2  # several to choose from
    assert all(c["bytes"] > 1000 for c in found["covers"])  # the page shows the weight of each
    token = found["covers"][0]["token"]
    assert client.get(f"/api/cover-web/preview/{token}").headers["content-type"] == "image/jpeg"
    res = client.post(f"/api/cover-web/{ids['.epub']}/apply", json={"token": token})
    assert res.status_code == 200, res.text
    saved = res.json()
    with zipfile.ZipFile(saved["path"]) as zf:
        assert any(n.endswith("cover-web.jpg") for n in zf.namelist())
    assert client.get(f"/api/cover-web/{ids['.pdf']}/search").status_code == 422
    assert client.post(f"/api/cover-web/{ids['.epub']}/apply", json={"token": "nope"}).status_code == 404


def test_a_picture_given_by_the_user_is_offered_and_can_be_chosen(env, monkeypatch):  # noqa: F811
    client, ids, *_ = env
    monkeypatch.setattr(cover_web_api, "make_http", lambda: fake(web))
    mine = client.post(
        f"/api/cover-web/{ids['.epub']}/upload", content=picture(500, 700), headers={"content-type": "image/png"}
    )
    assert mine.status_code == 200 and mine.json()["source"] == "Votre image" and mine.json()["bytes"] > 1000
    assert client.post(f"/api/cover-web/{ids['.epub']}/upload", content=b"not an image").status_code == 422
    assert client.post(f"/api/cover-web/{ids['.epub']}/upload", content=picture(50, 50)).status_code == 422
    dragged = client.post(
        f"/api/cover-web/{ids['.epub']}/fetch", json={"url": "https://covers.openlibrary.org/b/id/1-L.jpg"}
    )
    assert dragged.status_code == 200 and dragged.json()["source"] == "Adresse collée"
    assert client.post(f"/api/cover-web/{ids['.epub']}/fetch", json={"url": "file:///etc/passwd"}).status_code == 422
    saved = client.post(f"/api/cover-web/{ids['.epub']}/apply", json={"token": mine.json()["token"]})
    assert saved.status_code == 200


READER_OPF = (
    '<package xmlns="http://www.idpf.org/2007/opf" version="2.0"><metadata/><manifest>'
    '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>{extra_item}</manifest>'
    '<spine>{extra_ref}<itemref idref="c1"/></spine></package>'
).replace("<metadata/>", "<metadata></metadata>")


def test_the_cover_is_a_page_the_reader_shows(tmp_path):
    jpeg = cover_web.as_jpeg(picture())[0]
    book = epub_with(
        READER_OPF.format(extra_item="", extra_ref=""),
        {"OEBPS/c1.xhtml": b"<html><body><p>" + b"Texte " * 30 + b"</p></body></html>"},
    )
    out = epubwork.set_cover(book, jpeg)
    assert epubwork.spine(out)[0] == "OEBPS/cover-web.xhtml" and b'xlink:href="cover-web.jpg"' in out["OEBPS/cover-web.xhtml"]
    assert 'idref="cover-web-page"' in out["OEBPS/content.opf"].decode()
    assert (
        epubwork.set_cover(out, jpeg)["OEBPS/content.opf"].decode().count("cover-web-page") == 2
    )  # item + itemref, not doubled


def test_an_existing_picture_only_first_page_shows_the_new_image():
    jpeg = cover_web.as_jpeg(picture())[0]
    old = b'<html><body><div><img src="images/old.png" alt=""/></div></body></html>'
    opf = READER_OPF.format(
        extra_item='<item id="cp" href="cover.xhtml" media-type="application/xhtml+xml"/>',
        extra_ref='<itemref idref="cp"/>',
    )
    book = epub_with(opf, {"OEBPS/cover.xhtml": old, "OEBPS/c1.xhtml": b"<html><body><p>Un chapitre</p></body></html>"})
    out = epubwork.set_cover(book, jpeg)
    assert b'xlink:href="cover-web.jpg"' in out["OEBPS/cover.xhtml"] and "OEBPS/cover-web.xhtml" not in out


def test_a_small_cover_is_scaled_to_the_screen_with_its_actual_aspect_ratio():
    from xml.etree import ElementTree as ET

    data = picture(80, 120)
    page = ET.fromstring(epubwork.cover_page("small.png", data))
    svg = page.find(".//{http://www.w3.org/2000/svg}svg")
    assert svg.get("viewBox") == "0 0 80 120"
    assert svg.get("width") == svg.get("height") == "100%"
    assert svg.get("preserveAspectRatio") == "xMidYMid meet"
    assert svg.find("{http://www.w3.org/2000/svg}image").get("{http://www.w3.org/1999/xlink}href") == "small.png"


def test_replacing_an_existing_tiny_cover_page_removes_fixed_icon_dimensions():
    from xml.etree import ElementTree as ET

    opf = OPF.replace("<spine/>", '<spine><itemref idref="front"/></spine>').replace(
        "</manifest>", '<item id="front" href="front.xhtml" media-type="application/xhtml+xml"/></manifest>'
    )
    files = epub_with(
        opf, {"OEBPS/front.xhtml": b'<html><body><img src="old.png" width="24" height="36"/></body></html>'}
    )
    result = epubwork.set_cover(files, cover_web.as_jpeg(picture())[0])
    page = ET.fromstring(result["OEBPS/front.xhtml"])
    assert page.find(".//{*}svg").get("width") == "100%"
    assert page.find(".//{*}img") is None
    package = ET.fromstring(result["OEBPS/content.opf"])
    assert "svg" in package.find('.//{*}item[@id="front"]').get("properties").split()
    assert package.find('.//{*}reference[@type="cover"]').get("href") == "front.xhtml"
