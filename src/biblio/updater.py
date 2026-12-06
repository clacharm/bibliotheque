"""Mises à jour de l'application de bureau depuis les releases GitHub.

Module commun à bookai, garage et bibliotheque (copié tel quel, bibliothèque standard seulement) :

- ``check`` lit la dernière release publiée (``/repos/<repo>/releases/latest``), compare sa version
  à celle de l'application et choisit le paquet qui convient à cette machine ;
- ``install`` télécharge ce paquet puis l'installe :
  * rpm / deb : ``pkexec dnf|apt-get install`` (fenêtre de mot de passe administrateur), puis redémarrage ;
  * macOS : après la fermeture de l'application, le .app du .dmg remplace celui qui est installé ;
  * AppImage : après la fermeture, le fichier AppImage est remplacé.
  Le redémarrage est confié à un petit script shell détaché, qui survit à l'arrêt de l'application.

L'application tourne dans une coquille Tauri qui lance ce backend comme sidecar : le processus parent
est l'application elle-même (``app_pid``, son exécutable ``app_exe``).
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Protocol

API = "https://api.github.com"
TIMEOUT = 30


class UpdateError(RuntimeError):
    """Mise à jour impossible (message destiné à l'utilisateur)."""


@dataclass(frozen=True)
class UpdaterConfig:
    repo: str  # « propriétaire/dépôt » sur GitHub
    app_name: str
    current_version: str


@dataclass(frozen=True)
class Asset:
    name: str
    url: str
    size: int


@dataclass(frozen=True)
class Release:
    version: str
    tag: str
    html_url: str
    notes: str
    assets: tuple[Asset, ...]


@dataclass
class UpdateStatus:
    current: str
    latest: str | None = None
    newer: bool = False
    kind: str = "source"
    asset: str | None = None
    asset_url: str | None = None
    can_install: bool = False
    reason: str | None = None
    notes: str = ""
    html_url: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass
class InstallPlan:
    package: str
    restarting: bool
    message: str
    commands: list[list[str]] = field(default_factory=list)


class Http(Protocol):
    def get_json(self, url: str, headers: dict[str, str]) -> tuple[int, object]: ...

    def download(self, url: str, dest: Path, headers: dict[str, str]) -> None: ...


class UrllibHttp:
    """Accès HTTP par urllib (aucune dépendance : le module est partagé entre trois applications)."""

    def get_json(self, url: str, headers: dict[str, str]) -> tuple[int, object]:
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:  # nosec B310
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                body: object = json.loads(exc.read().decode("utf-8"))
            except ValueError:
                body = None
            return exc.code, body

    def download(self, url: str, dest: Path, headers: dict[str, str]) -> None:
        req = urllib.request.Request(url, headers={**headers, "Accept": "application/octet-stream"})
        part = dest.with_name(dest.name + ".part")
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp, part.open("wb") as out:  # nosec B310
            shutil.copyfileobj(resp, out, 1 << 20)
        part.replace(dest)


# --- versions ---------------------------------------------------------------------------------

_VERSION = re.compile(r"^v?(\d+(?:\.\d+)*)$")


def parse_version(text: str) -> tuple[int, ...]:
    m = _VERSION.match(text.strip())
    if not m:
        raise ValueError(f"version illisible : {text!r}")
    parts = [int(p) for p in m.group(1).split(".")]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def is_newer(latest: str, current: str) -> bool:
    return parse_version(latest) > parse_version(current)


# --- releases ---------------------------------------------------------------------------------


def release_from_json(data: object) -> Release | None:
    if not isinstance(data, dict) or data.get("draft") or data.get("prerelease"):
        return None
    tag = str(data.get("tag_name") or "")
    try:
        parse_version(tag)
    except ValueError:
        return None
    assets = tuple(
        Asset(name=str(a["name"]), url=str(a["browser_download_url"]), size=int(a.get("size") or 0))
        for a in data.get("assets") or []
        if isinstance(a, dict) and a.get("name") and a.get("browser_download_url")
    )
    return Release(
        version=tag.lstrip("v"),
        tag=tag,
        html_url=str(data.get("html_url") or ""),
        notes=str(data.get("body") or ""),
        assets=assets,
    )


def _headers() -> dict[str, str]:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "desktop-updater"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


# suffixe du paquet et jeton d'architecture dans le nom donné par Tauri
_ARCH = {
    "macos": {"arm64": "_aarch64", "aarch64": "_aarch64", "x86_64": "_x64"},
    "rpm": {"x86_64": ".x86_64", "aarch64": ".aarch64", "arm64": ".aarch64"},
    "deb": {"x86_64": "_amd64", "aarch64": "_arm64", "arm64": "_arm64"},
    "appimage": {"x86_64": "_amd64", "aarch64": "_aarch64", "arm64": "_aarch64"},
}
_SUFFIX = {"macos": ".dmg", "rpm": ".rpm", "deb": ".deb", "appimage": ".AppImage"}


def pick_asset(release: Release, kind: str, machine: str) -> Asset | None:
    suffix = _SUFFIX.get(kind)
    arch = _ARCH.get(kind, {}).get(machine.lower())
    if not suffix or not arch:
        return None
    return next((a for a in release.assets if a.name.endswith(suffix) and arch in a.name), None)


# --- installation en place ----------------------------------------------------------------------


def macos_bundle(exe: Path) -> Path | None:
    for parent in exe.parents:
        if parent.suffix == ".app":
            return parent
    return None


def _owns(tool: str, path: Path) -> bool:
    cmd = ["rpm", "-qf", str(path)] if tool == "rpm" else ["dpkg", "-S", str(path)]
    if not shutil.which(cmd[0]):
        return False
    return subprocess.run(cmd, capture_output=True, check=False).returncode == 0  # nosec B603


def detect_kind(
    *,
    frozen: bool,
    system: str,
    app_exe: Path | None,
    env: Mapping[str, str],
    owns: Callable[[str, Path], bool] = _owns,
) -> str:
    """« macos », « rpm », « deb », « appimage », « source » (lancé depuis les sources) ou « unknown »."""
    if not frozen or app_exe is None:
        return "source"
    if system == "Darwin":
        return "macos" if macos_bundle(app_exe) else "unknown"
    if system == "Linux":
        if env.get("APPIMAGE"):
            return "appimage"
        if owns("rpm", app_exe):
            return "rpm"
        if owns("dpkg", app_exe):
            return "deb"
    return "unknown"


def _proc_info(pid: int) -> tuple[int, Path | None]:
    """(pid du parent, exécutable) d'un processus ; (0, None) s'il est introuvable."""
    if sys.platform.startswith("linux"):
        try:
            exe: Path | None = Path(os.readlink(f"/proc/{pid}/exe"))
            stat = Path(f"/proc/{pid}/stat").read_text()
            return int(stat.rsplit(")", 1)[1].split()[1]), exe
        except (OSError, ValueError, IndexError):
            return 0, None
    out = subprocess.run(  # nosec
        ["ps", "-o", "ppid=,comm=", "-p", str(pid)], capture_output=True, text=True, check=False
    )
    ppid, _, name = out.stdout.strip().partition(" ")
    name = name.strip()
    try:
        return int(ppid), Path(name) if name.startswith("/") else None
    except ValueError:
        return 0, None


def app_process(
    *,
    ppid: int | None = None,
    own_exe: Path | None = None,
    info: Callable[[int], tuple[int, Path | None]] = _proc_info,
) -> tuple[int, Path | None]:
    """Le processus de l'application qui a lancé le sidecar, et son exécutable.

    Un sidecar PyInstaller « onefile » tourne sous son propre chargeur (même exécutable) :
    on remonte au-dessus de lui jusqu'au premier ancêtre d'un autre exécutable.
    """
    pid = os.getppid() if ppid is None else ppid
    own = (own_exe or Path(sys.executable)).resolve()
    parent, exe = info(pid)
    for _ in range(4):
        if exe is None or exe.resolve() != own or parent <= 1:
            break
        grand_parent, grand_exe = info(parent)
        if grand_exe is None:
            break
        pid, parent, exe = parent, grand_parent, grand_exe
    return pid, exe


def current_kind() -> tuple[str, int, Path | None]:
    frozen = bool(getattr(sys, "frozen", False))
    pid, exe = app_process() if frozen else (0, None)
    return detect_kind(frozen=frozen, system=platform.system(), app_exe=exe, env=os.environ), pid, exe


_REASONS = {
    "source": "lancé depuis les sources : mettez à jour avec git pull",
    "unknown": "installation non reconnue (ni .app, ni rpm, ni deb, ni AppImage)",
}


def check(
    config: UpdaterConfig,
    *,
    http: Http | None = None,
    kind: str | None = None,
    machine: str | None = None,
) -> UpdateStatus:
    http = http or UrllibHttp()
    kind = kind or current_kind()[0]
    machine = machine or platform.machine()
    status = UpdateStatus(current=config.current_version, kind=kind)
    try:
        code, data = http.get_json(f"{API}/repos/{config.repo}/releases/latest", _headers())
    except OSError as exc:
        status.error = f"GitHub injoignable : {exc}"
        return status
    if code == 404:
        status.reason = "aucune version publiée pour l'instant"
        return status
    if code != 200:
        msg = data.get("message") if isinstance(data, dict) else None
        status.error = f"réponse de GitHub {code}" + (f" : {msg}" if msg else "")
        return status
    release = release_from_json(data)
    if release is None:
        status.reason = "aucune version publiée pour l'instant"
        return status
    status.latest = release.version
    status.notes = release.notes
    status.html_url = release.html_url
    try:
        status.newer = is_newer(release.version, config.current_version)
    except ValueError as exc:
        status.error = str(exc)
        return status
    if not status.newer:
        return status
    if kind in _REASONS:
        status.reason = _REASONS[kind]
        return status
    asset = pick_asset(release, kind, machine)
    if asset is None:
        status.reason = f"pas de paquet {kind} pour {machine} dans la version {release.version}"
        return status
    status.asset = asset.name
    status.asset_url = asset.url
    status.can_install = True
    return status


def cache_dir(app_name: str) -> Path:
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    path = base / app_name / "mises-a-jour"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _q(value: object) -> str:
    """Toujours entre apostrophes (shlex.quote laisse nu un chemin sans caractère spécial)."""
    return "'" + str(value).replace("'", "'\\''") + "'"


def _quit_lines(app_pid: int, own_pid: int) -> str:
    return (
        "sleep 1\n"  # laisse la réponse HTTP arriver à la fenêtre
        f"kill {app_pid} 2>/dev/null\n"
        f"kill {own_pid} 2>/dev/null\n"
        "n=0\n"
        f"while kill -0 {app_pid} 2>/dev/null && [ $n -lt 40 ]; do sleep 0.25; n=$((n+1)); done\n"
        f"kill -9 {app_pid} {own_pid} 2>/dev/null\n"
        "sleep 0.5\n"
    )


def _restart_script(kind: str, package: Path, app_exe: Path, app_pid: int, own_pid: int, env: Mapping[str, str]) -> str:
    lines = [
        "#!/bin/sh",
        "# mise à jour : attend la fin de l'application, remplace si besoin, relance",
        _quit_lines(app_pid, own_pid),
    ]
    if kind == "macos":
        bundle = macos_bundle(app_exe)
        old = f"{bundle}.ancienne"
        lines.append(
            f"MNT=$(mktemp -d)\n"
            f'if hdiutil attach -nobrowse -quiet -mountpoint "$MNT" {_q(package)}; then\n'
            f'  SRC=$(ls -d "$MNT"/*.app | head -n 1)\n'
            f"  rm -rf {_q(old)}\n"
            f"  mv {_q(bundle)} {_q(old)}\n"
            f'  if ditto "$SRC" {_q(bundle)}; then rm -rf {_q(old)}\n'
            f"  else rm -rf {_q(bundle)}; mv {_q(old)} {_q(bundle)}; fi\n"
            f'  hdiutil detach -quiet "$MNT"\n'
            f"  xattr -dr com.apple.quarantine {_q(bundle)} 2>/dev/null\n"
            f"fi\n"
            f"open {_q(bundle)}\n"
        )
    elif kind == "appimage":
        target = env["APPIMAGE"]
        lines.append(
            f"chmod +x {_q(package)}\nmv -f {_q(package)} {_q(target)}\nnohup {_q(target)} >/dev/null 2>&1 &\n"
        )
    else:  # rpm, deb : déjà installé, il suffit de relancer
        lines.append(f"nohup {_q(app_exe)} >/dev/null 2>&1 &\n")
    return "\n".join(lines)


def _spawn_detached(script: str) -> None:
    subprocess.Popen(  # nosec B603
        ["/bin/sh", script],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _run(cmd: list[str]) -> int:
    return subprocess.run(cmd, check=False).returncode  # nosec B603


def install(
    config: UpdaterConfig,
    asset: Asset,
    *,
    kind: str,
    app_exe: Path | None,
    app_pid: int,
    own_pid: int,
    cache_dir: Path,
    http: Http | None = None,
    run: Callable[[list[str]], int] = _run,
    spawn: Callable[[str], None] = _spawn_detached,
    env: Mapping[str, str] | None = None,
) -> InstallPlan:
    env = os.environ if env is None else env
    if kind not in _SUFFIX or app_exe is None:
        raise UpdateError(_REASONS.get(kind, f"installation {kind} non prise en charge"))
    if kind == "appimage" and not env.get("APPIMAGE"):
        raise UpdateError("emplacement de l'AppImage inconnu")
    package = cache_dir / Path(asset.name).name
    try:
        (http or UrllibHttp()).download(asset.url, package, _headers())
    except OSError as exc:
        raise UpdateError(f"téléchargement impossible : {exc}") from exc

    commands: list[list[str]] = []
    if kind in ("rpm", "deb"):
        cmd = (
            ["pkexec", "dnf", "install", "-y", str(package)]
            if kind == "rpm"
            else ["pkexec", "apt-get", "install", "-y", str(package)]
        )
        commands.append(cmd)
        code = run(cmd)
        if code in (126, 127):
            raise UpdateError("installation annulée ou refusée (mot de passe administrateur)")
        if code != 0:
            raise UpdateError(f"l'installation a échoué (code {code})")

    fd, script_path = tempfile.mkstemp(prefix=f"{config.app_name}-maj-", suffix=".sh", dir=cache_dir)
    with os.fdopen(fd, "w") as out:
        out.write(_restart_script(kind, package, app_exe, app_pid, own_pid, env))
    spawn(script_path)
    return InstallPlan(
        package=asset.name,
        restarting=True,
        message=f"{config.app_name} va redémarrer pour terminer la mise à jour.",
        commands=commands,
    )
