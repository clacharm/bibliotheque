"""Turn the manuals split into several PDF files into one `.manuel.zip` each (format pdfbundle).

  --dry-run (default)   list every group of files that would become one archive, with its place, its files in
                        reading order, its size and its state; writes data/bundle_manuals_report.md and .csv.
                        Reads manifest.db, file names and sizes only: no PDF is opened (the library may be online-only
                        in Dropbox, where opening a file downloads it).
  --apply               pack each ready group, verify the archive, record it in manifest.db (tables `bundles` and
                        `bundled`): library.db then shows the archive instead of the chapters. The originals stay.
                        Idempotent and resumable (an archive packed but not recorded is checked, then recorded).
  --remove-originals    delete the chapter files that a verified archive holds (a separate, explicit step).

The groups are those of the app (multipart.group_parts with the roots of structure.toml). A manual split by section
code (Nissan) is ordered by the numbers the organiser gave its files (`01-GI.pdf`...), which follow its table of
contents; a folder never organised has no known order without reading its PDFs, so it is reported and left alone.
"""

import argparse
import csv
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from pdfbundle import Bundle, BundleError, pack

from biblio import libpath, manual_zip, multipart
from biblio.build_db import _group_config
from biblio.merge_manuals import sha1_of
from biblio.organize import clean_file_name, target_dir

SCOPE = "Auto/"
REPORT = "bundle_manuals_report"
ORGANISED = multipart.NUMBERED  # "07-BR.pdf", given by organize


@dataclass
class Plan:
    rel_dir: str
    kind: str  # "chapitres" (numbered or named pieces) | "sections" (section codes, Nissan)
    title: str
    category: str
    parts: list[multipart.Part]
    target: Path
    make: str | None = None
    model: str | None = None
    in_scope: bool = True
    missing: list[str] = field(default_factory=list)  # not copied yet (no copy, or its fingerprint is unknown)
    absent: list[str] = field(default_factory=list)  # copied, but the file is not on the disk now
    changed: list[str] = field(default_factory=list)  # on the disk with another size than the copy inventoried
    duplicate_of: str | None = None
    merged: str | None = None  # the merged PDF made by merge_manuals
    bundled: str | None = None  # the archive already made

    @property
    def size(self) -> int:
        return sum(p.size for p in self.parts)

    @property
    def status(self) -> str:
        if self.bundled:
            return "déjà en archive"
        if self.duplicate_of:
            return "doublon"
        if self.missing:
            return "incomplet"
        if self.absent or self.changed:
            return "fichiers absents"
        if self.merged:
            return "déjà fusionné"
        return "prêt"


@dataclass
class Unordered:
    rel_dir: str
    files: int
    size: int


def section_groups_by_name(
    parts: list[multipart.Part], roots: tuple[str, ...], orders: dict[str, dict[str, int]] | None = None
) -> tuple[dict[str, list[multipart.Part]], list[Unordered]]:
    """multipart.section_groups without opening a PDF: the order is the one the organiser wrote in the file names.
    A folder whose order is recorded (section_orders) counts whatever its size (Y61 supplements, amendments)."""
    groups, unordered = {}, []
    for rel_dir, files in sorted(multipart.section_dirs(parts, roots).items()):
        recorded = bool(orders) and rel_dir in orders  # type: ignore[operator]
        if not recorded and (
            len(files) < multipart.MIN_SECTIONS
            or sum(multipart.is_chapter(p.name) for p in files) >= multipart.MIN_CHAPTERS
        ):
            continue
        numbered = [(ORGANISED.match(Path(p.dest).name) if p.dest else None, p) for p in files]
        if not all(m for m, _ in numbered):
            unordered.append(Unordered(rel_dir, len(files), sum(p.size for p in files)))
            continue
        ordered = sorted(numbered, key=lambda mp: (int(mp[0]["n"]), mp[1].name))  # type: ignore[index]
        for m, p in ordered:
            label = m["label"]  # type: ignore[index]
            p.heading = "Sommaire" if label.lower() == "sommaire" else multipart.stem_of(p.name).upper()
        groups[rel_dir] = [p for _, p in ordered]
    return groups, unordered


def known(man: sqlite3.Connection, table: str) -> dict[str, str]:
    return dict(man.execute(f"SELECT rel_dir, dest FROM {table}")) if manual_zip.has_table(man, table) else {}


def plan(
    man: sqlite3.Connection, library: Path, structure: Path, scope: str = SCOPE, only: set[str] | None = None
) -> tuple[list[Plan], list[Unordered]]:
    """Every group of files that makes one manual, as an archive to write (nothing is read but names and sizes).
    `only`: the groups (rel_dir) to keep in scope, the others are only counted."""
    res = libpath.resolver_for(library)
    roots, section_roots = _group_config(structure)
    parts = multipart.load_parts(man, tuple({*roots, *section_roots}), res)
    orders = multipart.load_orders(man)
    groups: dict[str, tuple[str, list[multipart.Part]]] = {
        k: ("chapitres", v) for k, v in multipart.group_parts(parts, roots, orders).items()
    }
    by_name, unordered = section_groups_by_name(parts, section_roots, orders)
    groups.update({k: ("sections", v) for k, v in by_name.items()})
    twins = multipart.duplicate_groups({k: v for k, (_, v) in groups.items()})
    firsts = {frozenset(p.sha1 for p in v): k for k, (_, v) in sorted(groups.items()) if k not in twins}
    merged, bundles = known(man, "merged"), known(man, "bundles")
    plans = []
    for rel_dir, (kind, files) in sorted(groups.items()):
        category = multipart.group_category(man, files)
        title = multipart.title_of(rel_dir)
        pieces = multipart.title_pieces(rel_dir)
        p = Plan(
            rel_dir=rel_dir,
            kind=kind,
            title=title,
            category=category,
            parts=files,
            target=target_dir(library, category, None) / clean_file_name(title + manual_zip.EXT),
            make=pieces[0] if pieces else None,
            model=pieces[1] if len(pieces) > 1 else None,
            in_scope=f"{category}/".startswith(scope) and (only is None or rel_dir in only),
            duplicate_of=firsts.get(frozenset(f.sha1 for f in files)) if rel_dir in twins else None,
            merged=merged.get(rel_dir),
            bundled=bundles.get(rel_dir),
        )
        for f in files:
            if not (f.dest and f.sha1):
                p.missing.append(f.name)
                continue
            try:
                size = Path(f.dest).stat().st_size  # metadata only: an online-only file is not downloaded
            except OSError:
                p.absent.append(f.name)
                continue
            if size != f.size:
                p.changed.append(f.name)
        plans.append(p)
    return plans, unordered


# ---------------------------------------------------------------- report
STATES = (
    "États : *prêt* (sera mis en archive par `--apply`) ; *déjà fusionné* (un PDF fusionné existe : laissé, sauf "
    "`--include-merged`) ; *incomplet* (des chapitres pas encore copiés) ; *fichiers absents* (copie introuvable "
    "sur le disque, ou de taille différente) ; *doublon* (le même manuel rangé ailleurs) ; *déjà en archive*."
)


def summary(plans: list[Plan], unordered: list[Unordered]) -> dict:
    inside = [p for p in plans if p.in_scope]
    states = Counter(p.status for p in inside)
    return {
        "groupes": len(inside),
        "fichiers": sum(len(p.parts) for p in inside),
        "octets": sum(p.size for p in inside),
        "etats": dict(states),
        "chapitres": sum(p.kind == "chapitres" for p in inside),
        "sections": sum(p.kind == "sections" for p in inside),
        "hors_perimetre": len(plans) - len(inside),
        "sections_sans_ordre": len(unordered),
        "deja_fusionnes": sum(bool(p.merged) for p in inside),  # whatever their state (their chapters may be absent)
        "incomplets": sum(bool(p.missing) for p in inside),
        "doublons": sum(bool(p.duplicate_of) for p in inside),
        "pret_octets": sum(p.size for p in inside if p.status == "prêt"),
    }


def gb(n: int) -> str:
    return f"{n / 1e9:.2f} Go"


def csv_rows(plans: list[Plan], library: Path) -> list[dict]:
    return [
        {
            "groupe": p.rel_dir,
            "type": p.kind,
            "titre": p.title,
            "rayon": p.category,
            "archive": libpath.relative(p.target, library),
            "etat": p.status,
            "nb_fichiers": len(p.parts),
            "octets": p.size,
            "manquants": " | ".join(p.missing),
            "absents": " | ".join(p.absent),
            "modifies": " | ".join(p.changed),
            "doublon_de": p.duplicate_of or "",
            "pdf_fusionne": p.merged or "",
            "archive_existante": p.bundled or "",
            "fichiers": " | ".join(f.name for f in p.parts),
            "libelles": " | ".join(f.label for f in p.parts),
        }
        for p in plans
        if p.in_scope
    ]


def write_report(
    plans: list[Plan], unordered: list[Unordered], library: Path, data: Path, scope: str
) -> tuple[Path, Path]:
    rows = csv_rows(plans, library)
    out_csv, out_md = data / f"{REPORT}.csv", data / f"{REPORT}.md"
    with out_csv.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]) if rows else ["groupe"])
        writer.writeheader()
        writer.writerows(rows)
    s = summary(plans, unordered)
    lines = [
        "# Manuels en plusieurs fichiers : passage au format .manuel.zip (simulation)",
        "",
        f"Bibliothèque : `{library}` ; périmètre : rayons `{scope}*`. Rien n'a été lu ni écrit dans les PDF.",
        "",
        (
            f"- Manuels (groupes de fichiers) : **{s['groupes']}** ({s['chapitres']} en chapitres, "
            f"{s['sections']} en sections), **{s['fichiers']}** fichiers, **{gb(s['octets'])}**"
        ),
        *(f"- {state} : **{n}**" for state, n in sorted(s["etats"].items())),
        (
            f"- Déjà fusionnés en un PDF (merge_manuals) : {s['deja_fusionnes']} ; incomplets : {s['incomplets']} ; "
            f"doublons : {s['doublons']} ; prêts : {gb(s['pret_octets'])}"
        ),
        f"- Hors périmètre (autres rayons) : {s['hors_perimetre']}",
        f"- Dossiers à sections sans ordre connu (jamais rangés, laissés tels quels) : {s['sections_sans_ordre']}",
        "",
        STATES,
        "",
        "| Manuel | État | Fichiers | Taille | Archive proposée |",
        "|---|---|---:|---:|---|",
        *(
            f"| {r['groupe']} | {r['etat']} | {r['nb_fichiers']} | {r['octets'] / 1e6:.1f} Mo | `{r['archive']}` |"
            for r in rows
        ),
        "",
        "## Ordre de lecture",
        "",
    ]
    for p in (p for p in plans if p.in_scope):
        extra = []
        if p.missing:
            extra.append(f"manquants : {', '.join(p.missing)}")
        if p.absent:
            extra.append(f"absents du disque : {', '.join(p.absent)}")
        if p.changed:
            extra.append(f"taille différente : {', '.join(p.changed)}")
        if p.duplicate_of:
            extra.append(f"doublon de {p.duplicate_of}")
        if p.merged:
            extra.append(f"PDF fusionné : `{p.merged}`")
        lines += [
            f"### {p.title} ({p.status})",
            "",
            f"`{p.rel_dir}` → `{libpath.relative(p.target, library)}`" + (f" ; {' ; '.join(extra)}" if extra else ""),
            "",
            ", ".join(f"{f.name} ({f.label})" if f.label != multipart.stem_of(f.name) else f.name for f in p.parts),
            "",
        ]
    if unordered:
        lines += ["## Dossiers à sections sans ordre connu", ""]
        lines += [f"- `{u.rel_dir}` : {u.files} fichiers, {u.size / 1e6:.1f} Mo" for u in unordered]
    out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_md, out_csv


# ---------------------------------------------------------------- apply
def record(man: sqlite3.Connection, p: Plan, target: Path, library: Path, twins: list[Plan]) -> None:
    """The archive and, for each original file (and the same files inventoried in a twin folder), where it now is."""
    with Bundle(target) as bundle:
        meta = manual_zip.read_meta(target)
        inside = {part.sha1: part.file for part in bundle.parts}
    sha = sha1_of(target)
    man.execute(
        "INSERT OR REPLACE INTO bundles VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))",
        (p.rel_dir, p.title, p.category, libpath.relative(target, library), sha, target.stat().st_size, len(p.parts)),
    )
    for group in (p, *twins):
        man.executemany(
            "INSERT OR REPLACE INTO bundled(path, sha1, rel_dir, part_file) VALUES (?, ?, ?, ?)",
            [(f.path, f.sha1, p.rel_dir, inside[f.sha1]) for f in group.parts if f.sha1 in inside],
        )
    man.execute("INSERT OR REPLACE INTO bundle_meta(sha1, meta) VALUES (?, ?)", (sha, json.dumps(meta)))
    man.commit()


def check(target: Path, p: Plan) -> list[str]:
    """What is wrong with an archive of this manual: sections in another order, or damaged."""
    try:
        with Bundle(target) as bundle:
            if [part.sha1 for part in bundle.parts] != [f.sha1 for f in p.parts]:
                return ["les sections ne sont pas celles du manuel (empreinte différente du manifeste)"]
            return bundle.verify()
    except BundleError as exc:
        return [str(exc)]


def pack_group(p: Plan) -> list[str]:
    """Write the archive (the sections keep their original names), then read it back; [] when it is sound."""
    with tempfile.TemporaryDirectory(prefix="bundle-") as tmp:
        sources: list[tuple[Path, str]] = []
        for i, f in enumerate(p.parts):
            link = Path(tmp) / f"{i:03d}" / f.name  # a link: the PDF is read once, by pack, straight into the zip
            link.parent.mkdir()
            os.symlink(f.dest, link)  # type: ignore[arg-type]
            sources.append((link, f.label))
        try:
            pack(sources, p.target, title=p.title, make=p.make, model=p.model, source="bibliotheque",
                 extra={"rel_dir": p.rel_dir, "category": p.category})  # fmt: skip
        except (BundleError, OSError) as exc:
            return [str(exc)]
    problems = check(p.target, p)
    if problems:
        p.target.unlink(missing_ok=True)  # never leave an archive that does not hold exactly the manual
    return problems


def apply(
    man: sqlite3.Connection, plans: list[Plan], library: Path, include_merged: bool = False, limit: int | None = None
) -> dict:
    man.executescript(manual_zip.BUNDLES_SCHEMA + manual_zip.META_SCHEMA)
    stats: Counter = Counter({"packed": 0, "recovered": 0, "already": 0, "failed": 0, "skipped": 0})
    messages: list[str] = []
    twins_of: dict[str, list[Plan]] = {}
    for p in plans:
        if p.duplicate_of:
            twins_of.setdefault(p.duplicate_of, []).append(p)
    for p in plans:
        if limit and stats["packed"] + stats["recovered"] >= limit:
            break
        if not p.in_scope or p.duplicate_of:
            continue
        if p.bundled:
            stats["already"] += 1
            continue
        if p.status != "prêt" and not (include_merged and p.status == "déjà fusionné"):
            stats["skipped"] += 1
            continue
        if p.target.exists():  # an earlier run packed it and stopped before writing it down, or a foreign file
            problems = check(p.target, p)
            if problems:
                stats["failed"] += 1
                messages.append(f"{p.rel_dir} : {p.target} existe déjà et n'est pas ce manuel ({problems[0]})")
                continue
            record(man, p, p.target, library, twins_of.get(p.rel_dir, []))
            stats["recovered"] += 1
            continue
        problems = pack_group(p)
        if problems:
            stats["failed"] += 1
            messages.append(f"{p.rel_dir} : {'; '.join(problems[:3])}")
            continue
        record(man, p, p.target, library, twins_of.get(p.rel_dir, []))
        stats["packed"] += 1
        messages.append(f"{p.rel_dir} : {len(p.parts)} fichiers -> {p.target}")
    return {**stats, "messages": messages}


# ---------------------------------------------------------------- removal of the originals
def aside_path(copy: Path, library: Path, move_to: Path) -> Path:
    """Where an original goes when it is moved aside: same path as in the library, under `move_to`
    (a copy kept outside the library, e.g. on the external disk, goes under `move_to/hors-bibliotheque/`)."""
    try:
        return move_to / copy.relative_to(library)
    except ValueError:
        return move_to / "hors-bibliotheque" / copy.name


def remove_originals(
    man: sqlite3.Connection,
    library: Path,
    limit: int | None = None,
    move_to: Path | None = None,
    only: set[str] | None = None,
) -> dict:
    """Delete the chapter files held by a sound archive, or move them to `move_to` keeping their place in the library.
    A file also used by a book outside the archive is kept. `only`: the archives (rel_dir) to handle."""
    man.executescript(manual_zip.BUNDLES_SCHEMA)
    res = libpath.resolver_for(library)
    stats: Counter = Counter({"removed": 0, "kept": 0, "failed": 0})
    messages: list[str] = []
    archives = man.execute(
        "SELECT b.rel_dir, b.dest FROM bundles b WHERE EXISTS"
        " (SELECT 1 FROM bundled d WHERE d.rel_dir = b.rel_dir AND d.removed_at IS NULL) ORDER BY b.rel_dir"
    ).fetchall()
    archives = [a for a in archives if only is None or a[0] in only]
    inside_any = manual_zip.bundled_paths(man)
    for done, (rel_dir, dest) in enumerate(archives):
        if limit and done >= limit:
            break
        archive = Path(res(dest))
        try:
            with Bundle(archive) as bundle:
                problems = bundle.verify()  # every section read back against its fingerprint
                held = {p.sha1 for p in bundle.parts}
        except BundleError as exc:
            problems, held = [str(exc)], set()
        if problems:
            stats["failed"] += 1
            messages.append(f"{rel_dir} : archive abîmée, originaux gardés ({problems[0]})")
            continue
        rows = man.execute(
            "SELECT d.path, d.sha1, f.dest, f.size FROM bundled d JOIN files f ON f.path = d.path"
            " WHERE d.rel_dir = ? AND d.removed_at IS NULL",
            (rel_dir,),
        ).fetchall()
        for path, sha, stored, size in rows:
            if sha not in held:
                stats["failed"] += 1
                messages.append(f"{rel_dir} : {Path(path).name} n'est pas dans l'archive, gardé")
                continue
            if stored is None:  # inventoried as a duplicate: its copy is another row's, handled with that row
                man.execute("UPDATE bundled SET removed_at = datetime('now') WHERE path = ?", (path,))
                continue
            users = {
                r[0]
                for r in man.execute(
                    "SELECT path FROM files WHERE dest = ? OR dup_of IN (SELECT path FROM files WHERE dest = ?)",
                    (stored, stored),
                )
            }
            if users - inside_any:
                stats["kept"] += 1
                messages.append(f"{rel_dir} : {Path(path).name} sert aussi à un autre livre, gardé")
                continue
            copy = Path(res(stored))
            try:
                if copy.is_file():
                    if copy.stat().st_size != size:
                        stats["kept"] += 1
                        messages.append(f"{rel_dir} : {copy.name} a changé depuis la copie, gardé")
                        continue
                    if move_to is None:
                        copy.unlink()
                    else:
                        target = aside_path(copy, library, move_to)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        if target.exists():
                            raise OSError(f"{target} existe déjà")
                        shutil.move(copy, target)
                    stats["removed"] += 1
            except OSError as exc:
                stats["failed"] += 1
                messages.append(f"{rel_dir} : {copy.name} : {exc}")
                continue
            man.execute("UPDATE bundled SET removed_at = datetime('now') WHERE path = ?", (path,))
        man.commit()
        folder_of = {Path(res(r[2])).parent for r in rows if r[2]}  # where the copies were in the library
        for folder in folder_of:  # the folder of a section-coded manual, empty once its sections are gone
            try:
                if library in folder.parents and not any(c for c in folder.iterdir() if c.name != ".DS_Store"):
                    (folder / ".DS_Store").unlink(missing_ok=True)
                    folder.rmdir()
            except OSError:
                pass
    return {**stats, "messages": messages}


# ---------------------------------------------------------------- command line
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="simulation (par défaut)")
    mode.add_argument("--apply", action="store_true", help="écrire les archives et les noter dans manifest.db")
    mode.add_argument("--remove-originals", action="store_true", help="supprimer les fichiers mis en archive")
    parser.add_argument(
        "--move-to", type=Path, help="avec --remove-originals : déplacer les originaux dans ce dossier (même structure)"
    )
    parser.add_argument("--data", type=Path, default=libpath.data_dir())
    parser.add_argument("--structure", type=Path, default=libpath.structure_file())
    parser.add_argument("--library", type=Path, help="dossier de la bibliothèque (sinon celui de cette machine)")
    parser.add_argument("--scope", default=SCOPE, help=f"rayons concernés (préfixe, par défaut {SCOPE})")
    parser.add_argument("--include-merged", action="store_true", help="aussi les manuels déjà fusionnés en un PDF")
    parser.add_argument("--limit", type=int, help="au plus N manuels (essai)")
    parser.add_argument(
        "--only", action="append", metavar="GROUPE", help="seulement ce manuel (colonne groupe du rapport ; répétable)"
    )
    args = parser.parse_args(argv)
    only = set(args.only) if args.only else None
    library = args.library or libpath.root(args.data, args.structure)
    db = args.data / "manifest.db"
    if args.remove_originals:
        man = sqlite3.connect(db, timeout=60)
        result = remove_originals(man, library, args.limit, args.move_to, only)
    else:
        man = sqlite3.connect(db, timeout=60) if args.apply else sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        plans, unordered = plan(man, library, args.structure, args.scope, only)
        if not args.apply:
            md, out = write_report(plans, unordered, library, args.data, args.scope)
            s = summary(plans, unordered)
            states = ", ".join(f"{k} {v}" for k, v in sorted(s["etats"].items()))
            print(f"Simulation : {s['groupes']} manuels en plusieurs fichiers sous {args.scope} "
                  f"({s['chapitres']} en chapitres, {s['sections']} en sections), {s['fichiers']} fichiers, "
                  f"{gb(s['octets'])}. États : {states or 'aucun'}.")  # fmt: skip
            print(f"Déjà fusionnés en PDF : {s['deja_fusionnes']}, incomplets : {s['incomplets']}, doublons : "
                  f"{s['doublons']} ; prêts à mettre en archive : {gb(s['pret_octets'])}.")  # fmt: skip
            print(f"Hors périmètre : {s['hors_perimetre']} ; dossiers à sections sans ordre connu : "
                  f"{s['sections_sans_ordre']}. Rapport : {md} et {out}")  # fmt: skip
            man.close()
            return 0
        result = apply(man, plans, library, args.include_merged, args.limit)
    man.close()
    for line in result.pop("messages")[:60]:
        print(line)
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
