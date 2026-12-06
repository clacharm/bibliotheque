"""One version: the one of pyproject.toml, copied into the desktop files by scripts/sync_version.py."""

import json
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
COPIES = [
    "desktop/package.json",
    "desktop/package-lock.json",
    "desktop/src-tauri/tauri.conf.json",
    "desktop/src-tauri/Cargo.toml",
]


def _version(path: Path) -> str:
    if path.suffix == ".json":
        return str(json.loads(path.read_text(encoding="utf-8"))["version"])
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return str((data.get("project") or data.get("package"))["version"])


def test_every_copy_carries_the_pyproject_version():
    source = _version(REPO / "pyproject.toml")
    assert {rel: _version(REPO / rel) for rel in COPIES} == dict.fromkeys(COPIES, source), (
        "versions différentes : lancer `uv run python scripts/sync_version.py`"
    )


def test_the_lock_file_names_the_version_twice_and_both_follow():
    lock = json.loads((REPO / "desktop/package-lock.json").read_text(encoding="utf-8"))
    assert lock["version"] == lock["packages"][""]["version"] == _version(REPO / "pyproject.toml")
