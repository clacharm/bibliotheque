"""Reorganize translation parts together with every version; keep a reversible snapshot."""

import copy
import re
import uuid
from datetime import datetime

from biblio import translate
from biblio.translate import TranslateError


def documents(name: str) -> dict:
    return {
        key: translate.read_json(translate.project_dir(name) / f"{key}.json")
        for key in ["source", *translate.variants_of(name)]
    }


def save(name: str, before: dict, after: dict) -> dict:
    folder = translate.project_dir(name)
    history = folder / "structure-history"
    history.mkdir(exist_ok=True)
    token = uuid.uuid4().hex
    snapshot = history / f"{token}.json"
    translate.write_json(snapshot, before)
    try:
        for key, value in after.items():
            translate.write_json(folder / f"{key}.json", value)
        translate.write_json(history / "latest.json", {"snapshot": token})
    except OSError:
        for key, value in before.items():
            translate.write_json(folder / f"{key}.json", value)
        raise
    return {"parts": len(after["source"]["parts"]), "backup": str(snapshot)}


def undo(name: str) -> dict:
    history = translate.project_dir(name) / "structure-history"
    if not (history / "latest.json").is_file():
        raise TranslateError("Aucune modification de structure à annuler.")
    token = translate.read_json(history / "latest.json")["snapshot"]
    before = documents(name)
    after = translate.read_json(history / f"{token}.json")
    if set(before) != set(after):
        raise TranslateError(
            "Des versions ont été ajoutées depuis : restaurez la sauvegarde avant de changer la structure."
        )
    return save(name, before, after)


def merged_translation(parts: list[dict], version: dict) -> dict | None:
    translations = [version["parts"].get(str(p["id"])) for p in parts]
    if not any(translations):
        return None
    result = copy.deepcopy(next(t for t in translations if t))
    result.update(paragraphs=[], issues=[], acknowledged=[], origins={})
    offset = 0
    for part, got in zip(parts, translations, strict=True):
        count = len(translate.sendable(part))
        got = got or {}
        paragraphs = got.get("paragraphs", [])
        if len(paragraphs) > count:
            raise TranslateError("Une traduction contient plus de paragraphes que sa source : regroupement refusé.")
        result["paragraphs"].extend(paragraphs + [""] * (count - len(paragraphs)))
        for field in ("issues", "acknowledged"):
            result[field].extend(
                re.sub(r"^§(\d+)", lambda m, shift=offset: f"§{int(m[1]) + shift}", issue)
                for issue in got.get(field, [])
            )
        result["origins"].update({str(int(k) + offset): value for k, value in got.get("origins", {}).items()})
        offset += count
    for field in ("usd", "input_tokens", "output_tokens", "reused"):
        result[field] = sum((got or {}).get(field, 0) for got in translations)
    result["validated"] = all(got and got.get("validated") for got in translations)
    result["at"] = datetime.now().isoformat(timespec="seconds")
    return result


def change(
    name: str,
    action: str,
    ids: list[int],
    *,
    after: int = 0,
    title: str = "",
    text: str = "",
    new_chapter: bool = False,
) -> dict:
    before = documents(name)
    updated = copy.deepcopy(before)
    book = updated["source"]
    parts = book["parts"]
    selected = sorted(set(ids))
    if action in ("delete", "merge"):
        if not selected or any(n < 1 or n > len(parts) for n in selected):
            raise TranslateError("Sélectionnez des parties existantes.")
        if action == "delete" and len(selected) == len(parts):
            raise TranslateError("Conservez au moins une partie dans le projet.")
        if action == "merge":
            if len(selected) < 2 or selected != list(range(selected[0], selected[-1] + 1)):
                raise TranslateError("Choisissez au moins deux parties consécutives à regrouper.")
            group = [parts[n - 1] for n in selected]
            if len({p["section"] for p in group}) != 1:
                raise TranslateError("Regroupez des parties du même chapitre pour conserver le sommaire.")
            merged = copy.deepcopy(group[0])
            merged["blocks"] = [block for part in group for block in part["blocks"]]
            merged["words"] = sum(p["words"] for p in group)
            if title.strip():
                merged["title"] = title.strip()
            for key, version in updated.items():
                if key != "source":
                    got = merged_translation(group, version)
                    if got is not None:
                        version["parts"][str(selected[0])] = got
            parts[selected[0] - 1] = merged
            selected = selected[1:]
        parts = [p for p in parts if p["id"] not in selected]
    elif action == "insert":
        if not 0 <= after <= len(parts):
            raise TranslateError("Position d'insertion inconnue.")
        blocks = [
            ["p", translate.epub_text(paragraph.strip())]
            for paragraph in re.split(r"\n\s*\n", text.strip())
            if paragraph.strip()
        ]
        if not blocks:
            raise TranslateError("Saisissez le texte original de la nouvelle partie.")
        section = f"added-{uuid.uuid4().hex}.xhtml" if new_chapter else parts[max(0, after - 1)]["section"]
        part = {
            "id": 0,
            "title": title.strip() or "Nouvelle partie",
            "section": section,
            "blocks": blocks,
            "words": sum(translate.words_of(t) for _, t in blocks),
        }
        if new_chapter and title.strip():
            part["blocks"].insert(0, ["h1", translate.epub_text(title.strip())])
            part["words"] += translate.words_of(title)
        parts.insert(after, part)
    else:
        raise TranslateError("Modification de structure inconnue.")
    for key, version in updated.items():
        if key != "source":
            version["parts"] = {
                str(n): version["parts"][str(part["id"])]
                for n, part in enumerate(parts, 1)
                if str(part["id"]) in version["parts"]
            }
    for n, part in enumerate(parts, 1):
        part["id"] = n
    book["parts"] = parts
    result = save(name, before, updated)
    return result | {"part": min(after + 1 if action == "insert" else (min(ids) if ids else 1), len(parts))}
