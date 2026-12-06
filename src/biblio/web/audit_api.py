"""Two housekeeping checks, both read-only until the user clicks an action:

library -> run the file diagnosis (see biblio.diagnose) over every EPUB, comic and PDF of the library and list the
           ones that are broken, empty, cut or fake. Nothing is moved. Results are cached (size + date) so that a
           stopped or repeated run only looks at what changed.
legacy  -> the originals parked by older versions in `<inbox>_traites/importes`: each is looked up by its hash among
           the library's files, the origins of the imports and the files hidden as duplicates. Those found are safe to
           send to the Mac's trash; the others can be put back in the inbox to be analysed again.
The `poubelle` folder is never touched.
"""

import json
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from biblio.diagnose import diagnose
from biblio.web import enrich_api
from biblio.web.classify_api import library_rw, paths
from biblio.web.import_api import inbox_dir, processed_dir, sha1_of, to_trash

router = APIRouter(prefix="/api/audit")

CHECKED_EXTENSIONS = (".epub", ".cbz", ".cbr", ".pdf")
LOCK = threading.Lock()
FRESH = {"kind": "", "running": False, "stop": False, "done": 0, "total": 0, "current": "", "started": 0.0,
         "elapsed": 0.0, "error": "", "found": 0, "missing": 0, "skipped": 0, "report": ""}  # fmt: skip
STATE: dict = dict(FRESH)
RESULTS: dict[str, list] = {"library": [], "legacy_safe": [], "legacy_unknown": []}


def data_dir() -> Path:
    return paths()[1].parent


def read_cache() -> dict:
    try:
        return json.loads((data_dir() / "audit-cache.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_cache(cache: dict) -> None:
    tmp = data_dir() / "audit-cache.json.tmp"
    tmp.write_text(json.dumps(cache), encoding="utf-8")
    tmp.replace(data_dir() / "audit-cache.json")


def begin(kind: str, work) -> None:
    with LOCK:
        if STATE["running"]:
            raise HTTPException(409, "Une vérification est déjà en cours")
        STATE.update(dict(FRESH) | {"kind": kind, "running": True, "started": time.monotonic()})
    threading.Thread(target=work, daemon=True).start()


def finish(report: str = "") -> None:
    STATE.update(running=False, stop=False, current="", elapsed=time.monotonic() - STATE["started"], report=report)


def write_report(name: str, lines: list[str]) -> str:
    folder = processed_dir(inbox_dir(), "rapports")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"verification-{datetime.now():%Y%m%d-%H%M%S}-{name}.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return str(path)


# ------------------------------------------------------------------------------------------ library
class LibraryRequest(BaseModel):
    deep: bool = False  # read every member of every archive back (much longer)


@router.post("/library/start")
def library_start(body: LibraryRequest) -> dict:
    def work() -> None:
        found: list[dict] = []
        report = ""
        try:
            rows = (
                library_rw()
                .execute(
                    f"""SELECT f.id, f.work_id, f.path, f.ext, f.size, w.title, w.author FROM files f
                    JOIN works w ON w.id = f.work_id WHERE f.ext IN ({",".join("?" * len(CHECKED_EXTENSIONS))})
                    ORDER BY f.id""",
                    CHECKED_EXTENSIONS,
                )
                .fetchall()
            )
            cache = read_cache()
            STATE["total"] = len(rows)
            for n, row in enumerate(rows, 1):
                if STATE["stop"]:
                    break
                STATE.update(
                    done=n - 1, current=row["path"].rsplit("/", 1)[-1], elapsed=time.monotonic() - STATE["started"]
                )
                path = Path(row["path"])
                try:
                    stat = path.stat()
                except OSError:
                    STATE["missing"] += 1
                    found.append(
                        {
                            **dict(row),
                            "problems": ["Le fichier est absent du disque (Dropbox pas prêt, ou supprimé ?)."],
                        }
                    )
                    STATE["found"] = len(found)
                    continue
                key = [stat.st_size, stat.st_mtime_ns]
                known = cache.get(row["path"])
                if known and known[:2] == key and (known[2] or not body.deep):
                    problems = known[3]
                    STATE["skipped"] += 1
                else:
                    problems = diagnose(path, deep=body.deep)["problems"]
                    cache[row["path"]] = [*key, body.deep, problems]
                if problems:
                    found.append({**dict(row), "problems": problems})
                    STATE["found"] = len(found)
                if n % 300 == 0:
                    write_cache(cache)
            write_cache(cache)
            RESULTS["library"] = found
            seen = STATE["done"] if STATE["stop"] else len(rows)
            mode = "lecture complète" if body.deep else "lecture rapide"
            stamp = f"{datetime.now():%d/%m/%Y %H:%M}"
            lines = [
                "# Vérification de la bibliothèque",
                "",
                f"*{stamp} · {seen} fichier(s) vus sur {len(rows)} · {mode} · {len(found)} à regarder*",
                "",
            ]
            for item in found:
                lines.append(
                    f"- **{item['title']}** — {item['author'] or 'auteur inconnu'} · `{item['path']}` : {item['problems'][0]}"
                )
            report = write_report("bibliotheque", lines)
        except Exception as exc:  # noqa: BLE001 - shown on the page
            STATE["error"] = f"{exc.__class__.__name__} : {exc}"
        finally:
            STATE["done"] = STATE["total"] if not STATE["stop"] and not STATE["error"] else STATE["done"]
            finish(report)

    begin("library", work)
    return {"started": True}


# ------------------------------------------------------------------------------------------ legacy
def legacy_dir() -> Path:
    return processed_dir(inbox_dir(), "importes")


def known_hashes() -> set[str]:
    lib = library_rw()
    known = {r[0] for r in lib.execute("SELECT sha1 FROM files")}
    known |= {r[0] for r in lib.execute("SELECT sha1 FROM origins")}
    man = enrich_api.manifest()
    try:
        known |= {r[0] for r in man.execute("SELECT sha1 FROM files WHERE sha1 IS NOT NULL")}
        known |= {r[0] for r in man.execute("SELECT sha1 FROM hidden_files")}
    finally:
        man.close()
    return known


@router.post("/legacy/start")
def legacy_start() -> dict:
    folder = legacy_dir()
    if not folder.is_dir():
        raise HTTPException(404, f"Dossier introuvable : {folder}")

    def work() -> None:
        safe: list[dict] = []
        unknown: list[dict] = []
        report = ""
        try:
            known = known_hashes()
            files = [p for p in sorted(folder.rglob("*")) if p.is_file() and not p.name.startswith(".")]
            STATE["total"] = len(files)
            for n, path in enumerate(files, 1):
                if STATE["stop"]:
                    break
                STATE.update(done=n - 1, current=path.name, elapsed=time.monotonic() - STATE["started"])
                row = {"path": str(path), "name": path.name, "size": path.stat().st_size, "sha1": sha1_of(path)}
                (safe if row["sha1"] in known else unknown).append(row)
                STATE["found"] = len(unknown)
            RESULTS["legacy_safe"], RESULTS["legacy_unknown"] = safe, unknown
            lines = ["# Vérification des anciens originaux (importes)", "",
                     f"*{datetime.now():%d/%m/%Y %H:%M} · {len(safe)} retrouvé(s) dans la bibliothèque (sans risque) · {len(unknown)} sans équivalent connu*",
                     ""]  # fmt: skip
            lines += [f"- `{r['name']}` · sans équivalent connu" for r in unknown]
            report = write_report("importes", lines)
        except Exception as exc:  # noqa: BLE001 - shown on the page
            STATE["error"] = f"{exc.__class__.__name__} : {exc}"
        finally:
            finish(report)

    begin("legacy", work)
    return {"started": True}


def current_rows(name: str) -> list[dict]:
    return [r for r in RESULTS[name] if Path(r["path"]).is_file()]


@router.post("/legacy/trash")
def legacy_trash() -> dict:
    """The originals found in the library go to the Mac's trash (recoverable there). Stops at the first refusal."""
    moved, error = 0, ""
    for row in current_rows("legacy_safe"):
        try:
            to_trash(Path(row["path"]))
            moved += 1
        except OSError as exc:
            error = f"La corbeille du Mac refuse le fichier : {exc}"
            break
    RESULTS["legacy_safe"] = current_rows("legacy_safe")
    return {"moved": moved, "left": len(RESULTS["legacy_safe"]), "error": error}


@router.post("/legacy/back")
def legacy_back() -> dict:
    """The originals without a known copy go back into the inbox, where the next analysis looks at them again."""
    inbox, base = inbox_dir(), legacy_dir()
    moved = 0
    for row in current_rows("legacy_unknown"):
        src = Path(row["path"])
        target = inbox / "a_reanalyser" / src.relative_to(base)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            target = target.with_name(f"{target.stem}__{src.stat().st_mtime_ns}{target.suffix}")
        shutil.move(str(src), str(target))
        moved += 1
    RESULTS["legacy_unknown"] = []
    return {"moved": moved}


# ------------------------------------------------------------------------------------------ common
@router.post("/cancel")
def cancel() -> dict:
    STATE["stop"] = STATE["running"]
    return {"stopping": STATE["running"]}


@router.get("/status")
def status() -> dict:
    return {
        **STATE,
        "library_found": len(RESULTS["library"]),
        "legacy_safe": len(current_rows("legacy_safe")),
        "legacy_unknown": len(current_rows("legacy_unknown")),
    }


@router.get("/results")
def results(kind: str) -> dict:
    if kind not in RESULTS:
        raise HTTPException(422, "Type de résultat inconnu")
    return {"items": RESULTS[kind][:2000], "count": len(RESULTS[kind])}
