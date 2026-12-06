import json
import re
import sqlite3
from pathlib import Path

import httpx
import pytest

from biblio import authors, bibliography
from biblio.sources import Http, SourceError

FIXTURES = Path(__file__).parent / "fixtures" / "authors"


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def summary(title: str, description: str, qid: str | None, extract: str = "") -> dict:
    return {
        "type": "standard", "title": title, "description": description, "extract": extract or description,
        "wikibase_item": qid, "content_urls": {"desktop": {"page": f"https://fr.wikipedia.org/wiki/{title.replace(' ', '_')}"}},
    }  # fmt: skip


SUMMARIES = {
    "Peter_F._Hamilton": fixture("wiki_summary_hamilton.json"),
    "Hamilton": fixture("wiki_summary_disambiguation.json"),
    "Edmond_Hamilton": fixture("wiki_summary_edmond.json"),
    "Laurell_K._Hamilton": fixture("wiki_summary_laurell.json"),
    "Peter_Hamilton_(footballeur)": summary("Peter Hamilton (footballeur)", "footballeur écossais", "Q901"),
    "Peter_Hamilton_(historien)": summary("Peter Hamilton (historien)", "historien britannique", "Q902"),
}
PORTRAIT = b"\xff\xd8\xffportrait"


class World:
    """Canned Wikipedia / Wikidata / Commons / Open Library: records every request, never touches the network."""

    def __init__(self, search: list[str] | None = None):
        self.requests: list[httpx.Request] = []
        self.search = search
        self.works_by_qid = {"Q455495": fixture("wikidata_works.json"), "Q902": {"results": {"bindings": []}}}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        host, path = request.url.host, request.url.path
        if host == "fr.wikipedia.org" and "/page/summary/" in path:
            title = path.rsplit("/", 1)[-1].replace("%28", "(").replace("%29", ")")
            return httpx.Response(200, json=SUMMARIES[title]) if title in SUMMARIES else httpx.Response(404, json={})
        if host == "fr.wikipedia.org" and request.url.params.get("list") == "search":
            if self.search is not None:
                return httpx.Response(200, json={"query": {"search": [{"title": t} for t in self.search]}})
            return httpx.Response(200, json=fixture("wiki_search.json"))
        if host == "fr.wikipedia.org" and request.url.params.get("prop") == "extracts":
            return httpx.Response(200, json=fixture("wiki_intro.json"))
        if host == "query.wikidata.org":
            query = request.url.params["query"]
            qid = re.search(r"wd:(Q\d+)", query)[1]
            if "wdt:P50" in query:
                return httpx.Response(200, json=self.works_by_qid.get(qid, {"results": {"bindings": []}}))
            return httpx.Response(200, json=fixture("wikidata_person.json"))
        if host == "commons.wikimedia.org":
            return httpx.Response(200, json=fixture("commons_imageinfo.json"))
        if host == "upload.wikimedia.org" or host == "thumb.wikimedia.org":
            return httpx.Response(200, content=PORTRAIT, headers={"content-type": "image/jpeg"})
        if host == "openlibrary.org":
            return httpx.Response(200, json=fixture("openlibrary_search.json"))
        raise AssertionError(f"unexpected request {url}")

    def http(self) -> Http:
        return Http(transport=httpx.MockTransport(self.handler), sleep=lambda _: None)


@pytest.fixture
def man() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.executescript(authors.SCHEMA)
    return db


OWNED_TITLES = ["Emergence", "Expansion", "Dragon déchu", "Manhattan a l'envers"]
KEY = "hamilton p"


def test_the_right_namesake_is_picked_and_the_others_never_fetched():
    world = World()
    person, note = authors.find_person(world.http(), "Hamilton, Peter F.", OWNED_TITLES)
    assert person and person.title == "Peter F. Hamilton" and person.qid == "Q455495"
    assert "Laurell" not in " ".join(str(r.url) for r in world.requests)  # other Hamiltons: never even looked at
    assert "Edmond" not in " ".join(str(r.url) for r in world.requests)
    assert "profession" in note


def test_disambiguation_page_falls_back_to_search_and_skips_wrong_names():
    world = World(search=["Hamilton", "Laurell K. Hamilton", "Peter Hamilton (footballeur)", "Peter F. Hamilton"])
    # "Peter Hamilton": the bare name has no page, the footballer is not a writer, the author is
    person, _ = authors.find_person(world.http(), "Peter Hamilton", OWNED_TITLES)
    assert person and person.title == "Peter F. Hamilton"
    asked = " ".join(str(r.url) for r in world.requests)
    assert "Laurell" not in asked and "Edmond" not in asked


def test_namesakes_with_the_same_occupation_are_ranked_by_our_books():
    world = World(search=["Peter Hamilton (historien)", "Peter F. Hamilton"])
    person, note = authors.find_person(world.http(), "Peter Hamilton", ["Pandora's Star", "Judas Unchained"])
    assert person and person.title == "Peter F. Hamilton"
    assert "homonymes écartés : Peter Hamilton (historien)" in note and note.startswith("2 de vos titres")


def test_nobody_matching_gives_none_not_a_guess():
    world = World(search=["Laurell K. Hamilton", "Edmond Hamilton"])
    person, _ = authors.find_person(world.http(), "Peter Hamilton", OWNED_TITLES)
    assert person is None


def test_only_the_public_name_is_sent_to_the_web():
    world = World()
    authors.find_person(world.http(), "Hamilton, Peter F.", ["Mon titre très privé"])
    sent = " ".join(str(r.url) + (r.content or b"").decode() for r in world.requests).lower()
    assert "priv" not in sent and "@" not in sent and "/users/" not in sent
    assert {r.url.host for r in world.requests} <= {"fr.wikipedia.org", "query.wikidata.org"}
    assert all(r.headers["user-agent"].startswith("BibliothequePerso/") for r in world.requests)


def test_wikidata_works_drop_series_editions_and_unlabelled_items():
    works = authors.wikidata_works(World().http(), "Q455495")
    titles = {w["title"] for w in works}
    assert not titles & {"L'Aube de la nuit", "La Saga du Commonwealth", "Greg Mandel", "Sonnie's Edge", "Deathday"}
    assert not any("alchymista" in t for t in titles) and not any(re.fullmatch(r"Q\d+", t) for t in titles)
    by_title = {w["title"]: w for w in works}
    pandore = by_title["L'Étoile de Pandore"]
    assert (pandore["series"], pandore["series_index"], pandore["year"]) == ("La Saga du Commonwealth", 1, 2004)
    assert pandore["title_alt"] == "Pandora's Star"
    dragon = [w for w in works if fold_eq(w["title"], "Dragon déchu")]
    assert len(dragon) == 1 and dragon[0]["year"] == 2001  # three items of the same book merge


def fold_eq(a: str, b: str) -> bool:
    from biblio.series import fold

    return fold(a) == fold(b)


def test_person_facts_and_dates():
    facts = authors.wikidata_person(World().http(), "Q455495")
    assert facts == {
        "human": True, "birth": "1960-03-02", "death": None, "nationality": "Royaume-Uni",
        "website": "http://www.peterfhamilton.co.uk/",
    }  # fmt: skip
    assert authors.iso_date("+1960-03-02T00:00:00Z".lstrip("+"), "9") == "1960"
    assert authors.iso_date("1960-03-01T00:00:00Z", "10") == "1960-03"


def test_refresh_stores_bio_with_attribution_portrait_and_works(man, tmp_path):
    world = World()
    assert authors.refresh(man, world.http(), KEY, "Peter F. Hamilton", OWNED_TITLES, tmp_path / "img") == "found"
    p = authors.get_profile(man, KEY)
    assert p["wikipedia_url"] == "https://fr.wikipedia.org/wiki/Peter_F._Hamilton" and p["wikidata_id"] == "Q455495"
    assert p["bio"].startswith("Peter F. Hamilton, né le 2 mars 1960")
    assert p["bio_source"] == p["wikipedia_url"] and p["bio_license"].startswith("CC BY-SA")
    assert (p["birth"], p["nationality"], p["edited"]) == ("1960-03-02", "Royaume-Uni", 0)
    assert (
        p["image_license"] == "CC BY-SA 3.0" and "Georges Seguin" in p["image_credit"] and "<" not in p["image_credit"]
    )
    assert p["image_page"].startswith("https://commons.wikimedia.org/wiki/File:Peter_F_Hamilton")
    assert (tmp_path / "img" / p["image_file"]).read_bytes() == PORTRAIT
    n = man.execute(
        "SELECT count(*) FROM author_works WHERE author_key = ? AND source = 'wikidata'", (KEY,)
    ).fetchone()[0]
    assert n >= 15
    assert (
        man.execute("SELECT count(*) FROM author_works WHERE source = 'openlibrary'").fetchone()[0] == 0
    )  # Wikidata is enough


def test_a_hand_edited_bio_is_never_overwritten(man, tmp_path):
    world = World()
    authors.refresh(man, world.http(), KEY, "Peter F. Hamilton", OWNED_TITLES, tmp_path)
    authors.save_bio(man, KEY, "Peter F. Hamilton", "Mon texte à moi.")
    assert authors.refresh(man, world.http(), KEY, "Peter F. Hamilton", OWNED_TITLES, tmp_path) == "found"
    p = authors.get_profile(man, KEY)
    assert p["bio"] == "Mon texte à moi." and p["edited"] == 1 and p["bio_source"] is None and p["bio_license"] is None
    assert p["birth"] == "1960-03-02"  # the rest is refreshed
    # emptying the text lets the next refresh bring the Wikipedia one back
    authors.save_bio(man, KEY, "Peter F. Hamilton", "")
    authors.refresh(man, world.http(), KEY, "Peter F. Hamilton", OWNED_TITLES, tmp_path)
    assert authors.get_profile(man, KEY)["bio"].startswith("Peter F. Hamilton, né")


def test_no_bio_authors_are_not_searched(man, tmp_path):
    world = World()
    authors.set_no_bio(man, KEY, "Peter F. Hamilton", True)
    assert authors.refresh(man, world.http(), KEY, "Peter F. Hamilton", OWNED_TITLES, tmp_path) == "skipped"
    assert world.requests == []


def test_unknown_author_is_recorded_as_none_and_offline_is_an_error(man, tmp_path):
    world = World(search=[])
    assert authors.refresh(man, world.http(), "x", "Zzz Qqq", [], tmp_path) == "none"
    assert authors.get_profile(man, "x")["status"] == "none"

    def offline(request):
        raise httpx.ConnectError("down")

    with pytest.raises(SourceError):
        authors.refresh(
            man, Http(transport=httpx.MockTransport(offline), sleep=lambda _: None), "y", "A B", [], tmp_path
        )
    assert authors.get_profile(man, "y") is None  # nothing recorded: the next run tries again


def test_non_free_or_local_images_are_not_used():
    world = World()
    person = authors.wikipedia_summary(world.http(), "Peter F. Hamilton")
    person.image_original = person.image_original.replace("/wikipedia/commons/", "/wikipedia/fr/")
    assert authors.commons_image(world.http(), person) is None  # a local upload may be non-free
    bad = fixture("commons_imageinfo.json")
    page = next(iter(bad["query"]["pages"].values()))
    page["imageinfo"][0]["extmetadata"]["LicenseShortName"]["value"] = "Fair use"
    world2 = World()
    world2.handler = lambda r: (
        httpx.Response(200, json=bad) if r.url.host == "commons.wikimedia.org" else World.handler(world2, r)
    )
    person2 = authors.wikipedia_summary(world2.http(), "Peter F. Hamilton")
    assert authors.commons_image(world2.http(), person2) is None


def test_open_library_completes_a_short_wikidata_list(man, tmp_path):
    world = World()
    world.works_by_qid["Q455495"] = {"results": {"bindings": []}}
    authors.refresh(man, world.http(), KEY, "Peter F. Hamilton", OWNED_TITLES, tmp_path)
    titles = {r[0] for r in man.execute("SELECT title FROM author_works WHERE source = 'openlibrary'")}
    assert "Mindstar Rising" in titles and "Pandora's Star" in titles
    assert not any("Bundle" in t or "Fifty" in t for t in titles)  # bundles and anthologies are noise


# ------------------------------------------------------------------ matching owned and absent
def owned(title, series=None, index=None, skey=None, wid=1):
    return {
        "id": wid,
        "title": title,
        "series": series,
        "series_index": index,
        "series_key": skey,
        "year": None,
        "files": [],
    }


def entries() -> list[dict]:
    return authors.wikidata_works(World().http(), "Q455495")


def build(*works):
    return bibliography.build(list(works), entries())


def kinds(group):
    return [(i["kind"], i["title"]) for i in group["items"]]


def test_owned_books_match_despite_accents_articles_and_original_titles():
    page = build(
        owned("Etoile de Pandore", wid=1),  # no accent, no article
        owned("Manhattan a l'envers", wid=2),
        owned("Mindstar Rising", wid=3),  # original English title
        owned("Le Vide qui songe (La Trilogie du Vide, tome 1)", wid=4),  # subtitle / series in the title
        owned("La Trilogie du Vide - Vide temporel", "La Trilogie du Vide", 2, "trilogie vide", wid=5),  # series prefix
    )
    everything = {i["title"]: i for g in page["series"] for i in g["items"]} | {i["title"]: i for i in page["alone"]}
    for owned_title in ("Etoile de Pandore", "Manhattan a l'envers", "Mindstar Rising"):
        assert everything[owned_title]["kind"] == "owned"
    assert everything["Le Vide qui songe (La Trilogie du Vide, tome 1)"]["kind"] == "owned"
    assert everything["La Trilogie du Vide - Vide temporel"]["kind"] == "owned"
    shown = [i["title"] for g in page["series"] for i in g["items"] if i["kind"] == "absent"] + [
        i["title"] for i in page["alone"] if i["kind"] == "absent"
    ]
    for matched in ("L'Étoile de Pandore", "Manhattan à l'envers", "Mindstar", "Vide qui songe", "Vide temporel"):
        assert matched not in shown  # absorbed: a book never shows twice


def test_absent_books_are_flagged_grouped_by_series_and_ordered():
    page = build(owned("Vide qui songe", "La Trilogie du Vide", 1, "trilogie vide"))
    vide = next(g for g in page["series"] if g["series"] == "La Trilogie du Vide")
    assert kinds(vide) == [("owned", "Vide qui songe"), ("absent", "Vide temporel"), ("absent", "Vide en évolution")]
    assert vide["key"] == "trilogie vide" and vide["owned"] == 1
    absent = vide["items"][1]
    assert (absent["year"], absent["index"], absent["source"]) == (2008, 2, "wikidata") and absent["source_url"]
    assert page["owned"] == 1 and page["total"] > 10


def test_bibliography_series_name_follows_the_library_name():
    page = build(owned("Etoile de Pandore", "L'étoile de Pandore", 1, "etoile pandore"))
    saga = next(g for g in page["series"] if g["series"] == "L'étoile de Pandore")
    assert [t for _, t in kinds(saga)][:2] == ["Etoile de Pandore", "Judas déchaîné /  Judas démasqué"]
    assert not any(g["series"] == "La Saga du Commonwealth" for g in page["series"])


def test_numbers_must_agree_and_unrelated_books_stay_apart():
    assert bibliography.similarity("pandore 1", "pandore 2") == 0.0
    assert bibliography.similarity("emergence", "expansion") == 0.0
    assert bibliography.similarity("great north road", "la grande route du nord") == 0.0
    page = build(owned("Un livre sans rapport", wid=9), owned("Conflit", "L'aube de la nuit", 4, "aube nuit", wid=10))
    assert [i["title"] for i in page["alone"] if i["kind"] == "owned"] == ["Un livre sans rapport"]
    aube = next(g for g in page["series"] if g["series"] == "L'aube de la nuit")
    assert [(i["kind"], i["index"]) for i in aube["items"]] == [
        ("absent", 1),
        ("absent", 2),
        ("absent", 3),
        ("owned", 4),
        ("absent", None),
    ]
    assert page["owned"] == 2


def test_french_split_volumes_match_by_title():
    page = build(
        owned("Emergence", "L'aube de la nuit", 1, "aube nuit"),
        owned("Expansion", "L'aube de la nuit", 2, "aube nuit", wid=2),
    )
    aube = next(g for g in page["series"] if g["series"] == "L'aube de la nuit")
    assert [k for k, _ in kinds(aube)].count("owned") == 2 and aube["owned"] == 2
    assert "Genèse" in [t for k, t in kinds(aube) + [(i["kind"], i["title"]) for i in page["alone"]] if k == "absent"]


# ---- a Wikipedia page named by hand (the automatic search finds nothing or picks a namesake) -------------------------
PULLMAN = summary("Philip Pullman", "écrivain britannique", "Q272114")


class WorldWithOther(World):
    """Same canned web, plus Philip Pullman on the French Wikipedia and a link from the English one."""

    def handler(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host == "fr.wikipedia.org" and path.endswith("/page/summary/Philip_Pullman"):
            self.requests.append(request)
            return httpx.Response(200, json=PULLMAN)
        if host == "en.wikipedia.org" and request.url.params.get("prop") == "langlinks":
            self.requests.append(request)
            titles = request.url.params["titles"]
            links = [{"lang": "fr", "*": "Philip Pullman"}] if titles == "Philip Pullman" else []
            return httpx.Response(200, json={"query": {"pages": {"1": {"title": titles, "langlinks": links}}}})
        return super().handler(request)


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("https://fr.wikipedia.org/wiki/Philip_Pullman", ("fr", "Philip Pullman")),
        ("https://en.wikipedia.org/wiki/Philip_Pullman", ("en", "Philip Pullman")),
        ("https://en.m.wikipedia.org/wiki/Terry_Pratchett#Early_life", ("en", "Terry Pratchett")),
        ("https://fr.wikipedia.org/wiki/Peter_Hamilton_(historien)", ("fr", "Peter Hamilton (historien)")),
        ("https://fr.wikipedia.org/wiki/Andr%C3%A9_Maurois", ("fr", "André Maurois")),
        ("https://fr.wikipedia.org/w/index.php?title=Philip_Pullman&oldid=1", ("fr", "Philip Pullman")),
        ("Philip Pullman", ("fr", "Philip Pullman")),
    ],
)
def test_a_page_is_named_by_its_address_or_its_title(ref, expected):
    assert authors.parse_page(ref) == expected


def test_a_page_of_another_language_is_swapped_for_the_french_article_when_there_is_one():
    world = WorldWithOther()
    assert authors.french_page(world.http(), "en", "Philip Pullman") == ("fr", "Philip Pullman")
    assert authors.french_page(world.http(), "en", "Unknown Person") == ("en", "Unknown Person")
    assert authors.french_page(world.http(), "fr", "Philip Pullman") == ("fr", "Philip Pullman")  # nothing to look up


def test_a_page_pasted_by_hand_is_used_and_remembered(man, tmp_path):
    world = WorldWithOther(search=[])  # the automatic search would find nobody
    # the library writes the name differently from the article: nothing matches by itself
    assert authors.refresh(man, world.http(), "pullman p", "Pullman Ph.", ["La Boussole d'or"], tmp_path) == "none"
    out = authors.refresh(
        man, world.http(), "pullman p", "Pullman Ph.", [], tmp_path, "https://en.wikipedia.org/wiki/Philip_Pullman"
    )
    assert out == "found"
    p = authors.get_profile(man, "pullman p")
    assert p["wikipedia_url"] == "https://fr.wikipedia.org/wiki/Philip_Pullman"  # the French article, found through the link
    assert p["match_note"] == "page indiquée à la main" and p["status"] == "found"
    # a later plain refresh keeps that page instead of searching again
    assert authors.refresh(man, WorldWithOther(search=[]).http(), "pullman p", "Pullman Ph.", [], tmp_path) == "found"
    assert authors.get_profile(man, "pullman p")["wikipedia_title"] == "Philip Pullman"


def test_a_page_named_by_hand_is_not_second_guessed_by_the_automatic_checks(man, tmp_path):
    """A pseudonym or a collective has no 'writer' description and none of our titles: still accepted when chosen."""
    SUMMARIES["Perry_Rhodan"] = summary("Perry Rhodan", "série de science-fiction allemande", None)
    try:
        world = World(search=[])
        assert authors.refresh(man, world.http(), "r", "Perry Rhodan", [], tmp_path) == "none"
        assert authors.refresh(man, world.http(), "r", "Perry Rhodan", [], tmp_path, "Perry Rhodan") == "found"
    finally:
        del SUMMARIES["Perry_Rhodan"]


def test_a_page_that_does_not_exist_is_reported_as_such(man, tmp_path):
    world = WorldWithOther(search=[])
    with pytest.raises(authors.PageNotFound, match="introuvable"):
        authors.refresh(man, world.http(), "z", "Zzz", [], tmp_path, "https://fr.wikipedia.org/wiki/Page_inexistante_xyz")
    assert authors.get_profile(man, "z") is None


# ---- Wikimedia refuses clients that do not say how to reach their author -------------------------------------------
def test_the_user_agent_names_the_app_its_version_and_a_way_to_reach_the_project():
    from biblio import __version__
    from biblio.sources import USER_AGENT

    assert USER_AGENT.startswith(f"BibliothequePerso/{__version__} (https://")  # Wikimedia's policy: a name and a contact
    assert "github.com/clacharm/bibliotheque" in USER_AGENT


def refusing(status: int) -> Http:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="forbidden")

    return Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)


def test_a_refusal_is_not_recorded_as_no_page_for_this_author(man, tmp_path):
    for status in (403, 401):
        with pytest.raises(SourceError, match=str(status)):
            authors.refresh(man, refusing(status), "pullman p", "Philip Pullman", [], tmp_path)
        assert authors.get_profile(man, "pullman p") is None  # nothing recorded: the next try starts afresh
    with pytest.raises(SourceError):
        authors.refresh(man, refusing(403), "pullman p", "Pullman Ph.", [], tmp_path, "https://fr.wikipedia.org/wiki/Philip_Pullman")
    assert authors.get_profile(man, "pullman p") is None


def test_a_page_that_really_does_not_exist_is_still_recorded_as_none(man, tmp_path):
    assert authors.refresh(man, WorldWithOther(search=[]).http(), "z", "Zzz Qqq", [], tmp_path) == "none"
    assert authors.get_profile(man, "z")["status"] == "none"
