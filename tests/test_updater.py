"""Recherche et installation des mises à jour (releases GitHub)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Self

import pytest

from biblio import updater
from biblio.updater import Asset, Release, UpdaterConfig

CONFIG = UpdaterConfig(repo="clacharm/bibliotheque", app_name="Bibliotheque", current_version="1.4.2")


def _release_json(tag: str = "v1.5.0", assets: list[str] | None = None) -> dict:
    names = (
        assets
        if assets is not None
        else [
            "bookai_1.5.0_aarch64.dmg",
            "bookai_1.5.0_x64.dmg",
            "bookai-1.5.0-1.x86_64.rpm",
            "bookai_1.5.0_amd64.deb",
            "bookai_1.5.0_amd64.AppImage",
        ]
    )
    return {
        "tag_name": tag,
        "html_url": f"https://github.com/clacharm/bibliotheque/releases/tag/{tag}",
        "body": "Nouveautés",
        "draft": False,
        "prerelease": False,
        "assets": [{"name": n, "browser_download_url": f"https://example.test/{n}", "size": 10} for n in names],
    }


class FakeHttp:
    def __init__(self, payload: object = None, status: int = 200, body: bytes = b"PAQUET") -> None:
        self.payload = payload
        self.status = status
        self.body = body
        self.urls: list[str] = []
        self.headers: list[dict[str, str]] = []

    def get_json(self, url: str, headers: dict[str, str]) -> tuple[int, object]:
        self.urls.append(url)
        self.headers.append(headers)
        return self.status, self.payload

    def download(self, url: str, dest: Path, headers: dict[str, str]) -> None:
        self.urls.append(url)
        dest.write_bytes(self.body)


# --- versions ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("latest", "current", "expected"),
    [
        ("1.5.0", "1.4.2", True),
        ("v1.4.10", "1.4.9", True),
        ("1.4.2", "1.4.2", False),
        ("1.4.1", "1.4.2", False),
        ("0.11.0", "0.10.0", True),
        ("2.0", "1.9.9", True),
    ],
)
def test_is_newer(latest: str, current: str, expected: bool) -> None:
    assert updater.is_newer(latest, current) is expected


def test_parse_version_rejects_garbage() -> None:
    with pytest.raises(ValueError):
        updater.parse_version("nightly")


# --- choix du paquet --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "machine", "expected"),
    [
        ("macos", "arm64", "bookai_1.5.0_aarch64.dmg"),
        ("macos", "x86_64", "bookai_1.5.0_x64.dmg"),
        ("rpm", "x86_64", "bookai-1.5.0-1.x86_64.rpm"),
        ("deb", "x86_64", "bookai_1.5.0_amd64.deb"),
        ("appimage", "x86_64", "bookai_1.5.0_amd64.AppImage"),
        ("rpm", "aarch64", None),
        ("source", "x86_64", None),
    ],
)
def test_pick_asset(kind: str, machine: str, expected: str | None) -> None:
    release = updater.release_from_json(_release_json())
    asset = updater.pick_asset(release, kind, machine)
    assert (asset.name if asset else None) == expected


# --- recherche --------------------------------------------------------------------------------


def test_check_finds_newer_release() -> None:
    http = FakeHttp(_release_json())
    status = updater.check(CONFIG, http=http, kind="rpm", machine="x86_64")
    assert http.urls == ["https://api.github.com/repos/clacharm/bibliotheque/releases/latest"]
    assert status.newer is True
    assert status.latest == "1.5.0"
    assert status.current == "1.4.2"
    assert status.asset == "bookai-1.5.0-1.x86_64.rpm"
    assert status.can_install is True
    assert status.notes == "Nouveautés"


def test_check_up_to_date() -> None:
    status = updater.check(CONFIG, http=FakeHttp(_release_json("v1.4.2")), kind="macos", machine="arm64")
    assert status.newer is False
    assert status.can_install is False
    assert status.error is None


def test_check_from_sources_cannot_install() -> None:
    status = updater.check(CONFIG, http=FakeHttp(_release_json()), kind="source", machine="arm64")
    assert status.newer is True
    assert status.can_install is False
    assert "sources" in (status.reason or "")


def test_check_without_package_for_this_machine() -> None:
    status = updater.check(
        CONFIG, http=FakeHttp(_release_json(assets=["bookai_1.5.0_aarch64.dmg"])), kind="rpm", machine="x86_64"
    )
    assert status.newer is True
    assert status.can_install is False
    assert status.reason


def test_check_no_release_yet() -> None:
    status = updater.check(CONFIG, http=FakeHttp({"message": "Not Found"}, status=404), kind="rpm", machine="x86_64")
    assert status.newer is False
    assert status.latest is None
    assert status.error is None


def test_check_network_error_is_reported() -> None:
    class Broken(FakeHttp):
        def get_json(self, url: str, headers: dict[str, str]) -> tuple[int, object]:
            raise OSError("réseau coupé")

    status = updater.check(CONFIG, http=Broken(), kind="rpm", machine="x86_64")
    assert status.newer is False
    assert "réseau coupé" in (status.error or "")


def test_token_sent_when_present(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "abc")
    http = FakeHttp(_release_json())
    updater.check(CONFIG, http=http, kind="rpm", machine="x86_64")
    assert http.headers[0]["Authorization"] == "Bearer abc"


# --- détection de l'installation ----------------------------------------------------------------


def test_detect_kind_from_sources() -> None:
    assert updater.detect_kind(frozen=False, system="Darwin", app_exe=None, env={}) == "source"


def test_detect_kind_macos_bundle() -> None:
    exe = Path("/Applications/bookai.app/Contents/MacOS/bookai")
    assert updater.detect_kind(frozen=True, system="Darwin", app_exe=exe, env={}) == "macos"


def test_detect_kind_appimage() -> None:
    env = {"APPIMAGE": "/home/c/Apps/bookai.AppImage"}
    assert updater.detect_kind(frozen=True, system="Linux", app_exe=Path("/tmp/.mount_x/bookai"), env=env) == "appimage"


def test_detect_kind_rpm_and_deb() -> None:
    exe = Path("/usr/bin/bookai")
    assert (
        updater.detect_kind(frozen=True, system="Linux", app_exe=exe, env={}, owns=lambda tool, p: tool == "rpm")
        == "rpm"
    )
    assert (
        updater.detect_kind(frozen=True, system="Linux", app_exe=exe, env={}, owns=lambda tool, p: tool == "dpkg")
        == "deb"
    )
    assert (
        updater.detect_kind(frozen=True, system="Linux", app_exe=exe, env={}, owns=lambda tool, p: False) == "unknown"
    )


def test_app_bundle_of_macos_exe() -> None:
    assert updater.macos_bundle(Path("/Applications/bookai.app/Contents/MacOS/bookai")) == Path(
        "/Applications/bookai.app"
    )
    assert updater.macos_bundle(Path("/usr/bin/bookai")) is None


# --- installation -----------------------------------------------------------------------------


def _asset(name: str) -> Asset:
    return Asset(name=name, url=f"https://example.test/{name}", size=6)


def test_install_rpm_runs_pkexec_then_restarts(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    spawned: list[str] = []
    plan = updater.install(
        CONFIG,
        _asset("bookai-1.5.0-1.x86_64.rpm"),
        kind="rpm",
        app_exe=Path("/usr/bin/bookai"),
        app_pid=111,
        own_pid=222,
        cache_dir=tmp_path,
        http=FakeHttp(),
        run=lambda cmd: calls.append(cmd) or 0,
        spawn=spawned.append,
    )
    rpm = tmp_path / "bookai-1.5.0-1.x86_64.rpm"
    assert rpm.read_bytes() == b"PAQUET"
    assert calls == [["pkexec", "dnf", "install", "-y", str(rpm)]]
    assert plan.restarting is True
    script = Path(spawned[0]).read_text()
    assert "kill 111" in script and "kill 222" in script
    assert "'/usr/bin/bookai'" in script


def test_install_rpm_refused_does_not_restart(tmp_path: Path) -> None:
    spawned: list[str] = []
    with pytest.raises(updater.UpdateError, match="refusée|annulée"):
        updater.install(
            CONFIG,
            _asset("bookai-1.5.0-1.x86_64.rpm"),
            kind="rpm",
            app_exe=Path("/usr/bin/bookai"),
            app_pid=111,
            own_pid=222,
            cache_dir=tmp_path,
            http=FakeHttp(),
            run=lambda cmd: 126,
            spawn=spawned.append,
        )
    assert spawned == []


def test_install_deb_uses_apt(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    updater.install(
        CONFIG,
        _asset("bookai_1.5.0_amd64.deb"),
        kind="deb",
        app_exe=Path("/usr/bin/bookai"),
        app_pid=1,
        own_pid=2,
        cache_dir=tmp_path,
        http=FakeHttp(),
        run=lambda cmd: calls.append(cmd) or 0,
        spawn=lambda p: None,
    )
    assert calls == [["pkexec", "apt-get", "install", "-y", str(tmp_path / "bookai_1.5.0_amd64.deb")]]


def test_install_macos_replaces_bundle_after_quit(tmp_path: Path) -> None:
    spawned: list[str] = []
    updater.install(
        CONFIG,
        _asset("bookai_1.5.0_aarch64.dmg"),
        kind="macos",
        app_exe=Path("/Applications/bookai.app/Contents/MacOS/bookai"),
        app_pid=111,
        own_pid=222,
        cache_dir=tmp_path,
        http=FakeHttp(),
        run=lambda cmd: pytest.fail("rien à lancer avant de quitter"),
        spawn=spawned.append,
    )
    script = Path(spawned[0]).read_text()
    assert "hdiutil attach" in script
    assert "'/Applications/bookai.app'" in script
    assert "ditto" in script and "open " in script
    # l'ancienne application est remise en place si la copie échoue
    assert ".ancienne" in script


def test_install_appimage_replaces_file(tmp_path: Path) -> None:
    spawned: list[str] = []
    updater.install(
        CONFIG,
        _asset("bookai_1.5.0_amd64.AppImage"),
        kind="appimage",
        app_exe=Path("/tmp/.mount_x/bookai"),
        app_pid=1,
        own_pid=2,
        cache_dir=tmp_path,
        http=FakeHttp(),
        run=lambda cmd: 0,
        spawn=spawned.append,
        env={"APPIMAGE": "/home/c/Apps/bookai.AppImage"},
    )
    script = Path(spawned[0]).read_text()
    assert "'/home/c/Apps/bookai.AppImage'" in script


def test_install_rejects_wrong_kind(tmp_path: Path) -> None:
    with pytest.raises(updater.UpdateError):
        updater.install(
            CONFIG,
            _asset("x.rpm"),
            kind="source",
            app_exe=None,
            app_pid=1,
            own_pid=2,
            cache_dir=tmp_path,
            http=FakeHttp(),
            run=lambda c: 0,
            spawn=lambda p: None,
        )


def test_urllib_http_reads_json(monkeypatch: pytest.MonkeyPatch) -> None:
    class Resp(io.BytesIO):
        status = 200

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *a: object) -> None:
            return None

    monkeypatch.setattr(updater.urllib.request, "urlopen", lambda req, timeout: Resp(json.dumps({"a": 1}).encode()))
    assert updater.UrllibHttp().get_json("https://x", {}) == (200, {"a": 1})


def test_release_from_json_skips_drafts() -> None:
    data = _release_json()
    data["draft"] = True
    assert updater.release_from_json(data) is None


def test_release_dataclass_round_trip() -> None:
    release = updater.release_from_json(_release_json())
    assert isinstance(release, Release)
    assert release.version == "1.5.0"
    assert len(release.assets) == 5


def _procs(table: dict[int, tuple[int, str | None]]):  # type: ignore[no-untyped-def]
    """Faux ``ps`` : pid -> (ppid, exécutable)."""
    return lambda pid: (table[pid][0], Path(table[pid][1]) if table[pid][1] else None)


def test_app_process_skips_pyinstaller_bootloader() -> None:
    """Sidecar PyInstaller « onefile » : le parent direct est le chargeur, l'application est au-dessus."""
    backend = "/Applications/biblio.app/Contents/MacOS/biblio-backend"
    table = {
        68376: (68365, backend),  # chargeur PyInstaller, même exécutable que le sidecar
        68365: (1, "/Applications/biblio.app/Contents/MacOS/biblio-desktop"),
    }
    pid, exe = updater.app_process(ppid=68376, own_exe=Path(backend), info=_procs(table))
    assert pid == 68365
    assert exe == Path("/Applications/biblio.app/Contents/MacOS/biblio-desktop")


def test_app_process_direct_parent() -> None:
    table = {500: (1, "/usr/bin/biblio-desktop")}
    assert updater.app_process(ppid=500, own_exe=Path("/usr/bin/biblio-backend"), info=_procs(table)) == (
        500,
        Path("/usr/bin/biblio-desktop"),
    )


def test_app_process_stops_at_init() -> None:
    backend = "/opt/biblio/biblio-backend"
    table = {42: (1, backend), 1: (0, "/sbin/launchd")}
    pid, _ = updater.app_process(ppid=42, own_exe=Path(backend), info=_procs(table))
    assert pid == 42  # aucun ancêtre plausible : on garde le parent direct
