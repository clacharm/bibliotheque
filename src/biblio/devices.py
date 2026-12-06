"""Send books to e-readers: Kobo (USB volume) and reMarkable (USB web interface).

Devices are always re-detected on the server: a request names a detected device, never a free path.
"""

import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx

KOBO_FORMATS = {".epub", ".pdf", ".mobi", ".cbz", ".cbr"}
REMARKABLE_FORMATS = {".epub", ".pdf"}
REMARKABLE_URL = os.environ.get("BIBLIO_REMARKABLE_URL", "http://10.11.99.1")
KOBO_FOLDER = "Livres"
MIME = {".epub": "application/epub+zip", ".pdf": "application/pdf"}
# First characters of the serial number stored in .kobo/version.
KOBO_MODELS = {"N613": "Glo", "N514": "Aura", "N204": "Aura HD", "N250": "Aura H2O", "N437": "Glo HD", "N905": "Touch"}


@dataclass
class Device:
    id: str
    kind: str  # kobo | remarkable
    label: str
    formats: list[str]
    free: int | None = None


def volumes_root() -> Path:
    return Path(os.environ.get("BIBLIO_VOLUMES", "/Volumes"))


def kobo_label(volume: Path) -> str:
    try:
        serial = (volume / ".kobo" / "version").read_text(errors="ignore").split(",")[0].strip()
    except OSError:
        serial = ""
    model = KOBO_MODELS.get(serial[:4])
    suffix = f" …{serial[-4:]}" if len(serial) >= 4 else ""
    return f"Kobo {model}{suffix}" if model else f"Kobo ({volume.name})"


def detect_kobos() -> list[Device]:
    """Mounted volumes that contain the hidden .kobo folder."""
    root = volumes_root()
    found = []
    for v in sorted(root.iterdir()) if root.is_dir() else []:
        try:
            if (v / ".kobo").is_dir():
                found.append(
                    Device(f"kobo:{v.name}", "kobo", kobo_label(v), sorted(KOBO_FORMATS), shutil.disk_usage(v).free)
                )
        except OSError:
            continue
    return found


def detect_remarkable(client: httpx.Client | None = None) -> Device | None:
    """The tablet answers on its USB address only when it is plugged in with the USB web interface enabled."""
    own = client is None
    client = client or httpx.Client(timeout=2.0)
    try:
        client.get(REMARKABLE_URL)
    except httpx.HTTPError:
        return None
    finally:
        if own:
            client.close()
    return Device("remarkable", "remarkable", "reMarkable Paper Pro", sorted(REMARKABLE_FORMATS))


def detect_all(client: httpx.Client | None = None) -> list[Device]:
    devices = detect_kobos()
    tablet = detect_remarkable(client)
    return devices + ([tablet] if tablet else [])


def device_by_id(device_id: str, client: httpx.Client | None = None) -> Device | None:
    """Re-detect only the kind asked for: probing the tablet costs a timeout when it is unplugged."""
    if device_id.startswith("kobo:"):
        return next((d for d in detect_kobos() if d.id == device_id), None)
    tablet = detect_remarkable(client) if device_id == "remarkable" else None
    return tablet


def device_filename(title: str, author: str | None, ext: str, part: str | None = None) -> str:
    base = " - ".join(x for x in (author, title, part) if x)
    base = re.sub(r'[\\/:*?"<>|]+', "-", base)
    base = re.sub(r"\s+", " ", base).strip(" .")[:150] or "livre"
    return base + ext


def send_to_kobo(device: Device, files: list[tuple[int, Path, str]]) -> list[dict]:
    """files: (file id, source path, target name). Copies into <volume>/Livres, never overwriting."""
    volume = volumes_root() / device.id.split(":", 1)[1]
    target = volume / KOBO_FOLDER
    results = []
    for fid, src, name in files:
        res = {"file_id": fid, "name": name, "status": "error", "detail": ""}
        results.append(res)
        try:
            if src.suffix.lower() not in KOBO_FORMATS:
                res["detail"] = f"Format {src.suffix} non lu par la Kobo"
                continue
            if not src.is_file():
                res["detail"] = "Le livre est sur le disque externe : branchez-le."
                continue
            if shutil.disk_usage(volume).free < src.stat().st_size + 5_000_000:
                res["detail"] = "Plus assez de place sur la liseuse"
                continue
            target.mkdir(exist_ok=True)
            dest = target / name
            if dest.exists() and dest.stat().st_size == src.stat().st_size:
                res.update(status="skipped", detail="Déjà sur la liseuse")
                continue
            tmp = target / f".{name}.partial"
            shutil.copyfile(src, tmp)
            tmp.replace(dest if not dest.exists() else target / f"{dest.stem} ({src.stat().st_size}){dest.suffix}")
            res.update(status="sent", detail=f"{KOBO_FOLDER}/{dest.name}")
        except OSError as exc:
            res["detail"] = str(exc)
    return results


def send_to_remarkable(files: list[tuple[int, Path, str]], client: httpx.Client | None = None) -> list[dict]:
    own = client is None
    client = client or httpx.Client(timeout=120.0)
    results = []
    try:
        for fid, src, name in files:
            res = {"file_id": fid, "name": name, "status": "error", "detail": ""}
            results.append(res)
            ext = src.suffix.lower()
            if ext not in REMARKABLE_FORMATS:
                res["detail"] = f"La reMarkable ne lit que EPUB et PDF (pas {ext})"
                continue
            if not src.is_file():
                res["detail"] = "Le livre est sur le disque externe : branchez-le."
                continue
            try:
                with src.open("rb") as fh:
                    r = client.post(f"{REMARKABLE_URL}/upload", files={"file": (name, fh, MIME[ext])})
                if r.status_code == 200:
                    res.update(status="sent", detail="Envoyé à la tablette")
                else:
                    res["detail"] = f"La tablette a répondu {r.status_code}"
            except httpx.HTTPError as exc:
                res["detail"] = f"Tablette injoignable : {exc}"
    finally:
        if own:
            client.close()
    return results


def eject(device: Device) -> str:
    """Unmount a Kobo so it imports the new books (it does so when it is disconnected)."""
    volume = volumes_root() / device.id.split(":", 1)[1]
    out = subprocess.run(["diskutil", "unmount", str(volume)], capture_output=True, text=True, check=False)  # noqa: S603, S607
    return (out.stdout or out.stderr).strip()


def as_dict(devices: list[Device]) -> list[dict]:
    return [asdict(d) for d in devices]
