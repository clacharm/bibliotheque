"""Where the library lives on THIS machine, and paths written relative to it.

manifest.db is shared between machines, so every path of a library file in it is relative to the library folder
(`Informatique/Langages/Rust/Rust_Cookbook.epub`). Each machine says where that folder is: SSD, Dropbox folder, ...
Order of precedence: BIBLIO_LIBRARY (environment) > data/local.toml (never shared) > `library_root` of structure.toml.
A path outside the library (or an old absolute one) is kept as it is and still resolves, so nothing breaks half-way.
"""

import argparse
import os
import shutil
import sqlite3
import sys
import tomllib
from pathlib import Path


def data_dir() -> Path:
    return Path(os.environ.get("BIBLIO_DATA", "data"))


def structure_file() -> Path:
    return Path(os.environ.get("BIBLIO_STRUCTURE", "structure.toml"))


def local_file(data: Path | None = None) -> Path:
    return (data or data_dir()) / "local.toml"


def read_local(data: Path | None = None) -> dict:
    try:
        return tomllib.loads(local_file(data).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def source(data: Path | None = None, structure: Path | None = None) -> tuple[Path, str]:
    """The library folder and where the setting comes from: 'environnement', 'machine' or 'structure'."""
    if os.environ.get("BIBLIO_LIBRARY"):
        return Path(os.environ["BIBLIO_LIBRARY"]), "environnement"
    local = read_local(data).get("library_root")
    if local:
        return Path(local).expanduser(), "machine"
    cfg = tomllib.loads((structure or structure_file()).read_text(encoding="utf-8"))
    return Path(cfg["library_root"]).expanduser(), "structure"


def root(data: Path | None = None, structure: Path | None = None) -> Path:
    return source(data, structure)[0]


def set_root(path: Path, data: Path | None = None) -> None:
    """Remember the library folder of this machine (data/local.toml; the other keys are kept)."""
    set_local(data, library_root=str(path))


def set_local(data: Path | None = None, **values: str) -> None:
    """Write per-machine settings into data/local.toml, keeping the other keys."""
    data = data or data_dir()
    values = read_local(data) | values
    data.mkdir(parents=True, exist_ok=True)
    body = "".join(f'{k} = "{v}"\n' for k, v in values.items() if isinstance(v, str))
    local_file(data).write_text("# This machine only: not shared with the other computers\n" + body, encoding="utf-8")


def relative(path: str | Path, library: Path | None = None) -> str:
    """The path relative to the library folder; unchanged when it lies elsewhere."""
    p, base = Path(path), library or root()
    try:
        return p.relative_to(base).as_posix()
    except ValueError:
        return str(path)


def resolve(path: str | Path | None, library: Path | None = None) -> str | None:
    """The absolute path on this machine of a path stored in the manifest."""
    if path is None or path == "":
        return path  # type: ignore[return-value]
    p = Path(path)
    return str(p) if p.is_absolute() else str(Path(library or root()) / p)


def resolver(data: Path | None = None, structure: Path | None = None):
    """A function resolving stored paths; the library folder is only looked up when a relative path shows up."""
    cache: list[Path] = []

    def go(path: str | Path | None) -> str | None:
        if not path or Path(path).is_absolute():
            return path  # type: ignore[return-value]
        if not cache:
            cache.append(root(data, structure))
        return str(cache[0] / path)

    return go


def resolver_for(library: Path):
    """Same as `resolver`, for a library folder already known."""
    return lambda path: path if not path or Path(path).is_absolute() else str(library / path)


def migrate(data: Path, library: Path, dry_run: bool = True) -> dict:
    """Rewrite the library paths of manifest.db (files.dest, merged.dest, moves) relative to `library`."""
    man = sqlite3.connect(data / "manifest.db", timeout=120)
    prefix = str(library).rstrip("/") + "/"
    counts = {}
    for table, column in (("files", "dest"), ("merged", "dest"), ("moves", "src"), ("moves", "dst")):
        if not man.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone():
            continue
        n = man.execute(f"SELECT count(*) FROM {table} WHERE {column} LIKE ? ESCAPE '\\'", (_like(prefix),)).fetchone()[
            0
        ]
        counts[f"{table}.{column}"] = n
        if not dry_run:
            man.execute(
                f"UPDATE {table} SET {column} = substr({column}, ?) WHERE {column} LIKE ? ESCAPE '\\'",
                (len(prefix) + 1, _like(prefix)),
            )
    if not dry_run:
        man.commit()
    return counts


def _like(prefix: str) -> str:
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def main() -> int:
    parser = argparse.ArgumentParser(description="Make the library paths of manifest.db relative to the library folder")
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    library = root(args.data)
    print("Bibliothèque :", library)
    if args.apply:
        shutil.copy2(args.data / "manifest.db", args.data / "backup" / "manifest-before-relative.db")
    print(migrate(args.data, library, dry_run=not args.apply))
    return 0


if __name__ == "__main__":
    sys.exit(main())
