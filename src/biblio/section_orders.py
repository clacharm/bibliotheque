"""Record the reading order of manuals split by section code (Nissan), so that no PDF has to be opened to find it.

  --from-names   the folders already organised: their copies are named "NN-CODE.pdf" (00-Sommaire, 01-GI...)
  --from-csv F   orders established by hand: a CSV with the columns rel_dir, code, pos
                 (rel_dir = "Nissan manuels constructeur/K12/data/06k12f-396", code = original file name without
                 extension, FWD for the table of contents, pos = place in the manual)
  --apply        write them into manifest.db (table section_orders); by default only show what would be recorded

The app (build_db, organize, bundle_manuals) then groups those folders in that order, whatever their size.
"""

import argparse
import csv
import sqlite3
import sys
from pathlib import Path

from biblio import libpath, multipart
from biblio.build_db import _group_config


def from_csv(path: Path) -> dict[str, dict[str, int]]:
    orders: dict[str, dict[str, int]] = {}
    with path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            orders.setdefault(row["rel_dir"], {})[row["code"].upper()] = int(row["pos"])
    return orders


def from_names(man: sqlite3.Connection, library: Path, structure: Path) -> dict[str, dict[str, int]]:
    roots, section_roots = _group_config(structure)
    parts = multipart.load_parts(man, tuple({*roots, *section_roots}), libpath.resolver_for(library))
    return multipart.orders_from_names(parts, section_roots)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", type=Path, default=libpath.data_dir())
    parser.add_argument("--structure", type=Path, default=libpath.structure_file())
    parser.add_argument("--library", type=Path, help="dossier de la bibliothèque (sinon celui de cette machine)")
    parser.add_argument("--from-names", action="store_true", help="dossiers déjà rangés (NN-CODE.pdf)")
    parser.add_argument("--from-csv", type=Path, help="CSV rel_dir, code, pos")
    parser.add_argument("--apply", action="store_true", help="écrire dans manifest.db")
    args = parser.parse_args(argv)
    library = args.library or libpath.root(args.data, args.structure)
    man = sqlite3.connect(args.data / "manifest.db", timeout=60)
    orders: dict[str, dict[str, int]] = {}
    if args.from_names:
        orders.update(from_names(man, library, args.structure))
    if args.from_csv:
        orders.update(from_csv(args.from_csv))  # an order given by hand wins over one read from the names
    for rel_dir, positions in sorted(orders.items()):
        codes = " ".join(c for c, _ in sorted(positions.items(), key=lambda cp: cp[1]))
        print(f"{rel_dir} : {codes}")
    if args.apply:
        for rel_dir, positions in orders.items():
            multipart.save_order(man, rel_dir, positions)
    verb = "enregistrés" if args.apply else "à enregistrer (relancer avec --apply)"
    print(f"{len(orders)} dossiers {verb}")
    man.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
