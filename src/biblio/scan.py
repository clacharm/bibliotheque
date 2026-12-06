"""Step 1 - read-only inventory of every book file on the Mac.

Nothing is copied, moved or hashed here: the scan only writes
`data/inventory.csv` and `data/inventory_summary.md`.
"""

import argparse
import csv
import os
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

from biblio.manual_zip import EXT as MANUAL_ZIP
from biblio.manual_zip import ext_of

BOOK_EXTENSIONS = {".pdf", ".epub", ".mobi", ".azw3", ".djvu", ".cbz", ".cbr", ".chm", MANUAL_ZIP}  # not a plain .zip

# Directory names never worth descending into (code deps, caches, app bundles...).
SKIP_DIR_NAMES = {
    "node_modules",
    ".venv",
    "venv",
    "site-packages",
    ".git",
    "__pycache__",
    ".cache",
    "Caches",
    ".npm",
    ".cargo",
    ".rustup",
    ".gradle",
    ".m2",
    "Pods",
    "DerivedData",
    "CoreSimulator",
}
SKIP_DIR_SUFFIXES = (".app", ".framework", ".photoslibrary", ".xcodeproj", ".lproj")
# Absolute prefixes to skip (system, apps, destination drive).
SKIP_PREFIXES = (
    "/System",
    "/Library",
    "/Applications",
    "/private",
    "/usr",
    "/bin",
    "/sbin",
    "/opt",
    "/cores",
    "/dev",
    "/Volumes/Extreme SSD",
)

ICLOUD_PLACEHOLDER_SUFFIX = ".icloud"


def should_skip(path: str, name: str) -> bool:
    if name in SKIP_DIR_NAMES or name.endswith(SKIP_DIR_SUFFIXES):
        return True
    return path.startswith(SKIP_PREFIXES)


def classify(filename: str) -> tuple[str, bool] | None:
    """Return (extension, is_icloud_placeholder) or None if not a book file."""
    # Not-yet-downloaded iCloud files look like ".Book.pdf.icloud".
    if filename.startswith(".") and filename.endswith(ICLOUD_PLACEHOLDER_SUFFIX):
        real = filename[1 : -len(ICLOUD_PLACEHOLDER_SUFFIX)]
        ext = ext_of(real)
        return (ext, True) if ext in BOOK_EXTENSIONS else None
    ext = ext_of(filename)
    return (ext, False) if ext in BOOK_EXTENSIONS else None


def scan(roots: list[str], errors: list[str]):
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: errors.append(str(e))):
            dirnames[:] = [d for d in dirnames if not should_skip(os.path.join(dirpath, d), d)]
            for filename in filenames:
                found = classify(filename)
                if found is None:
                    continue
                ext, placeholder = found
                full = os.path.join(dirpath, filename)
                try:
                    st = os.stat(full)
                except OSError as exc:
                    errors.append(f"{full}: {exc}")
                    continue
                yield {
                    "path": full,
                    "name": filename,
                    "ext": ext,
                    "size": st.st_size,
                    "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                    "icloud_placeholder": int(placeholder),
                }


def write_summary(rows: list[dict], errors: list[str], out: Path) -> None:
    by_ext = Counter(r["ext"] for r in rows)
    by_top = Counter("/".join(Path(r["path"]).parts[:5]) for r in rows)
    size_names = Counter((r["name"].lower(), r["size"]) for r in rows)
    dupes = sum(c - 1 for c in size_names.values() if c > 1)
    total_gb = sum(r["size"] for r in rows) / 1e9
    lines = [
        "# Inventaire des livres",
        "",
        f"- Fichiers : **{len(rows)}** ({total_gb:.2f} Go)",
        f"- Doublons probables (meme nom + meme taille) : **{dupes}**",
        f"- Placeholders iCloud (non telecharges) : **{sum(r['icloud_placeholder'] for r in rows)}**",
        f"- Erreurs d'acces : **{len(errors)}**",
        "",
        "## Par extension",
        *(f"- `{ext}` : {n}" for ext, n in by_ext.most_common()),
        "",
        "## Par repertoire (top 30)",
        *(f"- `{p}` : {n}" for p, n in by_top.most_common(30)),
    ]
    if errors:
        lines += ["", "## Erreurs (30 premieres)", *(f"- {e}" for e in errors[:30])]
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("roots", nargs="*", default=[str(Path.home()), "/Users/Shared"])
    parser.add_argument("--out", type=Path, default=Path("data"))
    args = parser.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    rows = sorted(scan(args.roots, errors), key=lambda r: r["path"])

    with (args.out / "inventory.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]) if rows else ["path"])
        writer.writeheader()
        writer.writerows(rows)
    write_summary(rows, errors, args.out / "inventory_summary.md")
    print(f"{len(rows)} fichiers, {len(errors)} erreurs -> {args.out}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
