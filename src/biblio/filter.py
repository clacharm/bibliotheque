"""Step 1b - apply the include/exclude lists of config.toml (copy of config.example.toml) to the raw inventory.

Reads data/inventory.csv, writes data/inventory_filtered.csv and
data/filter_report.md (per-directory ranking, to help tune the lists).
"""

import argparse
import csv
import re
import sys
import tomllib
import unicodedata
from collections import defaultdict
from pathlib import Path


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def expand(paths: list[str]) -> tuple[str, ...]:
    return tuple(nfc(str(Path(p).expanduser())) for p in paths)


def under(path: str, prefixes: tuple[str, ...]) -> bool:
    path = nfc(path)  # disk names may be decomposed (e + accent), config paths are composed
    return any(path == p or path.startswith(p.rstrip("/") + "/") for p in prefixes)


def keep(row: dict, cfg: dict, include: tuple[str, ...], exclude: tuple[str, ...]) -> bool:
    path = row["path"]
    if under(path, exclude) or any(re.search(rx, path) for rx in cfg.get("exclude_regex", [])):
        return False
    if include and not under(path, include):
        return False
    min_size = cfg["min_size_pdf"] if row["ext"] == ".pdf" else cfg["min_size_other"]
    if row["ext"] not in cfg["extensions"] or int(row["size"]) < min_size:
        return False
    name = row["name"].lower()
    return not any(s in name for s in cfg["exclude_name_contains"])


def write_report(kept: list[dict], dropped: int, out: Path) -> None:
    stats: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in kept:
        d = "/".join(Path(r["path"]).parts[:6])
        stats[d][0] += 1
        stats[d][1] += int(r["size"])
    ranked = sorted(stats.items(), key=lambda kv: -kv[1][0])
    lines = [
        "# Rapport de filtrage",
        "",
        f"- Gardes : **{len(kept)}** ({sum(int(r['size']) for r in kept) / 1e9:.2f} Go)",
        f"- Ecartes : **{dropped}**",
        "",
        "## Repertoires restants (top 80) - a ajouter a `exclude` si ce ne sont pas des livres",
        "",
        "| Repertoire | Fichiers | Taille moy. (Mo) |",
        "|---|---:|---:|",
        *(f"| `{d}` | {n} | {s / n / 1e6:.1f} |" for d, (n, s) in ranked[:80]),
    ]
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--data", type=Path, default=Path("data"))
    args = parser.parse_args()

    cfg = tomllib.loads(args.config.read_text(encoding="utf-8"))
    include, exclude = expand(cfg["include"]), expand(cfg["exclude"])

    with (args.data / "inventory.csv").open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        fields = reader.fieldnames or []
        rows = list(reader)

    kept = [r for r in rows if keep(r, cfg, include, exclude)]
    with (args.data / "inventory_filtered.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(kept)
    write_report(kept, len(rows) - len(kept), args.data / "filter_report.md")
    print(f"{len(kept)} gardes / {len(rows)} ({len(rows) - len(kept)} ecartes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
