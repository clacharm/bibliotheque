"""Ask the AI whether a catalogue record found for a book really is that book.

The answer is kept with the proposal (enrichment.ids -> "ai") and shown on the Compléter page; the user decides.
"""

import json
import sqlite3
from pathlib import Path

from biblio import ai
from biblio.build_db import is_unknown

BATCH = 15
OUT_TOKENS = 70
VERDICTS = ("same", "edition", "different", "unsure")
SYSTEM = (
    "Tu aides à vérifier les fiches d'une bibliothèque numérique, surtout francophone. Pour chaque livre, on te donne ce "
    "que l'utilisateur possède (nom de fichier, titre et auteur enregistrés, souvent approximatifs) et une fiche trouvée "
    "dans un catalogue (Open Library, BnF, Google Books). Dis si la fiche décrit bien ce livre : "
    "same = la même œuvre, dans la même langue (l'éditeur ou l'année peuvent différer) ; "
    "edition = la même œuvre mais dans une autre langue, une adaptation ou une édition très différente "
    "(pièce de théâtre, bande dessinée, version abrégée, étude critique...) ; "
    "different = une autre œuvre ; unsure = tu ne peux pas trancher. "
    "Donne en une phrase courte (vingt mots au plus) la raison, en français. Ne devine pas : unsure vaut mieux qu'une erreur."
)
SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "integer"}, "verdict": {"type": "string", "enum": list(VERDICTS)}, "reason": {"type": "string"}},
        "required": ["id", "verdict", "reason"],
        "additionalProperties": False,
    }}},
    "required": ["items"],
    "additionalProperties": False,
}  # fmt: skip


def collect(lib: sqlite3.Connection, man: sqlite3.Connection, sha1s: list[str]) -> list[dict]:
    """The proposals to judge, each with the book it is about."""
    out = []
    for n, sha in enumerate(dict.fromkeys(sha1s), 1):
        e = man.execute(
            "SELECT title, authors, year, publisher FROM enrichment WHERE sha1 = ? AND status IN ('proposed', 'rejected')", (sha,)
        ).fetchone()
        w = lib.execute(
            "SELECT w.title, w.author, f.path FROM files f JOIN works w ON w.id = f.work_id WHERE f.sha1 = ?", (sha,)
        ).fetchone()
        if e and w:
            out.append({"id": n, "sha1": sha, "title": w[0], "author": w[1], "stem": Path(w[2]).stem,
                        "c_title": e[0], "c_authors": ", ".join(json.loads(e[1] or "[]")), "c_year": e[2], "c_publisher": e[3]})  # fmt: skip
    return out


def describe(i: dict) -> str:
    return (
        f"{i['id']} | mon fichier : {i['stem']} | mon titre : {i['title']} | "
        f"mon auteur : {'(aucun)' if is_unknown(i['author']) else i['author']} || "
        f"fiche : {i['c_title']} | auteurs : {i['c_authors'] or '(aucun)'} | année : {i['c_year'] or '?'} | éditeur : {i['c_publisher'] or '?'}"
    )


def batches(items: list[dict]) -> list[list[dict]]:
    return [items[i : i + BATCH] for i in range(0, len(items), BATCH)]


def estimate_run(items: list[dict]) -> ai.Cost:
    cost = ai.Cost()
    for group in batches(items):
        cost += ai.estimate(
            text_chars=len(SYSTEM) + sum(len(describe(i)) for i in group), output_tokens=OUT_TOKENS * len(group)
        )
    return cost


def judge(key: str, manifest: Path, items: list[dict]) -> dict:
    """Judge every proposal; the verdicts are written into the proposals. Returns the verdicts and the real cost."""
    spent, verdicts = ai.Cost(), {}
    for group in batches(items):
        by_id = {i["id"]: i for i in group}
        content = [ai.text_block("Livres :\n" + "\n".join(describe(i) for i in group))]
        data, cost = ai.ask(key, SYSTEM, content, SCHEMA, max_tokens=max(600, OUT_TOKENS * len(group) * 2))
        spent += cost
        ai.log_usage(manifest, "judge", cost)
        for answer in data.get("items", []):
            item = by_id.get(answer.get("id"))
            if item and answer.get("verdict") in VERDICTS:
                verdicts[item["sha1"]] = {"verdict": answer["verdict"], "reason": " ".join(answer.get("reason", "").split())}
    man = sqlite3.connect(manifest, timeout=60)
    try:
        for sha, v in verdicts.items():
            row = man.execute("SELECT ids FROM enrichment WHERE sha1 = ?", (sha,)).fetchone()
            ids = json.loads(row[0] or "{}") if row else {}
            ids["ai"] = v
            man.execute("UPDATE enrichment SET ids = ? WHERE sha1 = ?", (json.dumps(ids), sha))
        man.commit()
    finally:
        man.close()
    return {"verdicts": verdicts, "cost": spent}
