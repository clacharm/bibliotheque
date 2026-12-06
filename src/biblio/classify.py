"""Step 4 - propose a library category for every copied book.

Reads the rules of structure.toml, fills the `classification` table of
data/manifest.db and writes data/classification_report.md. Nothing is moved:
proposals stay in status 'proposed' until accepted (UI) and applied by a later step.
"""

import argparse
import re
import sqlite3
import sys
import tomllib
import unicodedata
import zipfile
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree

from biblio import libpath

SCHEMA = """
CREATE TABLE IF NOT EXISTS classification (
    path TEXT PRIMARY KEY,          -- original path, key of files
    category TEXT NOT NULL,
    author TEXT,
    title TEXT,
    source TEXT NOT NULL,           -- rule | default
    status TEXT NOT NULL DEFAULT 'proposed'  -- proposed | accepted | moved
);
"""

NS = {
    "c": "urn:oasis:names:tc:opendocument:xmlns:container",
    "opf": "http://www.idpf.org/2007/opf",
    "dc": "http://purl.org/dc/elements/1.1/",
}


def epub_metadata(path: str) -> tuple[str | None, str | None]:
    """Return (author, title) from the OPF of an EPUB, or (None, None)."""
    try:
        with zipfile.ZipFile(path) as zf:
            container = ElementTree.fromstring(zf.read("META-INF/container.xml"))
            opf_path = container.find(".//c:rootfile", NS).get("full-path")  # type: ignore[union-attr]
            opf = ElementTree.fromstring(zf.read(opf_path))
    except (OSError, KeyError, AttributeError, zipfile.BadZipFile, ElementTree.ParseError):
        return None, None
    creator = opf.find(".//dc:creator", NS)
    title = opf.find(".//dc:title", NS)
    return (
        creator.text.strip() if creator is not None and creator.text else None,
        title.text.strip() if title is not None and title.text else None,
    )


def clean_author(raw: str) -> str:
    """'Christie_ Agatha' -> 'Christie, Agatha'; strip path-unsafe characters."""
    # Folders like "Alexandra Adornetto - Halo - 1" hold author - series - volume: keep the author.
    name = raw.split(" - ")[0].replace("_ ", ", ").replace("/", "-").strip(" .")
    return re.sub(r"\s+", " ", name) or "Auteur-inconnu"


def clean_segment(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("manuels constructeur", "")).strip(" .")


class Classifier:
    def __init__(self, cfg: dict):
        self.unsorted = cfg["unsorted"]
        self.buckets = cfg.get("alpha_buckets", [])
        self.rules = [
            (
                re.compile(r.get("pattern", ""), re.I),
                re.compile(r["name_pattern"], re.I) if "name_pattern" in r else None,
                r,
            )
            for r in cfg["rule"]
        ]
        self.keywords = {
            name: [(label, re.compile(rx, re.I)) for label, rx in table.items()]
            for name, table in cfg.get("keywords", {}).items()
        }

    def classify(self, path: str, name: str, ext: str) -> tuple[str, str | None, str]:
        # macOS stores many names decomposed ("e" + accent); rules are written with composed letters.
        path, name = unicodedata.normalize("NFC", path), unicodedata.normalize("NFC", name)
        for rx, name_rx, rule in self.rules:
            if "ext" in rule and ext not in rule["ext"]:
                continue
            name_match = name_rx.search(name) if name_rx else None
            if name_rx and not name_match:
                continue
            m = rx.search(path)
            if not m:
                continue
            found = {**m.groupdict(), **(name_match.groupdict() if name_match else {})}
            groups = {k: clean_segment(v) for k, v in found.items() if v}
            if len(groups.get("series", "")) > 4 and groups["series"].isupper():
                groups["series"] = groups["series"].title()  # "THORGAL" -> "Thorgal"
            category = self.bucketed(rule["category"].format(**groups))
            if "keywords" in rule:
                category += "/" + self._keyword(rule["keywords"], name)
            author = clean_author(rule["author"].format(**groups)) if "author" in rule else None
            return category, author, "rule"
        return self.unsorted, None, "default"

    def bucketed(self, category: str) -> str:
        """Insert an alphabetical box (e.g. "A-C") under a crowded shelf: Auto/Manuels-constructeurs/Fiat -> .../D-L/Fiat."""
        for bucket in self.buckets:
            prefix = bucket["prefix"].rstrip("/") + "/"
            if not category.startswith(prefix):
                continue
            name = category[len(prefix) :].split("/")[0]
            letter = unicodedata.normalize("NFD", name)[:1].upper()
            for label in bucket["ranges"]:
                low, _, high = label.partition("-")
                if low <= letter <= (high or low):
                    return f"{prefix}{label}/{category[len(prefix) :]}"
        return category

    def _keyword(self, table: str, name: str) -> str:
        for label, rx in self.keywords[table]:
            if rx.search(name):
                return label
        return "Divers"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("structure.toml"))
    parser.add_argument("--data", type=Path, default=Path("data"))
    args = parser.parse_args()

    clf = Classifier(tomllib.loads(args.config.read_text(encoding="utf-8")))
    db = sqlite3.connect(args.data / "manifest.db", timeout=120)
    db.executescript(SCHEMA)

    rows = db.execute("SELECT path, name, ext, dest FROM files WHERE status = 'copied'").fetchall()
    out, stats = [], Counter()
    for path, name, ext, dest in rows:
        category, author, source = clf.classify(path, name, ext)
        title = None
        if ext == ".epub" and dest and category.startswith("Romans"):
            meta_author, title = epub_metadata(libpath.resolve(dest))
            if author is None and meta_author:
                author = clean_author(meta_author)
        out.append((path, category, author, title, source))
        stats[category.split("/")[0] if category != clf.unsorted else clf.unsorted] += 1

    db.executemany(
        "INSERT INTO classification(path, category, author, title, source) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(path) DO UPDATE SET category=excluded.category, author=excluded.author, "
        "title=excluded.title, source=excluded.source WHERE classification.status = 'proposed'",
        out,
    )
    db.commit()

    sub = Counter(r[1] for r in out)
    lines = [
        "# Classement propose",
        "",
        f"- Livres classes : **{len(out)}**",
        f"- Non classes (`{clf.unsorted}`) : **{stats[clf.unsorted]}**",
        "",
        "## Par categorie principale",
        *(f"- {k} : {n}" for k, n in stats.most_common()),
        "",
        "## Par sous-categorie (top 60)",
        *(f"- `{k}` : {n}" for k, n in sub.most_common(60)),
    ]
    (args.data / "classification_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"{len(out)} proposes, {stats[clf.unsorted]} non classes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
