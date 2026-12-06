import json
import re
import zipfile
from types import SimpleNamespace

import pytest

from biblio import epub_meta, translate

PAGE = (
    "<html><head><title>x</title></head><body><h1>Chapitre un</h1><p>Il dit <i>non</i> &amp; partit.</p>"
    "<p>Deuxième <b>ligne</b><br/>suite.</p><hr/><div>Texte nu</div><script>var a=1;</script></body></html>"
)


def make_epub(path, pages=(PAGE,)):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr(
            "META-INF/container.xml",
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
            '<rootfile full-path="OEBPS/content.opf"/></rootfiles></container>',
        )
        items = "".join(
            f'<item id="c{i}" href="c{i}.xhtml" media-type="application/xhtml+xml"/>' for i in range(len(pages))
        )
        refs = "".join(f'<itemref idref="c{i}"/>' for i in range(len(pages)))
        z.writestr(
            "OEBPS/content.opf",
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            "<dc:title>Le livre</dc:title><dc:creator>Un Auteur</dc:creator><dc:language>en</dc:language></metadata>"
            f"<manifest>{items}</manifest><spine>{refs}</spine></package>",
        )
        for i, page in enumerate(pages):
            z.writestr(f"OEBPS/c{i}.xhtml", page)
    return path


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setenv("BIBLIO_DATA", str(tmp_path / "data"))
    return tmp_path


def test_a_page_becomes_paragraphs_with_only_italic_bold_and_breaks_kept():
    blocks = translate.read_blocks(PAGE)
    assert blocks == [
        ("h1", "Chapitre un"),
        ("p", "Il dit <i>non</i> &amp; partit."),
        ("p", "Deuxième <b>ligne</b><br/>suite."),
        ("hr", ""),
        ("p", "Texte nu"),
    ]


def test_unbalanced_tags_are_closed_or_dropped():
    assert translate.balanced("a <i>b") == "a <i>b</i>"
    assert translate.balanced("a</b> b") == "a b"


def test_parts_are_cut_after_a_paragraph_and_a_few_lines_left_join_the_last_part():
    blocks = [("p", " ".join(["mot"] * 40)) for _ in range(7)] + [("p", "fin")]
    sizes = [len(p) for p in translate.chunk(blocks, 100)]
    assert sizes == [3, 3, 2]


def test_the_book_is_split_into_a_project(data):
    epub = make_epub(data / "a.epub")
    folder = translate.create_project(epub, "livre")
    book = translate.load_book("livre")
    assert folder.name == "livre" and book["title"] == "Le livre" and book["author"] == "Un Auteur"
    assert [p["id"] for p in book["parts"]] == [1] and book["parts"][0]["title"] == "Chapitre un"
    with pytest.raises(translate.TranslateError):
        translate.create_project(epub, "livre")


def test_part_selection():
    assert translate.parse_parts("1-3,7", 10) == [1, 2, 3, 7]
    assert translate.parse_parts(None, 3) == [1, 2, 3]
    assert translate.parse_parts("2,99", 5) == [2]
    with pytest.raises(translate.TranslateError):
        translate.parse_parts("a-b", 5)


def test_answers_must_carry_every_numbered_paragraph():
    assert translate.parse_answer("[[1]] un\n\n[[2]] deux\ntrois", [1, 2]) == ["un", "deux\ntrois"]
    assert translate.parse_answer("[[1]] un", [1, 2]) is None
    assert translate.parse_answer("[[1]] un\n\n[[3]] trois", [1, 2]) is None
    assert translate.parse_answer("[[1]] un\n\n[[2]] deux\n\n[[3]] trois", [2, 3]) == ["deux", "trois"]


def test_only_the_glossary_terms_present_are_sent_and_checked(tmp_path):
    path = tmp_path / "g.toml"
    path.write_text('keep = ["Tycho"]\n[terms]\n"Belter" = "Ceinturien"\n"Earther" = "Terrien"\n', encoding="utf-8")
    glossary = translate.load_glossary(path)
    terms, keep = translate.relevant(glossary, "The Belters left Tycho.")
    assert terms == {"Belter": "Ceinturien"} and keep == ["Tycho"]
    assert translate.check(["The Belters left Tycho."], ["Les Ceinturiens partirent."], glossary) == [
        "§1 : « Tycho » devait rester tel quel"
    ]
    assert translate.check(["A Belter."], ["Une Ceinturienne."], glossary) == []  # agreement allowed
    assert translate.check(["A Belter."], ["Une Terrienne."], glossary) == [
        "§1 : « Belter » devait être rendu par « Ceinturien »"
    ]
    assert translate.check(["The Belters left Tycho."], ["Les Ceinturiens quittèrent Tycho."], glossary) == []


def test_formatting_lost_or_a_paragraph_too_short_is_reported():
    long = "A " * 40
    issues = translate.check(["Il dit <i>non</i>.", long], ["Il dit non.", "B"], {"terms": {}, "keep": []})
    assert "§1 : italique ou gras perdu" in issues and any(i.startswith("§2 : longueur") for i in issues)


class FakeClient:
    def __init__(self, fail_first=False):
        self.calls = []
        self.fail_first = fail_first
        self.messages = SimpleNamespace(create=self.create)

    def create(self, **kwargs):
        self.calls.append(kwargs)
        user = kwargs["messages"][0]["content"]
        numbers = [int(n) for n in re.findall(r"^\[\[(\d+)\]\] (?!déjà traduit)", user, re.MULTILINE)]
        if self.fail_first and len(self.calls) == 1:
            text = "[[1]] seulement un"
        else:
            lines = [f"[[{i}]] Traduit {i}" for i in numbers]
            text = "\n\n".join(lines)
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=text)],
            usage=SimpleNamespace(input_tokens=1000, output_tokens=500),
            stop_reason="end_turn",
        )


class RefusingClient(FakeClient):
    """Declines every request sent to one of `models` (the API answers 200 with stop_reason "refusal")."""

    def __init__(self, models, parts=None):
        super().__init__()
        self.models, self.parts = set(models), parts

    def create(self, **kwargs):
        got = super().create(**kwargs)
        user = kwargs["messages"][0]["content"]
        if kwargs["model"] in self.models and (self.parts is None or any(f"Partie : {t}" in user for t in self.parts)):
            got.stop_reason, got.content = "refusal", []
        return got


def test_a_run_saves_each_part_and_resumes(data, monkeypatch):
    translate.create_project(make_epub(data / "a.epub"), "livre")
    fake = FakeClient()
    monkeypatch.setattr(translate, "make_client", lambda key: fake)
    monkeypatch.setattr(translate.settings, "load_keys", lambda: {"anthropic": "k"})
    spent = translate.run("livre", "sonnet", "essai", [1], 5.0, False, log=lambda m: None)
    saved = json.loads((data / "data" / "traductions" / "livre" / "essai.json").read_text(encoding="utf-8"))
    assert saved["parts"]["1"]["paragraphs"] == ["Traduit 1", "Traduit 2", "Traduit 3", "Traduit 4"]
    assert fake.calls[0]["model"] == "claude-sonnet-5-5" and round(spent.usd, 4) == round(1000 * 2e-6 + 500 * 10e-6, 4)
    translate.run("livre", "sonnet", "essai", [1], 5.0, False, log=lambda m: None)
    assert len(fake.calls) == 1  # already done: nothing sent again


def test_a_part_refused_by_opus_is_skipped_paid_for_and_reported_with_the_models_below(data, monkeypatch):
    pages = [PAGE, PAGE.replace("Chapitre un", "Chapitre deux")]
    translate.create_project(make_epub(data / "a.epub", pages), "livre")
    book = translate.load_book("livre")
    assert len(book["parts"]) == 2
    first = book["parts"][0]["title"]
    fake = RefusingClient({"claude-opus-5-5"}, parts=[first])
    monkeypatch.setattr(translate, "make_client", lambda key: fake)
    monkeypatch.setattr(translate.settings, "load_keys", lambda: {"anthropic": "k"})
    refused, lines = [], []
    spent = translate.run("livre", "opus", "essai", [1, 2], 5.0, False, log=lines.append, on_refused=refused.append)
    saved = json.loads((data / "data" / "traductions" / "livre" / "essai.json").read_text(encoding="utf-8"))
    assert refused == [1] and list(saved["parts"]) == ["2"]  # the run went on with the next part
    assert spent.input_tokens == 2000  # the refused request is billed too
    assert any("refusée par Claude Opus 5.5" in line for line in lines)
    assert translate.FALLBACKS["opus"] == ["sonnet", "haiku"] and translate.FALLBACKS["fable"] == ["sonnet", "haiku"]

    fake.models = set()  # Sonnet translates it into the same version, and is named as its translator
    translate.run("livre", "sonnet", "essai", [1], 5.0, False, log=lambda m: None)
    saved = json.loads((data / "data" / "traductions" / "livre" / "essai.json").read_text(encoding="utf-8"))
    assert saved["model"] == "opus" and saved["parts"]["1"]["model_id"] == "claude-sonnet-5-5"


def test_a_paragraph_refused_says_so_with_what_it_cost(data, monkeypatch):
    translate.create_project(make_epub(data / "a.epub"), "livre")
    monkeypatch.setattr(translate, "make_client", lambda key: RefusingClient({"claude-fable-5-2"}))
    monkeypatch.setattr(translate.settings, "load_keys", lambda: {"anthropic": "k"})
    translate.run("livre", "sonnet", "essai", [1], 5.0, False, log=lambda m: None)
    with pytest.raises(translate.Refused) as caught:
        translate.translate_paragraph("livre", "essai", 1, 2, "fable")
    assert caught.value.model == "fable" and caught.value.spent.input_tokens == 1000
    assert "Claude Fable 5.2 a refusé" in str(caught.value)


def test_a_wrong_paragraph_count_is_asked_again_once(data, monkeypatch):
    translate.create_project(make_epub(data / "a.epub"), "livre")
    fake = FakeClient(fail_first=True)
    monkeypatch.setattr(translate, "make_client", lambda key: fake)
    monkeypatch.setattr(translate.settings, "load_keys", lambda: {"anthropic": "k"})
    translate.run("livre", "opus", "essai", [1], 5.0, False, log=lambda m: None)
    assert len(fake.calls) == 2 and "paragraphes [1, 2, 3, 4]" in fake.calls[1]["messages"][0]["content"]


def test_the_ceiling_stops_the_run_before_the_request(data, monkeypatch):
    translate.create_project(make_epub(data / "a.epub"), "livre")
    fake = FakeClient()
    monkeypatch.setattr(translate, "make_client", lambda key: fake)
    monkeypatch.setattr(translate.settings, "load_keys", lambda: {"anthropic": "k"})
    messages: list[str] = []
    translate.run("livre", "opus", "essai", [1], 0.0000001, False, log=messages.append)
    assert fake.calls == [] and "plafond" in messages[0]


def test_the_estimate_grows_with_the_model_price():
    part = {"words": 1500, "blocks": [["p", " ".join(["mot"] * 1500)]]}
    cheap, dear = translate.estimate_part(part, "sonnet"), translate.estimate_part(part, "opus")
    assert dear.usd == pytest.approx(2 * cheap.usd) and cheap.output_tokens == 4950


def test_claude_models_include_fable_and_are_named_with_their_version():
    assert translate.MODELS["fable"][0] == "claude-fable-5-2"
    assert translate.engine("fable").label == "Claude Fable 5.2"
    assert translate.engine("opus").label == "Claude Opus 5.5"
    assert translate.claude_label("claude-haiku-5-5") == "Claude Haiku 5.5"
    assert translate.claude_label("claude-fable-5") == "Claude Fable 5"
    assert translate.claude_label("web") == "web"


@pytest.mark.parametrize("layout", [None, "interleaved", "columns"])
def test_the_export_is_an_epub_that_opens(data, monkeypatch, layout):
    translate.create_project(make_epub(data / "a.epub"), "livre")
    monkeypatch.setattr(translate, "make_client", lambda key: FakeClient())
    monkeypatch.setattr(translate.settings, "load_keys", lambda: {"anthropic": "k"})
    translate.run("livre", "sonnet", "essai", [1], 5.0, False, log=lambda m: None)
    out = data / "out.epub"
    info = translate.export("livre", "essai", out, layout)
    assert info["sections"] == 1 and info["untranslated_parts"] == []
    meta = epub_meta.read_meta(out)
    assert meta["language"] == "fr" and meta["author"] == "Un Auteur"
    with zipfile.ZipFile(out) as z:
        assert z.testzip() is None and z.namelist()[0] == "mimetype"
        page = z.read("OEBPS/s001.xhtml").decode()
    assert "Traduit 1" in page and ("Texte nu" in page) == (layout is not None)


def test_a_dialogue_mixing_a_dash_and_guillemets_is_reported():
    issues = translate.check(["“No,” he said."], ["— Non », dit-il."], {"terms": {}, "keep": []})
    assert "§1 : dialogue mélangeant tiret et guillemets" in issues
    assert translate.check(["“No,” he said."], ["— Non, dit-il."], {"terms": {}, "keep": []}) == []


LONG = "Une phrase assez longue pour compter plus de cinq mots dans ce paragraphe numéro"


def test_paragraphs_already_translated_elsewhere_are_reused_and_only_the_others_are_sent(data, monkeypatch):
    pages = (f"<html><body><p>{LONG} un.</p><p>Oui.</p><p>{LONG} deux.</p></body></html>",)
    translate.create_project(make_epub(data / "a.epub", pages), "premier")
    translate.create_project(make_epub(data / "b.epub", pages), "second")
    fake = FakeClient()
    monkeypatch.setattr(translate, "make_client", lambda key: fake)
    monkeypatch.setattr(translate.settings, "load_keys", lambda: {"anthropic": "k"})
    translate.run("premier", "opus", "opus", [1], 5.0, False, log=lambda m: None)
    memory = translate.build_memory("opus", exclude="second")
    assert len(memory) == 2  # "Oui." is too short to be remembered
    translate.run("second", "opus", "opus", [1], 5.0, False, log=lambda m: None, memory=memory)
    request = fake.calls[1]["messages"][0]["content"]
    assert "[[1]] déjà traduit : Traduit 1" in request and "[[2]] Oui." in request
    saved = json.loads((data / "data" / "traductions" / "second" / "opus.json").read_text(encoding="utf-8"))
    assert (
        saved["parts"]["1"]["paragraphs"] == ["Traduit 1", "Traduit 2", "Traduit 3"]
        or saved["parts"]["1"]["reused"] == 2
    )


def test_a_part_wholly_in_the_memory_costs_nothing(data, monkeypatch):
    pages = (f"<html><body><p>{LONG} un.</p><p>{LONG} deux.</p></body></html>",)
    translate.create_project(make_epub(data / "a.epub", pages), "premier")
    translate.create_project(make_epub(data / "b.epub", pages), "second")
    fake = FakeClient()
    monkeypatch.setattr(translate, "make_client", lambda key: fake)
    monkeypatch.setattr(translate.settings, "load_keys", lambda: {"anthropic": "k"})
    translate.run("premier", "opus", "opus", [1], 5.0, False, log=lambda m: None)
    memory = translate.build_memory("opus", exclude="second")
    part = translate.load_book("second")["parts"][0]
    assert translate.estimate_part(part, "opus", None, memory).usd == 0
    translate.run("second", "opus", "opus", [1], 5.0, False, log=lambda m: None, memory=memory)
    assert len(fake.calls) == 1


def test_a_dash_dialogue_loses_its_stray_guillemets():
    assert translate.tidy_dialogue("— Non », dit-il. « Je sais.") == "— Non, dit-il. Je sais."
    assert translate.tidy_dialogue("Elle lut « Dune » hier.") == "Elle lut « Dune » hier."


NO_GLOSSARY = {"terms": {}, "keep": []}


def test_figures_english_left_over_and_vanished_names_are_reported():
    assert (
        translate.check(
            ["He paid 1,200 dollars for 3.5 tons."], ["Il paya 1 200 dollars pour 3,5 tonnes."], NO_GLOSSARY
        )
        == []
    )
    assert translate.check(["He paid 1,200 dollars."], ["Il paya 1 300 dollars."], NO_GLOSSARY) == [
        "§1 : nombre absent ou changé (1200)"
    ]
    english = "He said that the ship was ready and that they would leave."
    assert "§1 : semble resté en anglais" in translate.check([english], [english], NO_GLOSSARY)
    issues = translate.check(
        ["They waited for Holden.", "Later, Naomi spoke to Holden."],
        ["Ils attendirent Holden.", "Plus tard, Naomi lui parla."],
        NO_GLOSSARY,
    )
    assert issues == ["§2 : « Holden » absent de la traduction"]  # kept elsewhere, so its absence is suspect


def test_names_skip_the_words_that_open_a_sentence():
    assert translate.names_in("The crew of the Rocinante met Avasarala. “Holden,” she said.") == {
        "Rocinante",
        "Avasarala",
    }


def test_references_are_earlier_paragraphs_with_the_same_names_validated_first():
    book = {
        "parts": [
            {"id": 1, "blocks": [["p", "Holden flew the Rocinante."], ["p", "Rain."]]},
            {"id": 2, "blocks": [["p", "So Holden left."]]},
            {"id": 3, "blocks": [["p", "Then Holden and Naomi talked."]]},
        ]
    }
    done = {
        "1": {"paragraphs": ["Holden pilotait le Rossinante.", "Pluie."], "validated": True},
        "2": {"paragraphs": ["Alors Holden partit."]},
    }
    refs = translate.references(book, done, 3, {"Holden", "Naomi", "Rocinante"})
    assert refs == [("Holden flew the Rocinante.", "Holden pilotait le Rossinante.")]


def test_the_style_sheet_is_read_line_by_line_with_a_default(tmp_path):
    assert any(line.startswith("Dialogues") for line in translate.load_style(None))
    path = tmp_path / "style.md"
    path.write_text("# commentaire\n- Tutoiement entre Holden et Naomi.\n\nPassé simple.\n", encoding="utf-8")
    assert translate.load_style(path) == ["Tutoiement entre Holden et Naomi.", "Passé simple."]


def test_the_style_sheet_and_references_go_into_the_request(data):
    translate.create_project(make_epub(data / "a.epub"), "livre")
    book = translate.load_book("livre")
    text = translate.request_text(
        book,
        book["parts"][0],
        NO_GLOSSARY,
        None,
        None,
        ["Vouvoiement de rigueur."],
        [("Holden ran.", "Holden courut.")],
    )
    assert "- Vouvoiement de rigueur." in text and "EN : Holden ran.\nFR : Holden courut." in text
    assert text.index("fiche de style") < text.index("Traductions précédentes") < text.index("Paragraphes à traduire")


class FakeOllama:
    def __init__(self):
        self.calls = []

    def chat(self, model, user, system=None, options=None):
        self.calls.append({"model": model, "user": user, "system": system, "options": options})
        source = user.split("[Source Text]\n", 1)[-1].split("\n\n[Translation Tasks]", 1)[0]
        if "Third" in source:
            return "« Ah. »\n« Oh. »", 5, 5
        if "Second" in source:
            return "FR Chapitre un & co <b>FR Second</b>", 50, 20  # copies the paragraph before, adds bold
        return f"<think>hm</think>FR {source} & co", 50, 20


def local_setup(monkeypatch, fake):
    monkeypatch.setattr(translate, "make_local_client", lambda: fake)
    monkeypatch.setattr(translate.ollama, "installed", lambda: [{"name": "hf.co/tencent/Hy-MT2-7B-GGUF:Q4_K_M"}])


def test_a_local_model_translates_paragraph_by_paragraph_for_free(data, monkeypatch):
    translate.create_project(make_epub(data / "a.epub"), "livre")
    (data / "data" / "traductions" / "livre" / "style.md").write_text("Passé simple.\n", encoding="utf-8")
    fake = FakeOllama()
    local_setup(monkeypatch, fake)
    monkeypatch.setattr(translate.settings, "load_keys", dict)  # no Anthropic key needed
    spent = translate.run("livre", "hy-mt2-q4", "local", [1], 0.0, False, log=lambda m: None)
    saved = translate.load_variant("livre", "local")["parts"]["1"]
    assert len(fake.calls) == 4 and spent.usd == 0 and saved["usd"] == 0
    assert fake.calls[0]["model"] == "hf.co/tencent/Hy-MT2-7B-GGUF:Q4_K_M" and fake.calls[0]["options"]["top_k"] == 20
    assert "1. Editorial decision: Passé simple." in fake.calls[0]["user"]
    assert "Il dit <i>non</i> & partit." in fake.calls[1]["user"]  # the model reads plain characters, tags kept
    assert saved["paragraphs"][1] == "FR Il dit <i>non</i> &amp; partit. &amp; co"  # stored escaped again
    assert "The paragraphs just before" in fake.calls[1]["user"] and "Chapitre un" in fake.calls[1]["user"]


def test_a_local_model_not_installed_is_refused(data, monkeypatch):
    translate.create_project(make_epub(data / "a.epub"), "livre")
    monkeypatch.setattr(translate.ollama, "installed", list)
    with pytest.raises(translate.TranslateError, match="pas installé"):
        translate.run("livre", "translategemma-12b", "g", [1], 0.0, False, log=lambda m: None)


def test_translategemma_gets_its_own_fixed_prompt():
    e = translate.engine("translategemma-12b")
    system, user = translate.local_prompt(e, "Hi &amp; bye", {"terms": {"Hi": "Salut"}, "keep": []}, ["x"], [], [])
    assert system is None and user.startswith("You are a professional English (en) to French (fr) translator")
    assert user.endswith("into French:\n\n\nHi & bye") and "Salut" not in user


def test_a_validated_part_is_not_translated_again(data, monkeypatch):
    translate.create_project(make_epub(data / "a.epub"), "livre")
    fake = FakeOllama()
    local_setup(monkeypatch, fake)
    translate.run("livre", "hy-mt2-q4", "local", [1], 0.0, False, log=lambda m: None)
    path = translate.project_dir("livre") / "local.json"
    data_ = translate.read_json(path)
    data_["parts"]["1"]["validated"] = True
    translate.write_json(path, data_)
    fake.calls.clear()
    translate.run("livre", "hy-mt2-q4", "local", [1], 0.0, True, log=lambda m: None)
    assert fake.calls == []


@pytest.mark.parametrize(
    ("given", "wanted"),
    [
        ("« Ah. Salut. »", "— Ah. Salut."),
        (
            "« Jamais rencontrés là-dedans », dit-elle en tendant la main. « Caitlin Esquibel. »",
            "— Jamais rencontrés là-dedans, dit-elle en tendant la main. Caitlin Esquibel.",
        ),
        ('"Merci," dit Solomon. "Je suis ingénieur."', "— Merci, dit Solomon. Je suis ingénieur."),
        ("Sa voix s’éleva derrière lui. « Alors, salut. »", "Sa voix s’éleva derrière lui.<br/>— Alors, salut."),
        ("Il trouvait « spécialiste » vulgaire.", "Il trouvait « spécialiste » vulgaire."),
        ("L'homme n'est pas là.", "L’homme n’est pas là."),
    ],
)
def test_a_local_models_dialogue_is_put_the_french_way(given, wanted):
    assert translate.french_dialogue(given) == wanted


def test_a_local_model_neither_adds_formatting_nor_repeats_the_paragraph_before(data, monkeypatch):
    page = "<html><body><p>Chapitre un</p><p>Second</p><p>Third</p></body></html>"
    translate.create_project(make_epub(data / "a.epub", (page,)), "livre")
    local_setup(monkeypatch, FakeOllama())
    translate.run("livre", "hy-mt2-q4", "local", [1], 0.0, False, log=lambda m: None)
    saved = translate.load_variant("livre", "local")["parts"]["1"]["paragraphs"]
    assert saved == ["FR Chapitre un &amp; co", "FR Second", "— Ah.<br/>— Oh."]
    calls = translate.make_local_client().calls
    assert "Keep the tags" not in calls[0]["user"]


def test_a_line_break_inside_a_translated_paragraph_is_kept():
    assert (
        translate.line_breaks("Sa voix s’éleva.\n— Alors, salut.  \n— Salut.")
        == "Sa voix s’éleva.<br/>— Alors, salut.<br/>— Salut."
    )
    assert translate.from_model("« Ah. »\n« Oh. »") == "« Ah. »<br/>« Oh. »"


@pytest.mark.parametrize(
    ("issue", "side", "found_in", "wanted"),
    [
        ("§2 : « Earther » devait être rendu par « Terrien »", "en", "Two Earthers came.", "Earthers"),
        ("§1 : « Rocinante » devait rester tel quel", "en", "The rocinante left.", "rocinante"),
        ("§3 : « Holden » absent de la traduction", "en", "Holden and Naomi.", "Holden"),
        ("§4 : nombre absent ou changé (1200, 3)", "en", "About 1,200 of them, 3 ships.", "1,200"),
        ("§5 : semble resté en anglais", "fr", "Il dit the end of it.", "the"),
        ("§6 : dialogue mélangeant tiret et guillemets", "fr", "— Non », dit-il.", "»"),
    ],
)
def test_an_issue_says_its_paragraph_and_what_to_underline(issue, side, found_in, wanted):
    flag = translate.issue_marks(issue)
    assert flag["paragraph"] == int(issue[1]) and flag["what"] == issue.split(" : ", 1)[1]
    mark = flag["marks"][0]
    assert mark["side"] == side
    found = re.search(mark["pattern"], found_in, re.IGNORECASE if "i" in mark["flags"] else 0)
    assert found and found.group() == wanted


def test_a_figure_is_not_found_inside_a_bigger_one_and_formatting_marks_both_sides():
    mark = translate.issue_marks("§1 : nombre absent ou changé (12)")["marks"][0]
    assert not re.search(mark["pattern"], "In 2012, 123 ships") and re.search(mark["pattern"], "the 12 ships")
    assert translate.issue_marks("§1 : italique ou gras perdu")["marks"] == [
        {"side": "en", "tags": True},
        {"side": "fr", "tags": True},
    ]
    old = translate.issue_marks("« Belter » devait rester tel quel")  # written before issues carried their §n
    assert old["paragraph"] is None and old["marks"][0]["side"] == "en"


def test_an_unfinished_part_keeps_its_paragraphs_and_only_the_others_are_sent(data, monkeypatch):
    translate.create_project(make_epub(data / "a.epub"), "livre")
    fake = FakeClient()
    monkeypatch.setattr(translate, "make_client", lambda key: fake)
    monkeypatch.setattr(translate.settings, "load_keys", lambda: {"anthropic": "k"})
    path = translate.project_dir("livre") / "essai.json"
    translate.write_json(
        path,
        {
            "model": "web",
            "parts": {
                "1": {
                    "paragraphs": ["", "Il dit <i>non</i> et partit.", "", ""],
                    "issues": [],
                    "usd": 0.0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "reused": 0,
                    "origins": {"2": "google"},
                }
            },
        },
    )
    assert not translate.complete(translate.read_json(path)["parts"]["1"])
    assert translate.check(["A b c."] * 2, ["", "A b c d."], {"terms": {}, "keep": []}) == []  # empty: not checked
    translate.run("livre", "sonnet", "essai", [1], 5.0, False, log=lambda m: None)
    sent = fake.calls[0]["messages"][0]["content"]
    assert "[[2]] déjà traduit : Il dit <i>non</i> et partit." in sent
    got = translate.read_json(path)["parts"]["1"]
    assert got["paragraphs"] == ["Traduit 1", "Il dit <i>non</i> et partit.", "Traduit 3", "Traduit 4"]
    assert got["origins"] == {"2": "google"} and translate.complete(got)
    info = translate.export("livre", "essai", data / "out.epub")
    assert info["parts"] == 1 and info["unfinished_parts"] == [] and info["sections"] == 1


def test_an_unfinished_part_is_exported_with_its_missing_paragraphs_in_english(data):
    translate.create_project(make_epub(data / "a.epub"), "livre")
    translate.write_json(
        translate.project_dir("livre") / "essai.json",
        {
            "model": "web",
            "parts": {
                "1": {
                    "paragraphs": ["Chapitre premier", "", "", ""],
                    "issues": ["§1 : x"],
                    "usd": 0.0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                }
            },
        },
    )
    info = translate.export("livre", "essai", data / "out.epub")
    assert info["unfinished_parts"] == [1] and info["with_issues"] == 1 and info["parts"] == 1
    with zipfile.ZipFile(data / "out.epub") as z:
        page = z.read("OEBPS/s001.xhtml").decode()
    assert "Chapitre premier" in page and "Texte nu" in page


def test_one_paragraph_is_sent_again_alone_with_its_current_translation_and_the_points_raised(data, monkeypatch):
    translate.create_project(make_epub(data / "a.epub"), "livre")
    fake = FakeClient()
    monkeypatch.setattr(translate, "make_client", lambda key: fake)
    monkeypatch.setattr(translate.settings, "load_keys", lambda: {"anthropic": "k"})
    translate.run("livre", "sonnet", "essai", [1], 5.0, False, log=lambda m: None)
    path = translate.project_dir("livre") / "essai.json"
    data_ = translate.read_json(path)
    data_["parts"]["1"]["issues"] = ["§3 : longueur inhabituelle (50 → 10 caractères)"]
    translate.write_json(path, data_)
    before = translate.read_json(path)
    assert translate.estimate_paragraph("livre", "essai", 1, 3, "sonnet").usd > 0
    got = translate.translate_paragraph("livre", "essai", 1, 3, "sonnet", note="plus familier")
    sent = fake.calls[-1]["messages"][0]["content"]
    assert "Traduction actuelle de [[3]], à améliorer : Traduit 3" in sent
    assert "longueur inhabituelle" in sent and "plus familier" in sent
    assert "[[2]] déjà traduit : Traduit 2" in sent and "[[4]] déjà traduit : Traduit 4" in sent
    assert got["text"] == "Traduit 3" and got["usd"] > 0
    assert translate.read_json(path) == before  # a proposal only: nothing saved
    with pytest.raises(translate.TranslateError):
        translate.translate_paragraph("livre", "essai", 1, 9, "sonnet")


def test_the_export_carries_the_series_the_translators_and_the_original_but_not_its_isbn(data):
    translate.create_project(make_epub(data / "a.epub"), "livre")
    part = {"paragraphs": ["Chapitre premier", "Il dit", "Deuxième", "Texte"], "issues": [], "usd": 0.0}
    part |= {"input_tokens": 0, "output_tokens": 0, "model_id": "claude-haiku-5-5", "origins": {"2": "google"}}
    translate.write_json(translate.project_dir("livre") / "essai.json", {"model": "haiku", "parts": {"1": part}})
    original = {
        "title": "Le livre",
        "author": "Un Auteur ; Une Autrice",
        "series": "La Saga",
        "series_index": 2.5,
        "year": 2014,
        "isbn": "9780316217620",
        "summary": "An original summary.",
        "subjects": '["Science fiction"]',
    }
    first = translate.export("livre", "essai", data / "a.epub.out", "interleaved", original=original)
    meta = epub_meta.read_meta(data / "a.epub.out")
    assert first["title"] == meta["title"] == "Le livre — bilingue"
    assert meta["author"] == "Un Auteur ; Une Autrice" and meta["series"] == "La Saga" and meta["series_index"] == 2.5
    assert meta["isbn"] is None and meta["year"] == 2014 and meta["language"] == "fr"
    assert "Science fiction" in meta["subjects"] and "Traduction automatique" in meta["subjects"]
    assert "Claude Haiku 5.5" in meta["summary"] and "Google Traduction" in meta["summary"]
    with zipfile.ZipFile(data / "a.epub.out") as z:
        opf = z.read("OEBPS/content.opf").decode()
    assert "<dc:source>urn:isbn:9780316217620</dc:source>" in opf and "<dc:language>en</dc:language>" in opf
    assert 'property="role" scheme="marc:relators">trl</meta>' in opf
    translate.export("livre", "essai", data / "b.epub", "interleaved", original=original)
    with zipfile.ZipFile(data / "b.epub") as z:
        again = z.read("OEBPS/content.opf").decode()
    uid = re.compile(r'<dc:identifier id="uid">([^<]+)<')
    assert uid.search(opf).group(1) == uid.search(again).group(1)  # the same book for a reader, export after export
    plain = translate.export("livre", "essai", data / "c.epub")
    assert plain["title"] == "Le livre — traduction"


@pytest.mark.parametrize("layout", [None, "interleaved", "columns"])
def test_export_escapes_model_text_without_damaging_entities_or_chapter_endings(data, layout):
    from xml.etree import ElementTree as ET

    translate.create_project(make_epub(data / "a.epub"), "livre")
    paragraphs = [
        "Chapitre premier",
        "Stone & Sibbets ; <i>Will &amp; Grace</i> !",
        "2 &lt; 3 &nbsp; &copy; <b>suite</b><br>Encore.",
        "FIN DU CHAPITRE",
    ]
    translate.write_json(
        translate.project_dir("livre") / "essai.json",
        {
            "model": "web",
            "parts": {"1": {"paragraphs": paragraphs, "issues": [], "usd": 0}},
        },
    )
    out = data / "out.epub"
    translate.export("livre", "essai", out, layout)
    with zipfile.ZipFile(out) as z:
        for name in z.namelist():
            if name.endswith((".xhtml", ".ncx", ".opf")):
                ET.fromstring(z.read(name))
        chapter = ET.fromstring(z.read("OEBPS/s001.xhtml"))
        text = "".join(chapter.itertext())
        assert "Stone & Sibbets" in text and "Will & Grace" in text
        assert "2 < 3" in text and "©" in text and "FIN DU CHAPITRE" in text
        assert any(node.text == "Will & Grace" for node in chapter.findall(".//{*}i"))
        assert "&amp\xa0;" not in z.read("OEBPS/s001.xhtml").decode()


def test_export_keeps_the_tail_of_a_short_legacy_translation_in_english(data):
    translate.create_project(make_epub(data / "a.epub"), "livre")
    translate.write_json(
        translate.project_dir("livre") / "essai.json",
        {
            "model": "web",
            "parts": {"1": {"paragraphs": ["Chapitre premier"], "issues": [], "usd": 0}},
        },
    )
    out = data / "out.epub"
    result = translate.export("livre", "essai", out)
    assert result["unfinished_parts"] == [1]
    with zipfile.ZipFile(out) as z:
        assert "Texte nu" in z.read("OEBPS/s001.xhtml").decode()


def test_partial_export_reports_parts_that_were_left_out(data):
    translate.create_project(make_epub(data / "a.epub", (PAGE, PAGE)), "livre")
    translate.write_json(
        translate.project_dir("livre") / "essai.json",
        {
            "model": "web",
            "parts": {"1": {"paragraphs": ["Un", "Deux", "Trois", "Fin"], "issues": [], "usd": 0}},
        },
    )
    result = translate.export("livre", "essai", data / "out.epub", only_translated=True)
    assert result["omitted_parts"] == [2] and result["parts"] == 1
    result = translate.export("livre", "essai", data / "out.epub")
    assert result["omitted_parts"] == [] and result["untranslated_parts"] == [2]


@pytest.mark.parametrize("cover_style", ["epub2", "epub3", "guide"])
def test_export_embeds_cover_metadata_and_replaces_source_toc_with_working_links(data, cover_style):
    from xml.etree import ElementTree as ET

    from tests.test_covers import png

    source = make_epub(
        data / "a.epub",
        (
            "<html><body><h1>Contents</h1><p>Chapter one (old unlinked contents)</p></body></html>",
            PAGE,
        ),
    )
    with zipfile.ZipFile(source) as z:
        files = {name: z.read(name) for name in z.namelist()}
    opf = files["OEBPS/content.opf"].decode()
    image_item = '<item id="jacket" href="images/jacket.png" media-type="image/png"'
    image_item += ' properties="cover-image"/>' if cover_style == "epub3" else "/>"
    if cover_style == "epub2":
        opf = opf.replace("</metadata>", '<meta name="cover" content="jacket"/></metadata>')
    opf = opf.replace(
        "</manifest>",
        image_item + '<item id="front" href="front.xhtml" media-type="application/xhtml+xml"/></manifest>',
    )
    opf = opf.replace(
        "</package>",
        '<guide><reference type="toc" href="c0.xhtml"/><reference type="cover" href="front.xhtml"/></guide></package>',
    )
    files["OEBPS/content.opf"] = opf.encode()
    files["OEBPS/front.xhtml"] = b'<html><body><img src="images/jacket.png"/></body></html>'
    files["OEBPS/images/jacket.png"] = png((200, 100, 50))
    with zipfile.ZipFile(source, "w") as z:
        for name, content in files.items():
            z.writestr(name, content)
    folder = translate.create_project(source, "livre")
    assert (folder / "cover.png").read_bytes() == files["OEBPS/images/jacket.png"]
    # Existing projects did not save structural page information: detect it from the source EPUB too.
    book = translate.load_book("livre")
    book.pop("structural_sections")
    translate.write_json(folder / "source.json", book)
    translate.write_json(
        folder / "essai.json",
        {
            "model": "web",
            "parts": {"2": {"paragraphs": ["Titre", "Texte", "Suite", "Fin"], "issues": [], "usd": 0}},
        },
    )
    out = data / "out.epub"
    result = translate.export("livre", "essai", out)
    assert result["has_cover"] and result["sections"] == 1
    with zipfile.ZipFile(out) as z:
        opf = ET.fromstring(z.read("OEBPS/content.opf"))
        items = {e.get("id"): e for e in opf.findall(".//{*}manifest/{*}item")}
        assert items["cover-image"].get("properties") == "cover-image"
        assert items["cover-image"].get("media-type") == "image/png"
        assert opf.find('.//{*}meta[@name="cover"]').get("content") == "cover-image"
        assert opf.find('.//{*}guide/{*}reference[@type="cover"]').get("href") == "cover.xhtml"
        assert opf.find(".//{*}spine/{*}itemref").get("idref") == "cover-page"
        assert z.read("OEBPS/cover.png") == files["OEBPS/images/jacket.png"]
        cover_page = ET.fromstring(z.read("OEBPS/cover.xhtml"))
        assert cover_page.find(".//{*}image").get("{http://www.w3.org/1999/xlink}href") == "cover.png"
        assert cover_page.find(".//{*}svg").get("preserveAspectRatio") == "xMidYMid meet"
        assert "svg" in items["cover-page"].get("properties", "").split()
        nav = ET.fromstring(z.read("OEBPS/nav.xhtml"))
        links = nav.findall('.//{*}nav[@id="toc"]/{*}ol/{*}li/{*}a')
        assert len(links) == 1 and links[0].get("href") == "s001.xhtml"
        assert "old unlinked contents" not in z.read("OEBPS/s001.xhtml").decode()
        for a in nav.findall(".//{*}a"):
            assert "OEBPS/" + a.get("href").split("#")[0] in z.namelist()
        for ref in ET.fromstring(z.read("OEBPS/toc.ncx")).findall(".//{*}content"):
            assert "OEBPS/" + ref.get("src") in z.namelist()


# ---- a conversation about one paragraph, and what it adds to the glossary and the style sheet -----------------------
SHARED_GLOSSARY = """# Glossaire commun : un commentaire à garder.
keep = ["Canterbury", "Tycho"]

[terms]
"Belter" = "Ceinturien"  # relevé dans les éditions françaises
"Earther" = "Terrien"
"""


def test_a_term_is_added_to_the_glossary_in_use_without_losing_its_comments(data):
    translate.create_project(make_epub(data / "a.epub"), "livre")
    shared = data / "data" / "traductions" / "glossary.toml"
    shared.write_text(SHARED_GLOSSARY, encoding="utf-8")
    assert translate.add_to_glossary("livre", "Rocinante", "") == shared  # no own glossary: the shared one
    translate.add_to_glossary("livre", 'the "Roci"', "la Roci")
    text = shared.read_text(encoding="utf-8")
    assert "un commentaire à garder" in text and "relevé dans les éditions françaises" in text
    glossary = translate.load_glossary(shared)
    assert glossary["keep"] == ["Canterbury", "Tycho", "Rocinante"]
    assert glossary["terms"]['the "Roci"'] == "la Roci" and glossary["terms"]["Belter"] == "Ceinturien"
    with pytest.raises(translate.TranslateError, match="déjà"):
        translate.add_to_glossary("livre", "belter", "Ceinturienne")
    with pytest.raises(translate.TranslateError, match="déjà"):
        translate.add_to_glossary("livre", "tycho", "")


def test_a_term_added_where_there_is_no_glossary_yet_creates_it(data):
    translate.create_project(make_epub(data / "a.epub"), "livre")
    path = translate.add_to_glossary("livre", "Earther", "Terrien")
    path2 = translate.add_to_glossary("livre", "Canterbury", "")
    assert path == path2 and translate.load_glossary(path) == {"terms": {"Earther": "Terrien"}, "keep": ["Canterbury"]}


def test_a_decision_is_added_at_the_end_of_the_style_sheet_in_use(data):
    translate.create_project(make_epub(data / "a.epub"), "livre")
    path = translate.add_to_style("livre", "Holden et Naomi se tutoient.")
    assert translate.load_style(path)[-1] == "Holden et Naomi se tutoient."
    assert "Temps du récit" in path.read_text(encoding="utf-8")  # started from the default sheet
    with pytest.raises(translate.TranslateError, match="déjà"):
        translate.add_to_style("livre", "holden et naomi se tutoient")


class ChatClient:
    """Answers a conversation as the model would, in the JSON the schema asks for."""

    def __init__(self, answer):
        self.calls, self.answer = [], answer
        self.messages = SimpleNamespace(create=self.create)

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=json.dumps(self.answer))],
            usage=SimpleNamespace(input_tokens=3000, output_tokens=400),
            stop_reason="end_turn",
        )


def test_a_conversation_about_a_paragraph_answers_and_proposes(data, monkeypatch):
    translate.create_project(make_epub(data / "a.epub"), "livre")
    monkeypatch.setattr(translate, "make_client", lambda key: FakeClient())
    monkeypatch.setattr(translate.settings, "load_keys", lambda: {"anthropic": "k"})
    translate.run("livre", "sonnet", "essai", [1], 5.0, False, log=lambda m: None)
    (data / "data" / "traductions" / "glossary.toml").write_text(SHARED_GLOSSARY, encoding="utf-8")
    answer = {
        "reply": "Oui, plus familier : « se tira ».",
        "translation": "[[2]] Il se tira <i>vite</i>",
        "glossary": [{"en": "Belter", "fr": "Ceinturien"}, {"en": "Roci", "fr": ""}],
        "style": [
            "Temps du récit : passé simple et imparfait, comme dans les romans publiés en français.",
            "Amos jure.",
        ],
    }
    fake = ChatClient(answer)
    monkeypatch.setattr(translate, "make_client", lambda key: fake)
    history = [
        {"role": "user", "content": "Pourquoi « partit » ?"},
        {"role": "assistant", "content": "C'est le passé simple."},
        {"role": "user", "content": "Plus familier."},
    ]
    got = translate.chat_paragraph("livre", "essai", 1, 2, "opus", history)
    call = fake.calls[0]
    assert call["model"] == "claude-opus-5-5" and call["output_config"]["format"]["type"] == "json_schema"
    sent = call["messages"]
    assert [m["role"] for m in sent] == ["user", "assistant", "user"]
    assert "Traduit 2" in sent[0]["content"] and sent[0]["content"].endswith("Pourquoi « partit » ?")  # context first
    assert sent[2]["content"] == "Plus familier."
    assert got["reply"] == answer["reply"] and got["translation"] == "Il se tira <i>vite</i>"
    assert got["glossary"] == [{"en": "Roci", "fr": ""}]  # Belter is already in the glossary
    assert got["style"] == ["Amos jure."]  # the tense is already in the style sheet
    assert got["turn"] and got["usd"] == pytest.approx(3000 * 4e-6 + 400 * 20e-6)
    assert translate.estimate_chat("livre", "essai", 1, 2, "opus", history).input_tokens > 0


def test_a_conversation_is_only_with_claude(data):
    translate.create_project(make_epub(data / "a.epub"), "livre")
    with pytest.raises(translate.TranslateError, match="Claude"):
        translate.chat_paragraph("livre", "essai", 1, 1, "hy-mt2-q4", [{"role": "user", "content": "?"}])
