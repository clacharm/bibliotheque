"""AI suggestions for many books at once: clean titles and authors, find series, file books in the right category.

Text only (no image), twenty books per request. The answers are stored as suggestions in manifest.db and applied
only when the user accepts them on the review page.
"""

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from biblio import ai
from biblio.build_db import is_unknown
from biblio.series import number as volume_number

BATCH = 20
SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_suggestions (
    sha1 TEXT NOT NULL, feature TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'proposed',
    created_at TEXT DEFAULT (datetime('now')), PRIMARY KEY (sha1, feature)
);
"""
CEILING = 1.5  # the run stops when it has cost this many times the amount the user confirmed


def _item_schema(extra: dict, required: list[str]) -> dict:
    props = {"id": {"type": "integer"}, **extra}
    return {
        "type": "object",
        "properties": {"items": {"type": "array", "items": {
            "type": "object", "properties": props, "required": ["id", *required], "additionalProperties": False}}},
        "required": ["items"],
        "additionalProperties": False,
    }  # fmt: skip


_S = {"type": "string"}
_B = {"type": "boolean"}

COMMON = (
    "Tu aides à ranger une bibliothèque numérique, surtout francophone. Chaque livre est décrit par le nom de son "
    "fichier, son dossier et ce qui est enregistré aujourd'hui (souvent faux ou incomplet). "
    "N'invente jamais : si l'information n'est pas dans ce qui t'est fourni, laisse la chaîne vide. "
    "Réponds pour chaque livre, avec son identifiant. "
)


@dataclass
class Feature:
    name: str
    system: str
    schema: dict
    out_tokens: int  # expected answer tokens per book


FEATURES: dict[str, Feature] = {
    "names": Feature(
        "names",
        COMMON + "Donne le titre propre (sans l'auteur, sans numéro de tome, sans tirets de séparation), l'auteur "
        "(prénom puis nom ; plusieurs auteurs séparés par « ; »), la série et le numéro de tome si le nom les contient. "
        "Mets sure=false si tu hésites sur le titre ou l'auteur.",
        _item_schema({"title": _S, "author": _S, "series": _S, "volume": _S, "sure": _B},
                     ["title", "author", "series", "volume", "sure"]),
        100,
    ),
    "series": Feature(
        "series",
        COMMON + "Dis si le livre fait partie d'une série (cycle, saga, collection numérotée) et quel est son numéro de "
        "tome. Mets sure=false si tu hésites.",
        _item_schema({"series": _S, "volume": _S, "sure": _B}, ["series", "volume", "sure"]),
        60,
    ),
    "classify": Feature(
        "classify",
        COMMON + "Choisis la catégorie la plus juste dans la liste fournie, recopiée exactement ; chaîne vide si aucune "
        "ne convient. Mets sure=false si tu hésites.",
        _item_schema({"category": _S, "sure": _B}, ["category", "sure"]),
        45,
    ),
}  # fmt: skip


def pick(
    lib: sqlite3.Connection, man: sqlite3.Connection, feature: str, work_ids: list[int] | None, scope: str | None, limit: int
) -> list[dict]:
    """The books to send: the chosen ones, or every book that lacks what the feature finds (not already asked)."""
    base = """SELECT w.id, w.title, w.author, w.category, w.series, w.series_index, w.year, w.publisher, w.isbn, w.language,
              f.sha1, f.path
              FROM works w JOIN files f ON f.work_id = w.id"""
    if work_ids:
        marks = ",".join("?" * len(work_ids))
        rows = lib.execute(f"{base} WHERE w.id IN ({marks}) GROUP BY w.id ORDER BY w.id", work_ids).fetchall()
        return [dict(r) for r in rows][:limit]
    wanted = {
        "unknown_authors": "w.author IS NULL OR w.author_key = 'inconnu'",
        "unsorted": "w.category = '_A-classer' OR w.category = 'Romans/_Genre-a-definir'",
        "no_series": "w.series IS NULL",
    }.get(scope or "")
    if wanted is None:
        return []
    done = {r[0] for r in man.execute("SELECT sha1 FROM ai_suggestions WHERE feature = ?", (feature,))}
    rows = lib.execute(f"{base} WHERE ({wanted}) GROUP BY w.id ORDER BY w.id")
    out = []
    for r in rows:
        if r["sha1"] not in done:
            out.append(dict(r))
            if len(out) >= limit:
                break
    return out


def describe(book: dict, root: Path | None) -> str:
    path = Path(book["path"])
    folder = path.parent
    try:
        folder = folder.relative_to(root) if root else folder
    except ValueError:
        pass
    parts = list(folder.parts)[-3:]
    return (
        f"{book['id']} | fichier : {path.stem} | dossier : {'/'.join(parts)} | titre enregistré : {book['title']} | "
        f"auteur enregistré : {'(aucun)' if is_unknown(book['author']) else book['author']}"
    )


def batches(books: list[dict]) -> list[list[dict]]:
    return [books[i : i + BATCH] for i in range(0, len(books), BATCH)]


def system_for(feature: Feature, categories: list[str]) -> str:
    if feature.name == "classify":
        return feature.system + "\nCatégories possibles :\n" + "\n".join(categories)
    return feature.system


def estimate_run(feature: Feature, books: list[dict], root: Path | None, categories: list[str]) -> ai.Cost:
    cost = ai.Cost()
    system_chars = len(system_for(feature, categories))
    for group in batches(books):
        chars = system_chars + sum(len(describe(b, root)) for b in group)
        cost += ai.estimate(text_chars=chars, output_tokens=feature.out_tokens * len(group))
    return cost


def _clean(value: str) -> str:
    return " ".join((value or "").split())


def suggestion_for(feature: str, book: dict, answer: dict, categories: set[str]) -> dict | None:
    """What the AI proposes for this book, or None when it changes nothing or is not sure."""
    if not answer.get("sure"):
        return None
    current = {"title": book["title"], "author": book["author"], "category": book["category"],
               "series": book["series"], "series_index": book["series_index"]}  # fmt: skip
    if feature == "classify":
        category = _clean(answer.get("category", ""))
        if category not in categories or category == book["category"]:
            return None
        suggested = {"category": category}
    else:
        suggested = {}
        if feature == "names":
            for key in ("title", "author"):
                value = _clean(answer.get(key, ""))
                if value and value != (book[key] or ""):
                    suggested[key] = value
        series = _clean(answer.get("series", ""))
        volume = _clean(answer.get("volume", ""))
        if series and series != (book["series"] or ""):
            suggested["series"] = series
        number = volume_number(volume)
        if number is not None and series and number != book["series_index"]:
            suggested["series_index"] = number
    if not suggested:
        return None
    return {"current": current, "suggested": suggested, "name": Path(book["path"]).stem}


def run(
    key: str,
    manifest: Path,
    feature: Feature,
    books: list[dict],
    root: Path | None,
    categories: list[str],
    max_usd: float,
    on_progress: Callable[[int, int, ai.Cost], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> dict:
    """Send the books by batches, store the suggestions. Stops, keeping what is done, at CEILING times `max_usd`."""
    man = sqlite3.connect(manifest, timeout=60)
    man.executescript(SCHEMA)
    spent, stored, groups = ai.Cost(), 0, batches(books)
    allowed, system = set(categories), system_for(feature, categories)
    stopped = None
    try:
        for i, group in enumerate(groups, 1):
            if should_stop and should_stop():
                stopped = "Arrêté à votre demande : ce qui était déjà traité est conservé."
                break
            if spent.usd > max_usd * CEILING:
                stopped = "Plafond de coût atteint : la suite n'a pas été envoyée."
                break
            by_id = {b["id"]: b for b in group}
            content = [ai.text_block("Livres :\n" + "\n".join(describe(b, root) for b in group))]
            try:
                data, cost = ai.ask(key, system, content, feature.schema, max_tokens=max(800, feature.out_tokens * len(group) * 2))
            except ai.AIError as exc:
                stopped = str(exc)
                break
            spent += cost
            ai.log_usage(manifest, feature.name, cost)
            answered = set()
            for answer in data.get("items", []):
                book = by_id.get(answer.get("id"))
                if book is None:
                    continue
                answered.add(book["id"])
                if s := suggestion_for(feature.name, book, answer, allowed):
                    man.execute(
                        "INSERT OR REPLACE INTO ai_suggestions(sha1, feature, payload) VALUES (?, ?, ?)",
                        (book["sha1"], feature.name, json.dumps(s)),
                    )
                    stored += 1
                else:  # asked and nothing to change: not asked (and not paid) again by a whole-library run
                    man.execute(
                        "INSERT OR REPLACE INTO ai_suggestions(sha1, feature, payload, status) VALUES (?, ?, '{}', 'none')",
                        (book["sha1"], feature.name),
                    )
            man.commit()
            if on_progress:
                on_progress(i, len(groups), spent)
    finally:
        man.close()
    return {"books": len(books), "suggestions": stored, "cost": spent.as_dict(), "stopped": stopped}
