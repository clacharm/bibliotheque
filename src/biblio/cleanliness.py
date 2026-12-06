"""How clean an EPUB is, as a score out of 100 and an estimate of the work needed to tidy it (no AI, nothing written).

The text defects are counted with the very cleaners of the workshop (epubwork), so "what the score finds" is
"what the workshop's automatic clean would fix". Style sheets, structure and broken markup are looked at on top.
Each defect costs points, capped so that no single one sinks a book alone.
"""

import re
import zipfile
from pathlib import Path

from biblio import epubwork

MAX_BYTES = 200_000_000
P_TAG = re.compile(r"<p\b", re.IGNORECASE)
HEADING = re.compile(r"<h[1-6]\b", re.IGNORECASE)
TEXT_TAGS = re.compile(r"<[^>]+>")
CLASS_ATTR = re.compile(r'\bclass="([^"]+)"')
MOJIBAKE = re.compile(r"Ã[\u0080-¿©¨ª§´»]|â€[™œ“\u009d\u0099]|�")
# (id of the workshop cleaner, label shown, share of paragraphs at which the cap is reached, cap in points, kind)
TEXT_RULES = (
    ("join_broken_paragraphs", "Phrases coupées en plusieurs paragraphes", 0.30, 35, "auto"),
    ("join_hyphenated", "Mots coupés par un tiret en fin de ligne", 0.05, 8, "auto"),
    ("empty_paragraphs", "Paragraphes vides", 0.10, 8, "auto"),
    ("repeated_br", "Sauts de ligne multiples (<br>)", 0.10, 8, "auto"),
    ("page_numbers", "Numéros de page isolés dans le texte", 0.02, 5, "auto"),
    ("invisible_chars", "Césures et caractères invisibles", 0.05, 4, "auto"),
    ("style_attributes", "Mise en forme collée dans chaque balise (style=…)", 0.50, 12, "auto"),
    ("font_tags", "Anciennes balises <font>", 0.10, 5, "auto"),
    ("empty_spans", "Balises <span> vides", 0.20, 3, "auto"),
    ("double_spaces", "Espaces multiples", 0.30, 3, "auto"),
    ("edge_spaces", "Espaces en début ou fin de paragraphe", 0.50, 3, "auto"),
    ("space_before_comma", "Espace avant une virgule ou un point", 0.05, 3, "auto"),
    ("apostrophes", "Apostrophes droites au lieu de typographiques", 0.50, 3, "auto"),
    ("ellipsis", "Points de suspension écrits « ... »", 0.10, 2, "auto"),
    ("nbsp_french", "Espaces insécables manquantes (; : ! ? « »)", 0.50, 3, "auto"),
)


def count_in_css(sheets: list[str]) -> dict[str, int]:
    css = "\n".join(sheets)
    return {
        "font_family": len(re.findall(r"font-family\s*:", css, re.IGNORECASE)),
        "absolute_size": len(re.findall(r"font-size\s*:\s*[\d.]+\s*(?:px|pt)", css, re.IGNORECASE)),
        "important": len(re.findall(r"!\s*important", css, re.IGNORECASE)),
        "fixed_box": len(re.findall(r"(?<![-\w])(?:width|height)\s*:\s*[\d.]+\s*(?:px|pt)", css, re.IGNORECASE)),
        "positioned": len(re.findall(r"position\s*:\s*(?:absolute|fixed)", css, re.IGNORECASE)),
        "rules": css.count("{"),
    }


def points(count: int, base: int, full_at: float, cap: int) -> float:
    """Points lost: proportional to the share of paragraphs concerned, up to `cap` at `full_at`."""
    if not count or not base:
        return 0.0
    return min(float(cap), cap * (count / base) / full_at)


def issue(id_: str, label: str, count: int, lost: float, kind: str, detail: str = "") -> dict:
    return {"id": id_, "label": label, "count": count, "points": round(lost, 1), "kind": kind, "detail": detail}


def verdict(score: float, auto: float, manual: float, broken: int) -> tuple[str, str]:
    if broken:
        return (
            "à réparer",
            "Du XML cassé : certains lecteurs refuseront d'ouvrir ce livre. Réparer d'abord (Atelier), ou prendre une autre copie.",
        )
    if score >= 90:
        return "propre", "Propre : rien à faire."
    if manual <= 5:
        return "nettoyage auto", "Le nettoyage automatique de l'Atelier devrait suffire (quelques minutes)."
    if score >= 40 and manual <= 15:
        return (
            "retouches",
            "Nettoyage automatique, puis des retouches à la main (feuille de style, titres…) : à faire si c'est un livre qui compte.",
        )
    return "très abîmé", "Très abîmé : cherchez une autre copie avant d'y passer du temps."


def analyse(path: Path) -> dict:
    if path.stat().st_size > MAX_BYTES:
        return {"error": "fichier trop gros pour l'analyse"}
    return analyse_files(epubwork.load(path))


def xml_locations(errors: dict[str, str], files: epubwork.Files) -> list[dict]:
    found = []
    for name, message in errors.items():
        at = re.search(r"line (\d+), column (\d+)", message)
        line, column = (int(at[1]), int(at[2])) if at else (1, 0)
        lines = (epubwork.decode(files[name]) or "").splitlines()
        text = lines[line - 1] if line <= len(lines) else ""
        found.append(
            {
                "file": name,
                "line": line,
                "column": column,
                "message": message,
                "snippet": text[max(0, column - 70) : column + 90],
            }
        )
    return found


def analyse_files(files: epubwork.Files) -> dict:
    chapters = epubwork.spine(files)
    pages = {n: epubwork.decode(files[n]) or "" for n in chapters if n in files}
    paragraphs = sum(len(P_TAG.findall(raw)) for raw in pages.values())
    words = sum(len(TEXT_TAGS.sub(" ", raw).split()) for raw in pages.values())
    base = max(paragraphs, 1)
    _, counts = epubwork.clean(files, [r[0] for r in TEXT_RULES], only=None)

    issues = []
    for cid, label, full_at, cap, kind in TEXT_RULES:
        n = counts.get(cid, 0)
        lost = points(n, base, full_at, cap)
        if lost >= 0.5:
            issues.append(issue(cid, label, n, lost, kind))

    sheets = [epubwork.decode(d) or "" for n, d in files.items() if n.lower().endswith(".css")]
    css = count_in_css(sheets)
    css_lost = (
        min(4, css["font_family"] * 0.4)
        + min(4, css["absolute_size"] * 0.4)
        + min(4, css["important"] * 0.2)
        + min(3, css["fixed_box"] * 0.3)
        + min(4, css["positioned"] * 1.0)
    )
    if css_lost >= 0.5:
        found = [
            f"{css[k]} {label}"
            for k, label in (
                ("font_family", "polices imposées"),
                ("absolute_size", "tailles en px/pt"),
                ("important", "!important"),
                ("fixed_box", "largeurs ou hauteurs fixes"),
                ("positioned", "positions absolues"),
            )
            if css[k]
        ]
        issues.append(
            issue(
                "css",
                "Feuille de style qui impose sa mise en forme",
                sum(css[k] for k in ("font_family", "absolute_size", "important", "fixed_box", "positioned")),
                css_lost,
                "manual",
                ", ".join(found),
            )
        )

    classes = {c for raw in pages.values() for m in CLASS_ATTR.findall(raw) for c in m.split()}
    if len(classes) > 120:
        issues.append(
            issue(
                "classes",
                "Des centaines de classes de style (conversion automatique)",
                len(classes),
                min(6.0, (len(classes) - 120) / 60),
                "manual",
            )
        )

    bad = epubwork.malformed({n: files[n] for n in chapters if n in files})
    entities = {
        n: m for n, m in bad.items() if "undefined entity" in m
    }  # &nbsp; written the HTML way: most readers cope
    broken = {n: m for n, m in bad.items() if n not in entities}
    if broken:
        issues.append(
            issue(
                "xml",
                "Pages dont le XML est cassé",
                len(broken),
                min(25.0, 8.0 * len(broken)),
                "manual",
                next(iter(broken.values())),
            )
        )
    if entities:
        issues.append(
            issue(
                "entities",
                "Entités HTML (&nbsp;…) non valides en XML",
                len(entities),
                min(6.0, 0.3 * len(entities)),
                "manual",
                next(iter(entities.values())),
            )
        )
    for item in issues:
        if item["id"] in ("xml", "entities"):
            item["locations"] = xml_locations(broken if item["id"] == "xml" else entities, files)

    garbled = sum(len(MOJIBAKE.findall(raw)) for raw in pages.values())
    if garbled:
        issues.append(
            issue(
                "mojibake",
                "Caractères abîmés (mauvais encodage)",
                garbled,
                min(20.0, 20.0 * garbled / max(words / 200, 1)),
                "manual",
            )
        )

    headings = sum(len(HEADING.findall(raw)) for raw in pages.values())
    if words > 20000 and not headings:
        issues.append(issue("headings", "Aucun titre de chapitre balisé (h1…h6)", 0, 3.0, "manual"))
    tiny = sum(1 for n in pages if len(files[n]) < 1000)
    if len(pages) > 100 and tiny > len(pages) / 2:
        issues.append(issue("tiny", "Un fichier par page ou par paragraphe", tiny, 5.0, "manual"))
    if words > 50000 and len(pages) < 3:
        issues.append(issue("huge", "Tout le texte dans un seul fichier", len(pages), 4.0, "manual"))

    auto = sum(i["points"] for i in issues if i["kind"] == "auto")
    manual = sum(i["points"] for i in issues if i["kind"] == "manual")
    score = max(0, round(100 - auto - manual))
    grade, advice = verdict(score, auto, manual, len(broken))
    issues.sort(key=lambda i: -i["points"])
    return {
        "score": score,
        "grade": grade,
        "advice": advice,
        "auto_share": round(auto / (auto + manual), 2) if auto + manual else 1.0,
        "issues": issues,
        "stats": {"paragraphs": paragraphs, "words": words, "sections": len(pages), "classes": len(classes), **css},
    }


def analyse_safe(path: Path) -> dict:
    try:
        return analyse(path)
    except (OSError, zipfile.BadZipFile, KeyError, epubwork.WorkError) as exc:
        return {"error": f"illisible ({exc.__class__.__name__})"}
