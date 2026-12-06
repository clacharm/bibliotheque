"""Routes of the translation page: projects (an EPUB cut into parts), the two-pane view, estimate then run, export.

Nothing is sent to Claude without the ceiling (`max_usd`) the user saw: `estimate` announces the cost, `run` refuses
to start without it. A local model (Ollama) costs nothing: its estimate is a duration. The work itself is done by
biblio.translate, the same engine as the command line.
"""

import copy
import re
import threading
import time
import tomllib
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from biblio import ai, findreplace, ollama, settings, translate, translation_structure
from biblio.translate import MODELS, Spent, TranslateError
from biblio.web import reader_api, translation_shelf
from biblio.web.classify_api import library_rw, paths

router = APIRouter(prefix="/api/translation")

EFFORTS = ("low", "medium", "high", "default")
LAYOUTS = {"fr": None, "interleaved": "interleaved", "columns": "columns"}
FRESH_JOB: dict = {
    "running": False,
    "stop": False,
    "name": "",
    "variant": "",
    "total": 0,
    "done": 0,
    "usd": 0.0,
    "max_usd": 0.0,
    "log": [],
    "error": "",
    "model": "",
    "refused": [],  # parts the model declined: the page offers to send them to a model below
}
JOB: dict = copy.deepcopy(FRESH_JOB)
LOCK = threading.Lock()


def fail(exc: TranslateError) -> HTTPException:
    return HTTPException(400, str(exc))


def project_or_404(name: str) -> dict:
    try:
        return translate.load_book(name)
    except TranslateError as exc:
        raise HTTPException(404, str(exc)) from exc


def variant_name(model: str, variant: str | None) -> str:
    chosen = (variant or re.sub(r"[^\w.-]+", "-", model.removeprefix("ollama:"))).strip()
    if not chosen or not re.fullmatch(r"[\w.-]+", chosen) or chosen in translate.RESERVED:
        raise HTTPException(400, "Nom de version : lettres, chiffres, tirets et points seulement.")
    return chosen


@router.get("/models")
def models() -> dict:
    """Claude's models, and the local ones: those proposed (installed or not) and any other model Ollama has."""
    running = ollama.version()
    have = ollama.installed() if running else []
    local = []
    for e in translate.LOCAL_MODELS.values():
        local.append(
            {
                "id": e.alias,
                "label": e.label,
                "model": e.model_id,
                "size_gb": e.size_gb,
                "installed": any(ollama.same_model(m["name"], e.model_id) for m in have),
                "glossary": e.prompt != "translategemma",
            }
        )
    for m in have:
        if not any(ollama.same_model(m["name"], e.model_id) for e in translate.LOCAL_MODELS.values()):
            local.append(
                {
                    "id": "ollama:" + m["name"],
                    "label": m["name"],
                    "model": m["name"],
                    "size_gb": round(m["size"] / 1e9, 1),
                    "installed": True,
                    "glossary": True,
                }
            )
    return {
        "models": [
            {
                "id": k,
                "model": v[0],
                "label": translate.claude_label(v[0]),
                "price_in": v[1],
                "price_out": v[2],
                "fallbacks": translate.FALLBACKS.get(k, []),
            }
            for k, v in MODELS.items()
        ],
        "local": local,
        "ollama": running,
        "key_set": bool(settings.load_keys().get("anthropic")),
    }


class Pull(BaseModel):
    model: str


@router.post("/ollama/pull")
def pull_start(body: Pull) -> dict:
    """Download one of the proposed local models (the others are installed with Ollama itself)."""
    if body.model not in translate.LOCAL_MODELS:
        raise HTTPException(400, "Modèle inconnu")
    if not ollama.version():
        raise HTTPException(412, "Ollama ne répond pas : lancez l'application Ollama.")
    return ollama.pull(translate.LOCAL_MODELS[body.model].model_id)


@router.get("/ollama/pull")
def pull_state(model: str) -> dict:
    e = translate.LOCAL_MODELS.get(model)
    if not e:
        raise HTTPException(400, "Modèle inconnu")
    return ollama.PULLS.get(e.model_id, {"running": False, "status": "", "total": 0, "completed": 0, "error": ""})


@router.get("/projects")
def projects() -> list[dict]:
    base = translate.data_dir() / "traductions"
    found = []
    for source in sorted(base.glob("*/source.json")) if base.exists() else []:
        name = source.parent.name
        try:
            book = translate.read_json(source)
            variants = {}
            for v in translate.variants_of(name):
                parts = translate.load_variant(name, v)["parts"]
                variants[v] = {
                    "done": sum(translate.complete(p) for p in parts.values()),
                    "issues": sum(1 for p in parts.values() if p["issues"]),
                    "usd": round(sum(p["usd"] for p in parts.values()), 3),
                }
        except (OSError, ValueError, KeyError):
            continue
        found.append(
            {
                "name": name,
                "title": book["title"],
                "author": book["author"],
                "parts": len(book["parts"]),
                "words": sum(p["words"] for p in book["parts"]),
                "variants": variants,
                "has_cover": any(source.parent.glob("cover.*")),
            }
        )
    return found


@router.get("/library")
def library(q: str = Query(min_length=2)) -> list[dict]:
    """EPUB files of the library whose title or author contains the text."""
    like = f"%{q.strip()}%"
    rows = (
        library_rw()
        .execute(
            "SELECT f.id, w.title, w.author, w.language FROM files f JOIN works w ON w.id = f.work_id"
            " WHERE f.ext = 'epub' AND (w.title LIKE ? OR w.author LIKE ?) ORDER BY w.title LIMIT 40",
            (like, like),
        )
        .fetchall()
    )
    return [dict(r) for r in rows]


class NewProject(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    file_id: int | None = None
    path: str | None = None
    words: int = Field(default=translate.PART_WORDS, ge=300, le=4000)


@router.post("/projects")
def create(body: NewProject) -> dict:
    if body.file_id is not None:
        epub, _ = reader_api.lookup(body.file_id)
    elif body.path:
        epub = Path(body.path).expanduser()
    else:
        raise HTTPException(400, "Choisissez un livre de la bibliothèque ou indiquez le chemin d'un fichier EPUB.")
    if epub.suffix.lower() != ".epub" or not epub.is_file():
        raise HTTPException(400, "Ce n'est pas un fichier EPUB lisible.")
    try:
        folder = translate.create_project(epub, body.name.strip(), body.words)
    except TranslateError as exc:
        raise fail(exc) from exc
    except Exception as exc:  # a damaged EPUB: the reason is shown as is
        raise HTTPException(400, f"EPUB illisible : {exc.__class__.__name__} {exc}") from exc
    book = translate.read_json(folder / "source.json")
    return {"name": body.name.strip(), "parts": len(book["parts"])}


@router.get("/projects/{name}")
def project(name: str) -> dict:
    book = project_or_404(name)
    variants = {}
    for v in translate.variants_of(name):
        data = translate.load_variant(name, v)
        variants[v] = {
            "model": data.get("model", v),
            "parts": {
                k: {
                    "issues": len(p["issues"]),
                    "usd": p["usd"],
                    "reused": p.get("reused", 0),
                    "validated": bool(p.get("validated")),
                    "missing": sum(1 for fr in p["paragraphs"] if not fr),  # paragraphs not translated yet
                }
                for k, p in data["parts"].items()
            },
        }
    return {
        "name": name,
        "title": book["title"],
        "author": book["author"],
        "parts": [
            {"id": p["id"], "title": p["title"], "words": p["words"], "section": p["section"]} for p in book["parts"]
        ],
        "variants": variants,
    }


class StructureChange(BaseModel):
    action: Literal["delete", "merge", "insert", "undo"]
    ids: list[int] = Field(default_factory=list)
    after: int = Field(default=0, ge=0)
    title: str = Field(default="", max_length=200)
    text: str = Field(default="", max_length=200_000)
    new_chapter: bool = False


@router.post("/projects/{name}/structure")
def change_structure(name: str, body: StructureChange) -> dict:
    project_or_404(name)
    with LOCK:
        if JOB["running"]:
            raise HTTPException(409, "Attendez la fin de la traduction avant de modifier la structure.")
        try:
            if body.action == "undo":
                return translation_structure.undo(name)
            return translation_structure.change(name, **body.model_dump())
        except TranslateError as exc:
            raise fail(exc) from exc
        except OSError as exc:
            raise HTTPException(400, f"Écriture impossible : {exc}") from exc


@router.get("/projects/{name}/part/{n}")
def part(name: str, n: int, variant: str | None = None) -> dict:
    book = project_or_404(name)
    if not 1 <= n <= len(book["parts"]):
        raise HTTPException(404, "Partie inconnue")
    source = book["parts"][n - 1]
    got = translate.load_variant(name, variant)["parts"].get(str(n)) if variant else None
    french = iter(got["paragraphs"]) if got else None
    rows = []
    for tag, text in source["blocks"]:
        fr = next(french) if french and tag != "hr" else None
        rows.append({"tag": tag, "en": text, "fr": translate.line_breaks(fr) if fr else None})
    return {
        "id": n,
        "title": source["title"],
        "words": source["words"],
        "total": len(book["parts"]),
        "rows": rows,
        "issues": got["issues"] if got else [],
        "flags": flags_of(got["issues"] if got else [], translate.sendable(source)),
        "origins": got.get("origins", {}) if got else {},
        "model_id": got.get("model_id", "") if got else "",
        "validated": bool(got and got.get("validated")),
        "usd": got["usd"] if got else 0,
        "reused": got.get("reused", 0) if got else 0,
    }


def flags_of(issues: list[str], source: list[str]) -> list[dict]:
    """Each point to check with its paragraph(s) and what to underline; an old point without its "§n" is placed by
    looking for its term in the original."""
    plains = [translate.plain(t).lower() for t in source]
    out = []
    for issue in issues:
        flag = translate.issue_marks(issue)
        if flag["paragraph"]:
            flag["paragraphs"] = [flag["paragraph"]]
        else:
            term = re.match(r"« (.+?) »", issue)
            flag["paragraphs"] = [i for i, t in enumerate(plains, 1) if term and term.group(1).lower() in t]
        out.append(flag)
    return out


ORIGINS = re.compile(r"(main|google|deepl|bing|ia:[\w./:-]+)")


class Correction(BaseModel):
    variant: str
    paragraph: int = Field(ge=1)
    text: str
    origin: str = "main"  # main (typed), google, deepl, bing (pasted from the site), ia:<model> (a proposal kept)


@router.put("/projects/{name}/part/{n}")
def correct(name: str, n: int, body: Correction) -> dict:
    """Replace one translated paragraph, or give one not translated yet (the part is then created, its other
    paragraphs left empty until they are translated). The paragraph is checked again; the points already
    acknowledged are not raised again. The translation memory then reuses the new text."""
    book = project_or_404(name)
    variant = variant_name(body.variant, body.variant)
    if not 1 <= n <= len(book["parts"]):
        raise HTTPException(404, "Partie inconnue")
    if not ORIGINS.fullmatch(body.origin):
        raise HTTPException(400, "Origine inconnue")
    source = translate.sendable(book["parts"][n - 1])
    if not 1 <= body.paragraph <= len(source):
        raise HTTPException(404, "Paragraphe inconnu")
    text = translate.balanced(translate.line_breaks(body.text))
    if not translate.plain(text):
        raise HTTPException(400, "Traduction vide")
    data = translate.load_variant(name, variant, model="web")
    got = data["parts"].get(str(n))
    if got is None:
        got = data["parts"][str(n)] = {
            "paragraphs": [""] * len(source),
            "issues": [],
            "input_tokens": 0,
            "output_tokens": 0,
            "usd": 0.0,
            "reused": 0,
            "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
    got["paragraphs"][body.paragraph - 1] = text
    got.setdefault("origins", {})[str(body.paragraph)] = body.origin
    glossary = translate.load_glossary(translate.default_glossary(name))
    got["issues"] = translate.recheck(source, got, body.paragraph, glossary)
    translate.write_json(translate.project_dir(name) / f"{variant}.json", data)
    return {"ok": True, "issues": got["issues"], "complete": translate.complete(got)}


class OneParagraph(BaseModel):
    variant: str
    model: str
    effort: str = "low"
    note: str = Field(default="", max_length=500)
    max_usd: float = Field(default=0, ge=0)


@router.post("/projects/{name}/part/{n}/paragraph/{k}/estimate")
def paragraph_estimate(name: str, n: int, k: int, body: OneParagraph) -> dict:
    """What sending this paragraph alone costs (Claude), or that it is free (a local model)."""
    project_or_404(name)
    try:
        e = translate.engine(body.model)
        cost = translate.estimate_paragraph(name, body.variant, n, k, body.model)
    except TranslateError as exc:
        raise fail(exc) from exc
    return {"local": e.local, "usd": round(cost.usd, 4), "ceiling": round(max(cost.usd * 2, 0.01), 2)}


@router.post("/projects/{name}/part/{n}/paragraph/{k}/retranslate")
def paragraph_retranslate(name: str, n: int, k: int, body: OneParagraph) -> dict:
    """Send this paragraph alone to the model again: the answer is a proposal, saved only once the user keeps it."""
    project_or_404(name)
    if body.effort not in EFFORTS:
        raise HTTPException(400, "Effort inconnu")
    try:
        e = translate.engine(body.model)
        if not e.local:
            if not settings.load_keys().get("anthropic"):
                raise HTTPException(412, "Aucune clé Anthropic : ajoutez-la dans Réglages, rubrique clés d'API.")
            cost = translate.estimate_paragraph(name, body.variant, n, k, body.model)
            if body.max_usd <= 0 or body.max_usd < cost.usd:
                raise HTTPException(409, f"Plafond absent ou sous l'estimation ({cost.usd:.3f} $).")
        elif not ollama.version():
            raise HTTPException(412, "Ollama ne répond pas : lancez l'application Ollama.")
        got = translate.translate_paragraph(name, body.variant, n, k, body.model, body.effort, body.note)
    except translate.Refused as exc:
        _, man, _ = paths()
        ai.log_usage(man, "translation", exc.spent)
        raise HTTPException(451, str(exc)) from exc  # 451: the page offers the models below
    except TranslateError as exc:
        raise fail(exc) from exc
    if not e.local:
        _, man, _ = paths()
        ai.log_usage(man, "translation", Spent(got["input_tokens"], got["output_tokens"], body.model))
    return got | {"flags": flags_of(got["issues"], [])}


class Said(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=20000)  # the model's turns carry a whole paragraph


class Chat(BaseModel):
    variant: str
    model: str
    effort: str = "low"
    messages: list[Said] = Field(min_length=1, max_length=40)
    max_usd: float = Field(default=0, ge=0)

    @field_validator("messages")
    @classmethod
    def reader_starts_and_ends(cls, said: list[Said]) -> list[Said]:
        if any(m.role != ("user" if i % 2 == 0 else "assistant") for i, m in enumerate(said)) or len(said) % 2 == 0:
            raise ValueError("La conversation commence et se termine par un message du lecteur, en alternance.")
        if any(len(m.content) > 4000 for m in said if m.role == "user"):
            raise ValueError("Message trop long (4 000 caractères au plus).")
        return said


def chat_messages(body: Chat) -> list[dict]:
    return [m.model_dump() for m in body.messages]


@router.post("/projects/{name}/part/{n}/paragraph/{k}/chat/estimate")
def chat_estimate(name: str, n: int, k: int, body: Chat) -> dict:
    """What the next answer in a conversation about this paragraph costs."""
    project_or_404(name)
    if translate.engine(body.model).local:
        raise HTTPException(400, "La discussion se fait avec un modèle Claude.")
    try:
        cost = translate.estimate_chat(name, body.variant, n, k, body.model, chat_messages(body))
    except TranslateError as exc:
        raise fail(exc) from exc
    return {"usd": round(cost.usd, 4), "ceiling": round(max(cost.usd * 2, 0.01), 2)}


@router.post("/projects/{name}/part/{n}/paragraph/{k}/chat")
def chat(name: str, n: int, k: int, body: Chat) -> dict:
    """The model's answer in a conversation about this paragraph: a reply, and perhaps a new translation and lines
    for the glossary or the style sheet. Nothing is saved: each proposal is applied only if the user wants it."""
    project_or_404(name)
    if body.effort not in EFFORTS:
        raise HTTPException(400, "Effort inconnu")
    if not settings.load_keys().get("anthropic"):
        raise HTTPException(412, "Aucune clé Anthropic : ajoutez-la dans Réglages, rubrique clés d'API.")
    _, man, _ = paths()
    try:
        if translate.engine(body.model).local:
            raise TranslateError("La discussion se fait avec un modèle Claude.")
        cost = translate.estimate_chat(name, body.variant, n, k, body.model, chat_messages(body))
        if body.max_usd <= 0 or body.max_usd < cost.usd:
            raise HTTPException(409, f"Plafond absent ou sous l'estimation ({cost.usd:.3f} $).")
        got = translate.chat_paragraph(name, body.variant, n, k, body.model, chat_messages(body), body.effort)
    except translate.Refused as exc:
        ai.log_usage(man, "translation", exc.spent)
        raise HTTPException(451, str(exc)) from exc
    except TranslateError as exc:
        raise fail(exc) from exc
    ai.log_usage(man, "translation", Spent(got["input_tokens"], got["output_tokens"], body.model))
    return got | {"flags": flags_of(got["issues"], [])}


class Term(BaseModel):
    en: str = Field(min_length=1, max_length=200)
    fr: str = Field(default="", max_length=200)  # empty: kept in English


@router.post("/projects/{name}/glossary/add")
def glossary_add(name: str, body: Term) -> dict:
    """One line added to the glossary this project uses (its own, else the shared one)."""
    project_or_404(name)
    try:
        path = translate.add_to_glossary(name, body.en, body.fr)
    except TranslateError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "shared": path.parent.name != name}


class Decision(BaseModel):
    line: str = Field(min_length=1, max_length=500)


@router.post("/projects/{name}/style/add")
def style_add(name: str, body: Decision) -> dict:
    """One decision added at the end of the style sheet this project uses (its own, else the shared one)."""
    project_or_404(name)
    try:
        path = translate.add_to_style(name, body.line)
    except TranslateError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "shared": path.parent.name != name}


class Acknowledgement(BaseModel):
    variant: str
    issue: str | None = None  # None: every point of the part


@router.post("/projects/{name}/part/{n}/acknowledge")
def acknowledge(name: str, n: int, body: Acknowledgement) -> dict:
    """Mark points to check as seen: they leave the list and are kept under "acknowledged" (until a new translation)."""
    project_or_404(name)
    data = translate.load_variant(name, body.variant)
    got = data["parts"].get(str(n))
    if not got:
        raise HTTPException(404, "Partie non traduite")
    if body.issue is None:
        done, got["issues"] = got["issues"], []
    elif body.issue in got["issues"]:
        got["issues"].remove(body.issue)
        done = [body.issue]
    else:
        raise HTTPException(404, "Point déjà acquitté ou inconnu")
    got["acknowledged"] = got.get("acknowledged", []) + done
    translate.write_json(translate.project_dir(name) / f"{body.variant}.json", data)
    return {"ok": True, "issues": got["issues"]}


class Find(BaseModel):
    variant: str = ""
    query: str = Field(min_length=1, max_length=500)
    side: Literal["fr", "en"] = "fr"  # a version, or the original (only searched)
    regex: bool = False
    case: bool = False
    word: bool = False
    accents: bool = False
    replacement: str | None = Field(default=None, max_length=2000)
    parts: list[int] | None = None  # None: the whole book

    def as_query(self) -> findreplace.Query:
        return findreplace.Query(self.query, self.regex, self.case, self.word, self.accents)


class Replace(Find):
    replacement: str = Field(max_length=2000)
    only: list[tuple[int, int, int]] | None = None  # (part, paragraph, start): these matches only
    skip: list[tuple[int, int, int]] = []  # all the matches but these


@router.post("/projects/{name}/search")
def search(name: str, body: Find) -> dict:
    project_or_404(name)
    variant = variant_name(body.variant, body.variant) if body.side == "fr" else ""
    try:
        return findreplace.search(
            name, variant, body.as_query(), body.side, body.replacement, set(body.parts) if body.parts else None
        )
    except TranslateError as exc:
        raise fail(exc) from exc


@router.post("/projects/{name}/replace")
def replace(name: str, body: Replace) -> dict:
    """Replace in a version (never in the original); the answer's `undo` is what /restore takes to put it back."""
    project_or_404(name)
    if body.side != "fr":
        raise HTTPException(400, "L'original n'est jamais modifié.")
    variant = variant_name(body.variant, body.variant)
    with LOCK:
        if JOB["running"] and JOB["name"] == name and JOB["variant"] == variant:
            raise HTTPException(409, "Cette version est en cours de traduction : attendez la fin.")
    only = {tuple(x) for x in body.only} if body.only is not None else None
    try:
        return findreplace.replace(
            name,
            variant,
            body.as_query(),
            body.replacement,
            only,
            {tuple(x) for x in body.skip},
            set(body.parts) if body.parts else None,
        )
    except findreplace.Stale as exc:
        raise HTTPException(409, str(exc)) from exc
    except TranslateError as exc:
        raise fail(exc) from exc


class Former(BaseModel):
    part: int
    paragraph: int
    text: str


class Restore(BaseModel):
    variant: str
    texts: list[Former]


@router.post("/projects/{name}/restore")
def restore(name: str, body: Restore) -> dict:
    project_or_404(name)
    variant = variant_name(body.variant, body.variant)
    return {"restored": findreplace.restore(name, variant, [t.model_dump() for t in body.texts])}


class Validation(BaseModel):
    variant: str
    validated: bool = True


@router.post("/projects/{name}/part/{n}/validate")
def validate(name: str, n: int, body: Validation) -> dict:
    """A validated part is kept as it is (never translated again) and comes first among the references."""
    project_or_404(name)
    data = translate.load_variant(name, body.variant)
    got = data["parts"].get(str(n))
    if not got:
        raise HTTPException(404, "Partie non traduite")
    got["validated"] = body.validated
    translate.write_json(translate.project_dir(name) / f"{body.variant}.json", data)
    return {"ok": True, "validated": body.validated}


class Plan(BaseModel):
    model: str
    variant: str | None = None
    parts: str | None = None
    effort: str = "low"
    redo: bool = False
    memory: bool = True


def planned(name: str, body: Plan) -> tuple[dict, list[int], list[int], Spent, dict, str]:
    try:
        translate.engine(body.model)
    except TranslateError as exc:
        raise HTTPException(400, "Modèle inconnu") from exc
    if body.effort not in EFFORTS:
        raise HTTPException(400, "Effort inconnu")
    book = project_or_404(name)
    variant = variant_name(body.model, body.variant)
    try:
        selection = translate.parse_parts(body.parts, len(book["parts"]))
    except TranslateError as exc:
        raise fail(exc) from exc
    glossary = translate.load_glossary(translate.default_glossary(name))
    done = translate.load_variant(name, variant)["parts"]
    todo = [
        n
        for n in selection
        if not translate.complete(done.get(str(n))) or (body.redo and not done[str(n)].get("validated"))
    ]
    memory = translate.build_memory(variant, exclude=name) if body.memory else {}
    total = Spent(model=body.model)
    for n in todo:
        own = {} if translate.complete(done.get(str(n))) else translate.kept(done.get(str(n)))
        total += translate.estimate_part(book["parts"][n - 1], body.model, glossary, memory, own)
    return book, selection, todo, total, memory, variant


@router.post("/projects/{name}/estimate")
def estimate(name: str, body: Plan) -> dict:
    _, _, todo, total, memory, variant = planned(name, body)
    local = translate.engine(body.model).local
    return {
        "variant": variant,
        "local": local,
        "minutes": round(translate.minutes(total)) if local else None,
        "todo": len(todo),
        "usd": round(total.usd, 3),
        "ceiling": round(total.usd * 2, 2),  # twice the estimate: the real cost stays well under it
        "input_tokens": total.input_tokens,
        "output_tokens": total.output_tokens,
        "memory": len(memory),
    }


class Run(Plan):
    max_usd: float = Field(ge=0)  # 0 for a local model, which costs nothing


@router.post("/projects/{name}/run")
def start(name: str, body: Run) -> dict:
    _, selection, todo, total, memory, variant = planned(name, body)
    local = translate.engine(body.model).local
    if local and not ollama.version():
        raise HTTPException(412, "Ollama ne répond pas : lancez l'application Ollama.")
    if not local and body.max_usd <= 0:
        raise HTTPException(422, "Un plafond en dollars est nécessaire.")
    if not local and not settings.load_keys().get("anthropic"):
        raise HTTPException(412, "Aucune clé Anthropic : ajoutez-la dans Réglages, rubrique clés d'API.")
    if not todo:
        raise HTTPException(409, "Toutes ces parties sont déjà traduites (cochez « refaire » pour les recommencer).")
    if body.max_usd < total.usd:
        raise HTTPException(409, f"Le plafond de {body.max_usd:.2f} $ est sous l'estimation ({total.usd:.2f} $).")

    def work() -> None:
        def log(line: str) -> None:
            with LOCK:
                JOB["log"] = [*JOB["log"][-199:], line]
                JOB["done"] = min(JOB["total"], JOB["done"] + (1 if line.startswith("Partie ") else 0))

        try:
            spent = translate.run(
                name,
                body.model,
                variant,
                [n for n in selection if n in todo],
                body.max_usd,
                body.redo,
                log=log,
                memory=memory,
                effort=body.effort,
                should_stop=lambda: JOB["stop"],
                on_cost=lambda usd: JOB.update(usd=round(usd, 4)),
                on_refused=lambda n: JOB.update(refused=[*JOB["refused"], n]),
            )
            if not local:
                _, man, _ = paths()
                ai.log_usage(
                    man, "translation", spent
                )  # Spent has the same fields as ai.Cost, at the model's own prices
        except TranslateError as exc:
            JOB["error"] = str(exc)
        except Exception as exc:  # noqa: BLE001 - whatever happens, the page must see the end of the job
            JOB["error"] = f"{exc.__class__.__name__} : {exc}"
        finally:
            JOB["running"] = False

    with LOCK:
        if JOB["running"]:
            raise HTTPException(409, "Une traduction est déjà en cours.")
        JOB.update(
            copy.deepcopy(FRESH_JOB),
            running=True,
            name=name,
            variant=variant,
            model=body.model,
            total=len(todo),
            max_usd=body.max_usd,
            began=time.time(),
        )
    threading.Thread(target=work, daemon=True).start()
    return {"started": len(todo)}


@router.get("/job")
def job() -> dict:
    with LOCK:
        return {k: v for k, v in JOB.items() if k != "stop"} | {"stopping": JOB["stop"]}


@router.post("/job/stop")
def stop() -> dict:
    JOB["stop"] = True
    return {"ok": True}


class Export(BaseModel):
    variant: str
    layout: str = "fr"
    title: str | None = None
    only_translated: bool = False
    folder: str | None = None


@router.post("/projects/{name}/export")
def export(name: str, body: Export) -> dict:
    project_or_404(name)
    if body.layout not in LAYOUTS:
        raise HTTPException(400, "Présentation inconnue")
    folder = Path(body.folder).expanduser() if body.folder else translate.project_dir(name) / "export"
    return write_epub(name, body, folder)


def write_epub(name: str, body: "Export", folder: Path) -> dict:
    """The EPUB of a version, with the metadata of the original found in the library (series, year, subjects)."""
    book = project_or_404(name)
    suffix = "" if body.layout == "fr" else "-bilingue"
    out = folder / f"{name}-{body.variant}{suffix}.epub"
    original = translation_shelf.original_of(book)
    try:
        info = translate.export(
            name, body.variant, out, LAYOUTS[body.layout], body.title or None, body.only_translated, original
        )
    except TranslateError as exc:
        raise fail(exc) from exc
    except OSError as exc:
        raise HTTPException(400, f"Écriture impossible : {exc}") from exc
    return info | {"original": bool(original), "series": (original or {}).get("series")}


@router.post("/projects/{name}/library")
def to_library(name: str, body: Export) -> dict:
    """Export the version, then put it in the library next to its original (again: the same file is replaced)."""
    book = project_or_404(name)
    if body.layout not in LAYOUTS:
        raise HTTPException(400, "Présentation inconnue")
    project = translate.project_dir(name)
    info = write_epub(name, body, project / "export")
    placed = translation_shelf.shelve(
        Path(info["path"]),
        info["title"],
        book,
        translation_shelf.original_of(book),
        project,
        f"{body.variant}/{body.layout}",
    )
    return info | placed


@router.get("/projects/{name}/library")
def in_library(name: str) -> dict:
    """Where each version was put in the library ("<version>/<layout>": path, work)."""
    project_or_404(name)
    return translation_shelf.records(translate.project_dir(name))


@router.get("/glossary")
def glossary_get(name: str | None = None) -> dict:
    path = translate.default_glossary(name) if name else translate.data_dir() / "traductions" / "glossary.toml"
    return {
        "path": str(path),
        "own": bool(name) and path.parent.name == name,
        "text": path.read_text(encoding="utf-8") if path.exists() else GLOSSARY_EXAMPLE,
    }


class GlossaryText(BaseModel):
    text: str
    name: str | None = None  # a project's own glossary; none = the glossary shared by all projects


@router.put("/glossary")
def glossary_put(body: GlossaryText) -> dict:
    try:
        tomllib.loads(body.text)
    except tomllib.TOMLDecodeError as exc:
        raise HTTPException(400, f"Glossaire invalide : {exc}") from exc
    path = (
        translate.project_dir(body.name) / "glossary.toml"
        if body.name
        else translate.data_dir() / "traductions" / "glossary.toml"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body.text, encoding="utf-8")
    return {"ok": True}


@router.get("/style")
def style_get(name: str | None = None) -> dict:
    path = translate.default_style(name) if name else translate.data_dir() / "traductions" / "style.md"
    return {
        "path": str(path),
        "own": bool(name) and path.parent.name == name,
        "text": path.read_text(encoding="utf-8") if path.exists() else translate.STYLE_DEFAULT,
    }


@router.put("/style")
def style_put(body: GlossaryText) -> dict:
    path = (
        translate.project_dir(body.name) / "style.md"
        if body.name
        else translate.data_dir() / "traductions" / "style.md"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body.text, encoding="utf-8")
    return {"ok": True, "decisions": len(translate.load_style(path))}


GLOSSARY_EXAMPLE = """# Termes spéciaux : ce que le traducteur doit respecter.
keep = []          # noms laissés tels quels, par exemple ["Canterbury"]

[terms]            # anglais = "français imposé"
# "Earther" = "Terrien"

"""
