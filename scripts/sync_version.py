#!/usr/bin/env python3
"""Recopie la version de pyproject.toml (seul endroit à modifier) dans les fichiers qui en ont une copie.

desktop/package.json, desktop/src-tauri/tauri.conf.json et desktop/src-tauri/Cargo.toml.
Le paquet Python lit déjà sa version dans les métadonnées installées (biblio.__version__).
Lancé par build-desktop.sh avant chaque construction ; un test vérifie que tout concorde.

Usage : uv run python scripts/sync_version.py [--root <dépôt>]
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path

# fichier -> motif de SA ligne de version (première occurrence seulement : pas celles des dépendances)
COPIES = {
    "desktop/package.json": r'(?m)^(  "version"\s*:\s*")[^"]+(")',
    "desktop/src-tauri/tauri.conf.json": r'(?m)^(  "version"\s*:\s*")[^"]+(")',
    "desktop/src-tauri/Cargo.toml": r'(?m)^(version\s*=\s*")[^"]+(")',
    # the lock file names the package twice (top level and packages[""]); npm rewrites both at build time
    "desktop/package-lock.json": r'("name": "bibliotheque-desktop",\s*"version"\s*:\s*")[^"]+(")',
}
# how many version lines each file holds (1 when not listed)
OCCURRENCES = {"desktop/package-lock.json": 2}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    root = parser.parse_args(argv).root
    version = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    for rel, pattern in COPIES.items():
        path = root / rel
        text = path.read_text(encoding="utf-8")
        expected = OCCURRENCES.get(rel, 1)
        new, count = re.subn(pattern, rf"\g<1>{version}\g<2>", text, count=expected)
        if count != expected:
            print(f"ligne de version introuvable dans {rel}", file=sys.stderr)
            return 1
        if new != text:
            path.write_text(new, encoding="utf-8")
            print(f"  {rel} -> {version}")
    print(f"version {version}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
