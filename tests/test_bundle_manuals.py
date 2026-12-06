"""Planner turning the manuals split into files into one `.manuel.zip` each (dry run, apply, removal of originals)."""

import builtins
import csv
import hashlib
import sqlite3
from pathlib import Path

import pytest
from pdfbundle import Bundle

from biblio import build_db, bundle_manuals, merge_manuals, multipart, organize
from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
from biblio.merge_manuals import SCHEMA as MERGED_SCHEMA
from tests.test_manual_zip import pdf

STRUCTURE = 'library_root = "{lib}"\ncollection_dir = "{coll}"\nunsorted = "_A-classer"\n'
AUTO = "Auto/Manuels-constructeurs"
NISSAN = ["GI", "EM", "LU", "CO", "EC", "FL", "BR", "ST", "AT", "MA"]  # ordered as the organiser numbered them


class Library:
    """A manifest.db with manuals of every kind, the chapters on disk (real PDFs, or placeholders that are not PDFs)."""

    def __init__(self, tmp_path: Path, real: bool = True):
        self.tmp, self.real = tmp_path, real
        self.data, self.lib, self.coll = tmp_path / "data", tmp_path / "Bibliotheque", tmp_path / "Livres_la_totales"
        for folder in (self.data, self.lib, self.coll):
            folder.mkdir()
        self.structure = tmp_path / "structure.toml"
        self.structure.write_text(STRUCTURE.format(lib=self.lib, coll=self.coll))
        self.man = sqlite3.connect(self.data / "manifest.db")
        self.man.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA + MERGED_SCHEMA)
        self.n = 0

    def file(self, orig: str, dest: Path | None, category: str, content: Path | None = None) -> str:
        """One inventoried file: `dest` written (a PDF, or bytes that are not one), None when not copied yet."""
        self.n += 1
        sha, size = None, 0
        if dest is not None:
            if content is not None:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content.read_bytes())
            elif self.real:
                pdf(dest, (10 * self.n % 250, 90, 160))
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"placeholder, not a PDF %d" % self.n)
            sha, size = hashlib.sha1(dest.read_bytes()).hexdigest(), dest.stat().st_size
        stored = None if dest is None else (organize.libpath.relative(dest, self.lib))
        self.man.execute(
            "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES (?, ?, '.pdf', ?, ?, ?, ?)",
            (orig, Path(orig).name, size, sha, stored, "copied" if dest else "pending"),
        )
        self.man.execute("INSERT INTO classification(path, category, source) VALUES (?, ?, 'rule')", (orig, category))
        return orig

    def chapters(self, folder: str, names: list[str], category: str, missing: tuple[str, ...] = ()) -> list[str]:
        """Numbered chapters copied flat into the bulk-copy folder (as the real copy did)."""
        base = f"/src/Mecanique  Auto/revues techniques/{folder}"
        tag = folder.replace("/", "_").replace(" ", "")
        return [
            self.file(f"{base}/{n}", None if n in missing else self.coll / f"{Path(n).stem}__{tag}.pdf", category)
            for n in names
        ]

    def nissan(self, model: str, numbered: bool = True) -> list[str]:
        """A section-coded manual; once organised its files are `NN-CODE.pdf` in a folder named after the manual."""
        base = f"/src/revues techniques/Nissan manuels constructeur/{model}/data/07{model.lower()}f"
        folder = self.lib / AUTO / "Nissan" / f"Nissan-{model}-07{model.lower()}f"
        paths = [
            self.file(f"{base}/fwd.pdf", folder / ("00-Sommaire.pdf" if numbered else "fwd.pdf"), f"{AUTO}/Nissan")
        ]
        for i, code in enumerate(NISSAN, 1):
            name = f"{i:02d}-{code}.pdf" if numbered else f"{code}.pdf"
            paths.append(self.file(f"{base}/{code}.pdf", folder / name, f"{AUTO}/Nissan"))
        return paths

    def commit(self) -> None:
        self.man.commit()


def full_library(tmp_path: Path, real: bool = True) -> Library:
    lib = Library(tmp_path, real)
    lib.chapters("Alfa Romeo/159 (05-)", ["sommaire.pdf", "00a.pdf", "01.pdf", "02.pdf"], f"{AUTO}/Alfa Romeo")
    lib.chapters("Fiat/Punto", ["00.pdf", "01.pdf", "02.pdf"], f"{AUTO}/Fiat", missing=("02.pdf",))
    lib.chapters("Renault/Clio", ["00.pdf", "01.pdf", "02.pdf"], f"{AUTO}/Renault")
    lib.man.execute(
        "INSERT INTO merged VALUES ('Renault/Clio', 'Renault-Clio', ?, ?, 'x', 1, 3, datetime('now'))",
        (f"{AUTO}/Renault", f"{AUTO}/Renault/Renault-Clio.pdf"),
    )
    lib.nissan("J10")
    lib.nissan("K12", numbered=False)  # never organised: the order of its sections is unknown without reading them
    lib.chapters("Cours/Electronique", ["00.pdf", "01.pdf", "02.pdf"], "Electronique-Electrotechnique")
    lib.commit()
    return lib


def twin_of_alfa(lib: Library) -> None:
    """The same chapters inventoried a second time from another folder (same content, same copies)."""
    rows = lib.man.execute(
        "SELECT name, size, sha1, dest FROM files WHERE path LIKE '%Alfa Romeo/159 (05-)/%'"
    ).fetchall()
    for name, size, sha, dest in rows:
        orig = f"/src/Mecanique  Auto/revues techniques/Alfa Romeo/159 copie/{name}"
        lib.man.execute(
            "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES (?, ?, '.pdf', ?, ?, ?, 'copied')",
            (orig, name, size, sha, dest),
        )
        lib.man.execute(
            "INSERT INTO classification(path, category, source) VALUES (?, ?, 'rule')", (orig, f"{AUTO}/Alfa Romeo")
        )
    lib.commit()


def by_key(plans):
    return {p.rel_dir: p for p in plans if p.in_scope}


# ---------------------------------------------------------------- dry run
@pytest.fixture
def forbid_pdf_reading(monkeypatch):
    """The library files are online-only in Dropbox: opening one would download it. Once armed, any attempt fails."""
    real_open, real_path_open = builtins.open, Path.open

    def guarded(file, *args, **kwargs):
        if str(file).lower().endswith(".pdf"):
            raise AssertionError(f"PDF opened: {file}")
        return real_open(file, *args, **kwargs)

    def guarded_path(self, *args, **kwargs):
        if self.suffix.lower() == ".pdf":
            raise AssertionError(f"PDF opened: {self}")
        return real_path_open(self, *args, **kwargs)

    def arm() -> None:
        monkeypatch.setattr(builtins, "open", guarded)
        monkeypatch.setattr(Path, "open", guarded_path)
        monkeypatch.setattr(multipart, "PdfReader", lambda *a, **k: (_ for _ in ()).throw(AssertionError("PdfReader")))

    return arm


def test_dry_run_lists_every_group_with_its_archive_order_size_and_state(tmp_path: Path, forbid_pdf_reading):
    lib = full_library(tmp_path, real=False)
    twin_of_alfa(lib)
    forbid_pdf_reading()
    plans, unordered = bundle_manuals.plan(lib.man, lib.lib, lib.structure)
    groups = by_key(plans)
    assert set(groups) == {
        "Alfa Romeo/159 (05-)", "Alfa Romeo/159 copie", "Fiat/Punto", "Renault/Clio",
        "Nissan manuels constructeur/J10/data/07j10f",
    }  # fmt: skip
    alfa = groups["Alfa Romeo/159 (05-)"]
    assert alfa.target == lib.lib / AUTO / "Alfa_Romeo" / "Alfa_Romeo-159_05.manuel.zip"
    assert [p.name for p in alfa.parts] == ["sommaire.pdf", "00a.pdf", "01.pdf", "02.pdf"]
    assert alfa.size == sum(p.size for p in alfa.parts) and alfa.status == "prêt"
    assert (alfa.make, alfa.model) == ("Alfa Romeo", "159 (05-)")
    assert groups["Alfa Romeo/159 copie"].status == "doublon" and groups["Alfa Romeo/159 copie"].duplicate_of
    assert groups["Fiat/Punto"].status == "incomplet" and groups["Fiat/Punto"].missing == ["02.pdf"]
    assert groups["Renault/Clio"].status == "déjà fusionné" and groups["Renault/Clio"].merged
    nissan = groups["Nissan manuels constructeur/J10/data/07j10f"]
    assert nissan.target == lib.lib / AUTO / "Nissan" / "Nissan-J10-07j10f.manuel.zip"  # in place of its folder
    assert [p.label for p in nissan.parts] == ["Sommaire", *NISSAN] and nissan.kind == "sections"
    assert [u.rel_dir for u in unordered] == ["Nissan manuels constructeur/K12/data/07k12f"]
    # out of the scope (not under Auto/): not proposed, only counted
    assert "Cours/Electronique" not in groups and bundle_manuals.summary(plans, unordered)["hors_perimetre"] == 1


def test_dry_run_never_opens_a_pdf_and_writes_markdown_and_csv(tmp_path: Path, forbid_pdf_reading, capsys):
    lib = full_library(tmp_path, real=False)
    lib.man.close()
    forbid_pdf_reading()
    assert bundle_manuals.main(["--data", str(lib.data), "--structure", str(lib.structure)]) == 0
    out = capsys.readouterr().out
    assert "4 manuels" in out and "simulation" in out.lower()
    report = (lib.data / "bundle_manuals_report.md").read_text(encoding="utf-8")
    assert "Alfa_Romeo-159_05.manuel.zip" in report and "Nissan-J10-07j10f.manuel.zip" in report
    with (lib.data / "bundle_manuals_report.csv").open(encoding="utf-8", newline="") as fh:
        rows = {r["groupe"]: r for r in csv.DictReader(fh)}
    assert rows["Fiat/Punto"]["etat"] == "incomplet" and rows["Fiat/Punto"]["manquants"] == "02.pdf"
    assert rows["Alfa Romeo/159 (05-)"]["fichiers"] == "sommaire.pdf | 00a.pdf | 01.pdf | 02.pdf"
    assert not list(lib.lib.rglob("*.manuel.zip"))  # nothing written in the library
    man = sqlite3.connect(lib.data / "manifest.db")
    assert not man.execute("SELECT 1 FROM sqlite_master WHERE name = 'bundles'").fetchone()


def test_a_chapter_missing_from_the_disk_or_resized_is_reported(tmp_path: Path):
    lib = full_library(tmp_path, real=False)
    next(lib.coll.glob("01__*Alfa*")).unlink()
    next(lib.coll.glob("02__*Alfa*")).write_bytes(b"longer than the copy that was inventoried")
    plans, _ = bundle_manuals.plan(lib.man, lib.lib, lib.structure)
    alfa = by_key(plans)["Alfa Romeo/159 (05-)"]
    assert alfa.status == "fichiers absents" and alfa.absent == ["01.pdf"] and alfa.changed == ["02.pdf"]
    res = bundle_manuals.apply(lib.man, plans, lib.lib)
    assert res["skipped"] >= 1 and not (lib.lib / AUTO / "Alfa_Romeo").exists()


# ---------------------------------------------------------------- apply
def test_apply_packs_verifies_records_and_the_library_shows_the_archive(tmp_path: Path):
    lib = full_library(tmp_path)
    plans, _ = bundle_manuals.plan(lib.man, lib.lib, lib.structure)
    res = bundle_manuals.apply(lib.man, plans, lib.lib)
    assert res["packed"] == 2 and res["failed"] == 0, res["messages"]
    alfa = lib.lib / AUTO / "Alfa_Romeo" / "Alfa_Romeo-159_05.manuel.zip"
    with Bundle(alfa) as b:
        assert b.verify() == []
        assert [p.file for p in b.parts] == ["sommaire.pdf", "00a.pdf", "01.pdf", "02.pdf"]  # the original names
        assert [p.label for p in b.parts] == ["Sommaire", "00a", "01", "02"]
        assert (b.manifest.title, b.manifest.make, b.manifest.model) == (
            "Alfa Romeo-159 (05-)",
            "Alfa Romeo",
            "159 (05-)",
        )
    with Bundle(lib.lib / AUTO / "Nissan" / "Nissan-J10-07j10f.manuel.zip") as b:
        assert [p.label for p in b.parts] == ["Sommaire", *NISSAN] and b.parts[1].file == "GI.pdf"
    rows = lib.man.execute("SELECT rel_dir, dest, parts FROM bundles ORDER BY rel_dir").fetchall()
    assert rows == [
        ("Alfa Romeo/159 (05-)", f"{AUTO}/Alfa_Romeo/Alfa_Romeo-159_05.manuel.zip", 4),
        ("Nissan manuels constructeur/J10/data/07j10f", f"{AUTO}/Nissan/Nissan-J10-07j10f.manuel.zip", 11),
    ]
    assert lib.man.execute("SELECT count(*) FROM bundled WHERE removed_at IS NULL").fetchone()[0] == 15
    assert all(c.is_file() for c in lib.coll.iterdir())  # the originals are untouched

    build_db.build(lib.data, lib.structure)
    db = sqlite3.connect(lib.data / "library.db")
    manuals = db.execute(
        "SELECT w.title, group_concat(f.ext) FROM works w JOIN files f ON f.work_id = w.id"
        " WHERE w.key LIKE 'manual|%' GROUP BY w.id ORDER BY w.title"
    ).fetchall()
    assert ("Alfa Romeo-159 (05-)", ".manuel.zip") in manuals and ("Nissan-J10-07j10f", ".manuel.zip") in manuals
    assert db.execute("SELECT count(*) FROM sections").fetchone()[0] == 15
    assert not db.execute("SELECT 1 FROM files WHERE part IS NOT NULL AND path LIKE '%Alfa%'").fetchone()


def test_apply_is_idempotent_and_resumes_after_a_crash(tmp_path: Path):
    lib = full_library(tmp_path)
    plans, _ = bundle_manuals.plan(lib.man, lib.lib, lib.structure)
    bundle_manuals.apply(lib.man, plans, lib.lib)
    plans, _ = bundle_manuals.plan(lib.man, lib.lib, lib.structure)
    assert by_key(plans)["Alfa Romeo/159 (05-)"].status == "déjà en archive"
    again = bundle_manuals.apply(lib.man, plans, lib.lib)
    assert again["packed"] == 0 and again["already"] == 2

    alfa = lib.lib / AUTO / "Alfa_Romeo" / "Alfa_Romeo-159_05.manuel.zip"
    before = alfa.stat().st_mtime_ns
    lib.man.execute("DELETE FROM bundles WHERE rel_dir = 'Alfa Romeo/159 (05-)'")  # packed, then interrupted
    lib.man.execute("DELETE FROM bundled WHERE rel_dir = 'Alfa Romeo/159 (05-)'")
    lib.man.commit()
    plans, _ = bundle_manuals.plan(lib.man, lib.lib, lib.structure)
    res = bundle_manuals.apply(lib.man, plans, lib.lib)
    assert res["recovered"] == 1 and res["packed"] == 0 and alfa.stat().st_mtime_ns == before
    assert lib.man.execute("SELECT count(*) FROM bundled WHERE rel_dir = 'Alfa Romeo/159 (05-)'").fetchone()[0] == 4


def test_a_foreign_file_in_the_way_is_never_overwritten(tmp_path: Path):
    lib = full_library(tmp_path)
    target = lib.lib / AUTO / "Alfa_Romeo" / "Alfa_Romeo-159_05.manuel.zip"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"something else")
    plans, _ = bundle_manuals.plan(lib.man, lib.lib, lib.structure)
    res = bundle_manuals.apply(lib.man, plans, lib.lib)
    assert res["failed"] == 1 and target.read_bytes() == b"something else"


def test_a_chapter_changed_since_the_copy_stops_its_manual(tmp_path: Path):
    lib = full_library(tmp_path)
    chapter = next(lib.coll.glob("01__*Alfa*"))
    raw = bytearray(chapter.read_bytes())
    raw[len(raw) // 2] ^= 0xFF  # same size: only the fingerprint can tell
    chapter.write_bytes(bytes(raw))
    plans, _ = bundle_manuals.plan(lib.man, lib.lib, lib.structure)
    assert by_key(plans)["Alfa Romeo/159 (05-)"].status == "prêt"
    res = bundle_manuals.apply(lib.man, plans, lib.lib)
    assert res["failed"] == 1 and res["packed"] == 1
    assert not list((lib.lib / AUTO / "Alfa_Romeo").glob("*.manuel.zip*"))  # nothing half-done is left
    assert "empreinte" in " ".join(res["messages"])


def test_merged_manuals_are_left_alone_unless_asked(tmp_path: Path):
    lib = full_library(tmp_path)
    plans, _ = bundle_manuals.plan(lib.man, lib.lib, lib.structure)
    assert bundle_manuals.apply(lib.man, plans, lib.lib, limit=1)["packed"] == 1
    plans, _ = bundle_manuals.plan(lib.man, lib.lib, lib.structure)
    res = bundle_manuals.apply(lib.man, plans, lib.lib, include_merged=True)
    assert res["packed"] == 2 and (lib.lib / AUTO / "Renault" / "Renault-Clio.manuel.zip").is_file()


# ---------------------------------------------------------------- removal of the originals
def test_remove_originals_deletes_only_verified_chapters_and_the_library_still_shows_the_manual(tmp_path: Path):
    lib = full_library(tmp_path)
    shared = next(lib.coll.glob("00a__*Alfa*"))
    lib.man.execute(  # another book of the library that is the very same file
        "INSERT INTO files(path, name, ext, size, sha1, dest, status) SELECT '/src/ailleurs/intro.pdf', 'intro.pdf',"
        " '.pdf', size, sha1, NULL, 'duplicate' FROM files WHERE dest = ?",
        (str(shared),),
    )
    lib.man.execute(
        "UPDATE files SET dup_of = (SELECT path FROM files WHERE dest = ?) WHERE path = '/src/ailleurs/intro.pdf'",
        (str(shared),),
    )
    lib.commit()
    plans, _ = bundle_manuals.plan(lib.man, lib.lib, lib.structure)
    bundle_manuals.apply(lib.man, plans, lib.lib)
    res = bundle_manuals.remove_originals(lib.man, lib.lib)
    assert res["removed"] == 14 and res["kept"] == 1, res["messages"]
    assert shared.is_file() and not list((lib.lib / AUTO / "Nissan" / "Nissan-J10-07j10f").glob("*.pdf"))
    assert lib.man.execute("SELECT count(*) FROM bundled WHERE removed_at IS NULL").fetchone()[0] == 1
    assert bundle_manuals.remove_originals(lib.man, lib.lib)["removed"] == 0  # nothing left to do

    build_db.build(lib.data, lib.structure)
    db = sqlite3.connect(lib.data / "library.db")
    titles = [r[0] for r in db.execute("SELECT title FROM works ORDER BY title")]
    assert "Nissan-J10-07j10f" in titles and "Alfa Romeo-159 (05-)" in titles
    chapters = db.execute(  # the removed chapters do not come back as books (the kept 00a stays hidden too)
        "SELECT count(*) FROM files WHERE path LIKE '%Nissan-J10-07j10f/%' OR path LIKE '%Alfa%.pdf'"
    ).fetchone()[0]
    assert chapters == 0
    exts = db.execute(
        "SELECT f.ext FROM works w JOIN files f ON f.work_id = w.id WHERE w.title = 'Nissan-J10-07j10f'"
    ).fetchall()
    assert exts == [(".manuel.zip",)]


def test_a_damaged_archive_keeps_its_originals(tmp_path: Path):
    lib = full_library(tmp_path)
    plans, _ = bundle_manuals.plan(lib.man, lib.lib, lib.structure)
    bundle_manuals.apply(lib.man, plans, lib.lib)
    archive = lib.lib / AUTO / "Nissan" / "Nissan-J10-07j10f.manuel.zip"
    raw = bytearray(archive.read_bytes())
    raw[len(raw) // 2] ^= 0xFF
    archive.write_bytes(bytes(raw))
    res = bundle_manuals.remove_originals(lib.man, lib.lib)
    assert res["failed"] == 1 and len(list((lib.lib / AUTO / "Nissan" / "Nissan-J10-07j10f").glob("*.pdf"))) == 11


# ---------------------------------------------------------------- the other tools respect the archive
def test_merge_skips_a_manual_kept_as_an_archive_and_organize_leaves_it_whole(tmp_path: Path):
    lib = full_library(tmp_path)
    plans, _ = bundle_manuals.plan(lib.man, lib.lib, lib.structure)
    bundle_manuals.apply(lib.man, plans, lib.lib)
    res = merge_manuals.run(lib.data, lib.lib, lib.structure, dry_run=True)
    assert res.get("bundled") == 1 and not any("Alfa" in m for m in res["messages"])  # Nissan: no readable TOC here

    build_db.build(lib.data, lib.structure)
    moves, _ = organize.plan(lib.data, lib.lib, lib.coll, lib.structure)
    assert not [m for m in moves if m.src.name.endswith(".manuel.zip")]  # already where the organiser puts it
    assert not [m for m in moves if "Nissan-J10" in str(m.src)]  # the sections are not moved apart either


def test_remove_originals_can_move_them_aside_keeping_the_structure(tmp_path: Path):
    lib = full_library(tmp_path)
    plans, _ = bundle_manuals.plan(lib.man, lib.lib, lib.structure)
    bundle_manuals.apply(lib.man, plans, lib.lib)
    folder = lib.lib / AUTO / "Nissan" / "Nissan-J10-07j10f"
    before = sorted(p.name for p in folder.glob("*.pdf"))
    aside = tmp_path / "Anciens_manuels_auto"
    res = bundle_manuals.remove_originals(lib.man, lib.lib, move_to=aside)
    assert res["removed"] >= len(before), res["messages"]
    assert not folder.exists()  # gone from the library, its emptied folder too
    kept = aside / AUTO / "Nissan" / "Nissan-J10-07j10f"
    assert sorted(p.name for p in kept.glob("*.pdf")) == before  # same place, under the side folder
    outside = [p for p in aside.rglob("*.pdf") if lib.lib not in p.parents and AUTO not in str(p.relative_to(aside))]
    assert all(p.is_file() for p in outside)  # chapters kept outside the library land under hors-bibliotheque/
    build_db.build(lib.data, lib.structure)
    db = sqlite3.connect(lib.data / "library.db")
    assert db.execute("SELECT count(*) FROM files WHERE path LIKE ?", (f"{aside}%",)).fetchone()[0] == 0
    exts = db.execute(
        "SELECT f.ext FROM works w JOIN files f ON f.work_id = w.id WHERE w.title = 'Nissan-J10-07j10f'"
    ).fetchall()
    assert exts == [(".manuel.zip",)]
