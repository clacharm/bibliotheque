"""List connected e-readers and send books to them."""

import os
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from biblio import convert, devices
from biblio.web.classify_api import library_rw

router = APIRouter(prefix="/api")


def data_dir() -> Path:
    return Path(os.environ.get("BIBLIO_DATA", "data"))


@router.get("/devices")
def list_devices() -> dict:
    return {"devices": devices.as_dict(devices.detect_all())}


class SendRequest(BaseModel):
    device_id: str
    file_ids: list[int] = Field(min_length=1, max_length=200)


@router.post("/send")
def send(body: SendRequest) -> dict:
    device = devices.device_by_id(body.device_id)
    if device is None:
        raise HTTPException(
            404, "Appareil introuvable : branchez-le (Kobo en USB ; reMarkable avec l'interface web USB activée)."
        )
    db = library_rw()
    files = []
    for fid in body.file_ids:
        row = db.execute(
            "SELECT f.id, f.path, f.ext, f.part, f.sha1, w.title, w.author FROM files f"
            " JOIN works w ON w.id = f.work_id WHERE f.id = ?",
            (fid,),
        ).fetchone()
        if row is None:
            raise HTTPException(404, f"Fichier {fid} inconnu")
        src, ext = Path(row["path"]), row["ext"]
        target = convert.target_for(ext, device.kind)
        if ext not in device.formats and target in device.formats and src.is_file():  # a manual in sections: one PDF
            try:
                src, ext = convert.prepare(src, row["sha1"], row["title"], target, data_dir()), target
            except convert.ConvertError as exc:
                raise HTTPException(422, str(exc)) from exc
        files.append((row["id"], src, devices.device_filename(row["title"], row["author"], ext, row["part"])))
    results = devices.send_to_kobo(device, files) if device.kind == "kobo" else devices.send_to_remarkable(files)
    counts: dict[str, int] = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"device": device.label, "counts": counts, "results": results}


@router.post("/devices/{device_id}/eject")
def eject(device_id: str) -> dict:
    device = devices.device_by_id(device_id)
    if device is None or device.kind != "kobo":
        raise HTTPException(404, "Liseuse introuvable")
    return {"message": devices.eject(device) or "Liseuse éjectée"}


PREFERENCE = [".epub", ".pdf", ".mobi", ".azw3", ".cbz", ".cbr", ".djvu", ".manuel.zip"]  # best reading format first


class SendWorks(BaseModel):
    device_id: str
    work_ids: list[int] = Field(min_length=1, max_length=50)  # the page sends a few books per call


def choose(files: list[dict], device: devices.Device) -> list[tuple[dict, str]]:
    """What to send of one book: (file, format to send). The best readable format, else a convertible one.

    A book that only exists as separate chapters sends every chapter."""
    whole = [f for f in files if not f["part"]] or files
    rank = lambda f: PREFERENCE.index(f["ext"]) if f["ext"] in PREFERENCE else len(PREFERENCE)  # noqa: E731
    ordered = sorted(whole, key=rank)
    for f in ordered:
        if f["ext"] in device.formats:
            return (
                [(g, g["ext"]) for g in ordered if g["part"] and g["ext"] == f["ext"]] if f["part"] else [(f, f["ext"])]
            )
    for f in ordered:
        target = convert.target_for(f["ext"], device.kind)
        if target in device.formats:
            return [(f, target)]
    return []


@router.post("/send/works")
def send_works(body: SendWorks) -> dict:
    """Send whole books (not files): the right format is chosen, converted when the device cannot read it."""
    device = devices.device_by_id(body.device_id)
    if device is None:
        raise HTTPException(
            404, "Appareil introuvable : branchez-le (Kobo en USB ; reMarkable avec l'interface web USB activée)."
        )
    db = library_rw()
    data = data_dir()
    results = []
    for wid in body.work_ids:
        work = db.execute("SELECT id, title, author FROM works WHERE id = ?", (wid,)).fetchone()
        if work is None:
            results.append({"work_id": wid, "title": "", "status": "error", "detail": "Livre inconnu"})
            continue
        rows = db.execute(
            "SELECT id, path, ext, part, sha1 FROM files WHERE work_id = ? ORDER BY part_order, id", (wid,)
        ).fetchall()
        picked = choose([dict(r) for r in rows], device)
        res = {"work_id": wid, "title": work["title"], "status": "error", "detail": ""}
        results.append(res)
        if not picked:
            res.update(status="unsupported", detail=f"Aucun format de ce livre n'est lu par {device.label}")
            continue
        try:
            files = []
            for f, ext in picked:
                src = Path(f["path"])
                if ext != f["ext"] and src.is_file():
                    src = convert.prepare(src, f["sha1"], work["title"], ext, data)
                files.append((f["id"], src, devices.device_filename(work["title"], work["author"], ext, f["part"])))
        except convert.ConvertError as exc:
            res["detail"] = str(exc)
            continue
        sent = devices.send_to_kobo(device, files) if device.kind == "kobo" else devices.send_to_remarkable(files)
        statuses = {r["status"] for r in sent}
        res["status"] = "error" if "error" in statuses else "sent" if "sent" in statuses else "skipped"
        res["detail"] = next((r["detail"] for r in sent if r["status"] == "error"), sent[0]["detail"])
        if len(sent) > 1 and res["status"] != "error":
            res["detail"] = f"{len(sent)} fichiers"
        if picked[0][1] != picked[0][0]["ext"] and res["status"] == "sent":
            res["detail"] += f" (converti en {picked[0][1][1:].upper()})"
    counts: dict[str, int] = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"device": device.label, "counts": counts, "results": results}
