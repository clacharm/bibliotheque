"""An opinion of the AI on books the user thinks are duplicates: same book or not, what to keep.

It sees titles, authors, series, years, publishers, formats, sizes and file names. On request it also gets a quick
reading of each EPUB and PDF (pages, chapters, how the text starts and ends, see bookprofile) to say why two copies
differ; it never receives a whole book. The advice fills the merge form, which the user still checks and confirms.
"""

from pathlib import Path

from biblio import ai, bookprofile

OUT_TOKENS = 400
OUT_TOKENS_READ = 700
MAX_READ = 8  # files read for one opinion
MAX_WORKS = 8
MAX_FILES = 30
SYSTEM = (
    "Tu aides à fusionner des doublons dans une bibliothèque numérique, surtout francophone. On te donne plusieurs "
    "fiches que l'utilisateur pense être le même livre, avec leurs fichiers. Dis : "
    "same = c'est bien la même œuvre dans la même langue ; editions = la même œuvre mais en plusieurs langues, "
    "adaptations ou éditions très différentes ; different = ce sont des livres différents. "
    "Explique en une ou deux phrases courtes, en français. Propose le meilleur titre (sans l'auteur ni numéro de tome "
    "dans le titre) et l'auteur (prénom puis nom, plusieurs auteurs séparés par « ; ») d'après les fiches : chaîne vide "
    "si tu ne sais pas. Choisis les fichiers à garder parmi les identifiants donnés, un seul par format : prends "
    "plutôt le plus gros fichier d'un format (souvent le plus complet) et évite un fichier dont le nom semble être un "
    "extrait, un résumé ou un chapitre isolé. N'invente rien. Quand une lecture rapide des fichiers est donnée "
    "(nombre de pages ou de mots, table des matières, début et fin du texte), compare-la d'un fichier à l'autre et "
    "explique dans « differences » pourquoi ils diffèrent (recueil complet ou partiel, version abrégée, texte en plus "
    "ou en moins, traduction ou langue, notes, mise en page, simple copie), en trois phrases courtes au plus, avec les "
    "chiffres. Sans lecture ou sans différence notable : chaîne vide."
)
SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["same", "editions", "different"]},
        "reason": {"type": "string"},
        "title": {"type": "string"},
        "author": {"type": "string"},
        "keep_files": {"type": "array", "items": {"type": "integer"}},
        "differences": {"type": "string"},
    },
    "required": ["verdict", "reason", "title", "author", "keep_files", "differences"],
    "additionalProperties": False,
}


def read_files(works: list[dict]) -> dict[int, dict]:
    """Quick reading of the EPUB and PDF files of these works (the first MAX_READ), by file id."""
    wanted = [f for w in works[:MAX_WORKS] for f in w["files"][:MAX_FILES] if f["ext"] in (".epub", ".pdf")][:MAX_READ]
    return {f["id"]: bookprofile.profile(f["path"]) for f in wanted}


def describe(works: list[dict], profiles: dict[int, dict] | None = None) -> str:
    lines = []
    for w in works[:MAX_WORKS]:
        meta = ", ".join(str(x) for x in (w.get("author"), w.get("year"), w.get("publisher"), w.get("language")) if x)
        series = f" — série {w['series']} n° {w['series_index']}" if w.get("series") else ""
        lines.append(f"Fiche {w['id']} : « {w['title']} »{series} ({meta or 'pas d’autres infos'}), catégorie {w['category']}")
        for f in w["files"][:MAX_FILES]:
            part = f", {f['part']}" if f.get("part") else ""
            lines.append(f"  fichier {f['id']} : {f['ext']}{part}, {f['size'] / 1e6:.1f} Mo, {Path(f['path']).name}")
            if profiles and f["id"] in profiles:
                lines.append(f"    lecture : {bookprofile.summary(profiles[f['id']])}")
    return "\n".join(lines)


def estimate_run(works: list[dict], profiles: dict[int, dict] | None = None) -> ai.Cost:
    out = OUT_TOKENS_READ if profiles else OUT_TOKENS
    return ai.estimate(text_chars=len(SYSTEM) + len(describe(works, profiles)), output_tokens=out)


def advise(key: str, manifest: Path, works: list[dict], profiles: dict[int, dict] | None = None) -> tuple[dict, ai.Cost]:
    data, cost = ai.ask(key, SYSTEM, [ai.text_block(describe(works, profiles))], SCHEMA, max_tokens=900)
    known = {f["id"] for w in works for f in w["files"]}
    data["keep_files"] = [i for i in dict.fromkeys(data.get("keep_files", [])) if i in known]  # no id outside the books
    ai.log_usage(manifest, "duplicates", cost)
    return data, cost
