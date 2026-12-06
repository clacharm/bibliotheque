"""Books to check: look at them, understand what is wrong, compare them with the library, repair them, then decide.

They are the files the automatic import could not decide on: those still in the plan (in the inbox) and those put
aside in `<inbox>_a_verifier/`. Every route only touches files inside one of these two folders. Repairs and edits
write a new file or keep the original in `_originaux/`; nothing is deleted except to the Mac's trash, at the user's click.
"""

import contextlib
import shutil
import subprocess
import zipfile
from dataclasses import asdict
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from biblio import epub_meta, salvage
from biblio.build_db import author_key, title_from_filename
from biblio.classify import clean_author, epub_metadata
from biblio.covers import make_cover
from biblio.diagnose import diagnose
from biblio.manual_zip import ext_of
from biblio.web.classify_api import library_rw
from biblio.web.import_api import (
    BOOK_EXTENSIONS,
    KEPT_ORIGINALS,
    ImportItem,
    ImportRequest,
    commit,
    find_matches,
    inbox_dir,
    read_reasons,
    review_dir,
    sha1_of,
    shelve,
    structure_cfg,
    suggest_category,
    to_trash,
    write_reasons,
)
from biblio.web.import_auto_api import PLAN, describe, save_plan
from biblio.web.reader_api import IMAGE_MEDIA, MEDIA, comic_pages

router = APIRouter(prefix="/api/review")

READ_AS = {".pdf": "pdf", ".epub": "epub", ".cbz": "comic", ".cbr": "comic"}


def locate(raw: str) -> tuple[Path, Path, str]:
    """(file, inbox, where) for a path that lies in the inbox or in the review folder; 404/403 otherwise."""
    inbox = inbox_dir()
    path = Path(raw)
    try:
        real = path.resolve(strict=True)
    except OSError as exc:
        raise HTTPException(404, "Fichier introuvable (déjà déplacé ?)") from exc
    for root, where in ((review_dir(inbox), "a_verifier"), (inbox, "dossier")):
        if root.is_dir() and root.resolve() in real.parents and real.is_file():
            return real, inbox, where
    raise HTTPException(403, "Ce fichier n'est pas dans le dossier d'import ni dans le dossier « à vérifier »")


def forget(path: Path) -> None:
    PLAN["items"] = [i for i in PLAN["items"] if Path(i["path"]) != path]
    save_plan()


def listing(inbox: Path) -> list[dict]:
    rows = []
    for it in PLAN["items"]:
        p = Path(it["path"])
        if it["decision"] == "verifier" and p.is_file():
            rows.append({"path": str(p), "name": p.name, "ext": ext_of(p), "size": p.stat().st_size,
                         "reason": it["reason"], "where": "dossier"})  # fmt: skip
    folder = review_dir(inbox)
    reasons = read_reasons(inbox)
    if folder.is_dir():
        for p in sorted(folder.rglob("*")):
            rel = p.relative_to(folder)
            if (
                p.is_file()
                and ext_of(p) in BOOK_EXTENSIONS
                and KEPT_ORIGINALS not in rel.parts
                and not p.name.startswith(".")
            ):
                rows.append({"path": str(p), "name": p.name, "ext": ext_of(p), "size": p.stat().st_size,
                             "reason": reasons.get(str(rel), ""), "where": "a_verifier"})  # fmt: skip
    return rows


@router.get("/list")
def list_all() -> dict:
    inbox = inbox_dir()
    return {"folder": str(review_dir(inbox)), "items": listing(inbox)}


def guess(path: Path) -> tuple[str, str | None]:
    title = author = None
    if path.suffix.lower() == ".epub":
        with contextlib.suppress(Exception):  # a broken file has no metadata: the file name is used
            author, title = epub_metadata(str(path))
    return title or title_from_filename(path.name), (clean_author(author) if author else None)


def pack_of(path: Path) -> dict | None:
    try:
        pack = asdict(describe(path))
    except Exception:  # noqa: BLE001 - comparing is a help, never a reason to fail
        return None
    pack.pop("sketch", None)
    return pack


@router.get("/info")
def info(path: str) -> dict:
    p, inbox, where = locate(path)
    ext = ext_of(p)
    title, author = guess(p)
    meta = None
    if ext == ".epub":
        try:
            meta = epub_meta.read_meta(p)
        except epub_meta.MetaError:
            meta = None
    lib = library_rw()
    sha = sha1_of(p)
    same = lib.execute(
        "SELECT f.id, w.title FROM files f JOIN works w ON w.id = f.work_id WHERE f.sha1 = ?", (sha,)
    ).fetchone()
    library = []
    for m in find_matches(lib, author, title):
        files = []
        for f in lib.execute("SELECT id, ext, size, path FROM files WHERE work_id = ?", (m["id"],)).fetchall():
            fp = Path(f["path"])
            files.append({"id": f["id"], "ext": f["ext"], "size": f["size"], "present": fp.is_file(),
                          "pack": pack_of(fp) if fp.is_file() and f["ext"] == ext else None})  # fmt: skip
        library.append({**{k: m[k] for k in ("id", "title", "author", "category", "kind")}, "files": files})
    reasons = read_reasons(inbox)
    rel = str(p.relative_to(review_dir(inbox).resolve())) if where == "a_verifier" else ""
    return {
        "path": str(p), "name": p.name, "ext": ext, "size": p.stat().st_size, "where": where,
        "reason": reasons.get(rel, ""), "diagnosis": diagnose(p), "title": title, "author": author,
        "meta": meta, "read_as": READ_AS.get(ext), "pack": pack_of(p),
        "identical": {"file_id": same["id"], "title": same["title"]} if same else None, "library": library,
    }  # fmt: skip


@router.get("/file")
def raw(path: str) -> FileResponse:
    p, _, _ = locate(path)
    return FileResponse(p, media_type=MEDIA.get(p.suffix.lower(), "application/octet-stream"),
                        headers={"Content-Disposition": "inline"})  # fmt: skip


@router.get("/cover")
def cover(path: str) -> Response:
    p, _, _ = locate(path)
    data = make_cover(p, ext_of(p))
    if not data:
        raise HTTPException(404, "Pas de couverture lisible")
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-cache"})


def comic_names(p: Path) -> tuple[str, ...]:
    if p.suffix.lower() not in (".cbz", ".cbr"):
        raise HTTPException(422, "Ce fichier n'est pas une BD")
    names = comic_pages(str(p), p.stat().st_mtime)
    if not names:
        raise HTTPException(422, "Aucune page lisible dans cette archive")
    return names


@router.get("/pages")
def pages(path: str) -> dict:
    return {"count": len(comic_names(locate(path)[0]))}


@router.get("/page")
def page(path: str, n: int) -> Response:
    p, _, _ = locate(path)
    names = comic_names(p)
    if not 0 <= n < len(names):
        raise HTTPException(404, "Page inexistante")
    name = names[n]
    if zipfile.is_zipfile(p):
        with zipfile.ZipFile(p) as zf:
            data = zf.read(name)
    else:
        data = subprocess.run(["bsdtar", "-xOf", str(p), name], capture_output=True, timeout=60, check=False).stdout
    media = IMAGE_MEDIA.get(Path(name).suffix.lower(), "application/octet-stream")
    return Response(data, media_type=media, headers={"Cache-Control": "private, max-age=3600"})


class PathBody(BaseModel):
    path: str


@router.post("/open")
def open_mac(body: PathBody) -> dict:
    p, _, _ = locate(body.path)
    subprocess.run(["open", str(p)], check=False)
    return {"opened": str(p)}


@router.post("/reveal")
def reveal(body: PathBody) -> dict:
    p, _, _ = locate(body.path)
    subprocess.run(["open", "-R", str(p)], check=False)
    return {"revealed": str(p)}


def keep_original(p: Path, inbox: Path) -> None:
    """A copy of the file before a change, once (the first state is the one that matters)."""
    folder = review_dir(inbox) / KEPT_ORIGINALS
    folder.mkdir(parents=True, exist_ok=True)
    if not (folder / p.name).exists():
        shutil.copy2(p, folder / p.name)


def beside(p: Path, suffix: str, ext: str | None = None) -> Path:
    target = p.with_name(f"{p.stem}{suffix}{ext or p.suffix}")
    n = 2
    while target.exists():
        target = p.with_name(f"{p.stem}{suffix} {n}{ext or p.suffix}")
        n += 1
    return target


def adopt(new: Path, old: Path, inbox: Path, where: str, reason: str) -> Path:
    """A repaired file takes the place of the broken one in the list: the broken one goes to _originaux."""
    if where == "a_verifier":
        folder = review_dir(inbox)
        reasons = read_reasons(inbox)
        reasons[str(new.relative_to(folder))] = reason
        reasons.pop(str(old.relative_to(folder)), None)
        write_reasons(inbox, reasons)
        keep_original(old, inbox)
        old.unlink(missing_ok=True)
    return new


class MetaBody(BaseModel):
    path: str
    title: str | None = None
    author: str | None = None
    language: str | None = None


@router.post("/meta")
def edit_meta(body: MetaBody) -> dict:
    p, inbox, _ = locate(body.path)
    if p.suffix.lower() != ".epub":
        raise HTTPException(422, "Seuls les EPUB ont des métadonnées modifiables ici")
    values = {
        k: v.strip()
        for k, v in (("title", body.title), ("author", body.author), ("language", body.language))
        if v and v.strip()
    }
    if not values:
        raise HTTPException(422, "Rien à écrire")
    keep_original(p, inbox)
    try:
        changed = epub_meta.write_meta(p, p, values)
    except epub_meta.MetaError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"changed": changed, "message": "Métadonnées écrites dans l'EPUB" if changed else "Déjà à jour"}


@router.post("/repair")
def repair(body: PathBody) -> dict:
    """Keep what can still be read of a cut or damaged zip (EPUB or CBZ), in a new file `… (réparé)`."""
    p, inbox, where = locate(body.path)
    ext = p.suffix.lower()
    if ext not in (".epub", ".cbz", ".cbr"):
        raise HTTPException(422, "La réparation ne concerne que les EPUB et les BD")
    target = beside(p, " (réparé)", ".cbz" if ext == ".cbr" else None)
    try:
        kept, lost = salvage.salvage_zip(p, target, epub=ext == ".epub")
    except salvage.RepairError as exc:
        raise HTTPException(422, str(exc)) from exc
    after = diagnose(target)
    new = adopt(
        target,
        p,
        inbox,
        where,
        "réparé : " + (after["problems"][0] if after["problems"] else f"{kept} fichiers récupérés"),
    )
    return {"path": str(new), "kept": kept, "lost": lost, "problems": after["problems"],
            "message": f"{kept} fichier(s) récupéré(s), {lost} perdu(s)." + ("" if after["ok"] else " Le résultat reste incomplet.")}  # fmt: skip


@router.post("/to-cbz")
def to_cbz(body: PathBody) -> dict:
    p, inbox, where = locate(body.path)
    if p.suffix.lower() not in (".cbr", ".cbz"):
        raise HTTPException(422, "Ce n'est pas une BD")
    target = beside(p, "", ".cbz") if p.suffix.lower() == ".cbr" else beside(p, " (converti)")
    try:
        count = salvage.rar_to_cbz(p, target)
    except (salvage.RepairError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(422, str(exc)) from exc
    new = adopt(target, p, inbox, where, f"converti en CBZ ({count} pages)")
    return {"path": str(new), "message": f"BD convertie en CBZ : {count} pages."}


class PagesBody(BaseModel):
    path: str
    pages: list[int]


@router.post("/drop-pages")
def drop_pages(body: PagesBody) -> dict:
    p, inbox, where = locate(body.path)
    if p.suffix.lower() != ".cbz" or not zipfile.is_zipfile(p):
        raise HTTPException(422, "Retirer des pages ne marche que pour un vrai CBZ (convertissez-le d'abord)")
    keep_original(p, inbox)
    target = beside(p, " (allégé)")
    try:
        left = salvage.drop_pages(p, target, set(body.pages))
    except salvage.RepairError as exc:
        raise HTTPException(422, str(exc)) from exc
    new = adopt(target, p, inbox, where, f"pages retirées ({left} restantes)")
    return {"path": str(new), "message": f"{left} pages restantes."}


class ActionBody(BaseModel):
    path: str
    action: str  # trash | shelve | back | import


def import_one(p: Path) -> dict:
    lib = library_rw()
    sha = sha1_of(p)
    title, author = guess(p)
    matches = find_matches(lib, author, title)
    cat = suggest_category(lib, structure_cfg(), p, ext_of(p), author_key(author), matches)
    item = ImportItem(path=str(p), sha1=sha, category=cat, title=title, author=author)
    res = commit(ImportRequest(items=[item]))["results"][0]
    if res["status"] == "error":
        raise HTTPException(422, f"Import impossible : {res['detail']}")
    if res["status"] == "skipped" and p.is_file():
        to_trash(p)
    return {
        "message": "Importé dans la bibliothèque"
        if res["status"] == "imported"
        else "Déjà dans la bibliothèque : l'original va à la corbeille"
    }


@router.post("/action")
def act(body: ActionBody) -> dict:
    p, inbox, where = locate(body.path)
    if body.action == "trash":
        to_trash(p)
        message = "Mis à la corbeille du Mac"
    elif body.action == "shelve":
        if where == "a_verifier":
            raise HTTPException(409, "Déjà dans le dossier « à vérifier »")
        shelve(inbox, p, next((i["reason"] for i in PLAN["items"] if Path(i["path"]) == p), "") or "mis de côté")
        message = "Rangé dans le dossier « à vérifier »"
    elif body.action in ("back", "import"):
        if where == "a_verifier":
            folder = review_dir(inbox).resolve()
            back = inbox / p.relative_to(folder)
            back.parent.mkdir(parents=True, exist_ok=True)
            if back.exists():
                back = back.with_name(f"{back.stem}__{p.stat().st_mtime_ns}{back.suffix}")
            shutil.move(str(p), str(back))
            reasons = read_reasons(inbox)
            if reasons.pop(str(p.relative_to(folder)), None) is not None:
                write_reasons(inbox, reasons)
            p = back
        message = "Remis dans le dossier d'import (à la prochaine analyse)"
        if body.action == "import":
            message = import_one(p)["message"]
    else:
        raise HTTPException(422, "Action inconnue")
    forget(Path(body.path))
    return {"ok": True, "message": message}
