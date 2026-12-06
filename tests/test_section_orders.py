"""Reading order of section-coded manuals recorded in manifest.db (table section_orders): no PDF is opened to find it."""

import csv
import sqlite3
from pathlib import Path

import pytest

from biblio import build_db, bundle_manuals, multipart, organize, section_orders
from biblio.multipart import Part
from tests.test_bundle_manuals import Library
from tests.test_manuals import NISSAN_CODES, library_rows, nissan_setup
from tests.test_organize import STRUCTURE as ORGANIZE_STRUCTURE

REL = "Nissan manuels constructeur/K12/data/06k12f-396"
SRC = f"/src/Mecanique  Auto/revues techniques/{REL}"


def part(name: str, dest: str | None = None) -> Part:
    return Part(path=f"{SRC}/{name}", name=name, sha1=f"s_{name}", dest=dest or f"/nowhere/{name}", size=1)


@pytest.fixture
def no_pdf_reading(monkeypatch):
    """Any attempt to look for a table of contents (which opens PDFs) fails the test."""

    def refuse(*_args, **_kwargs):
        raise AssertionError("a PDF was opened")

    monkeypatch.setattr(multipart, "find_toc", refuse)


def test_a_recorded_folder_is_grouped_in_that_order_even_small_and_without_a_toc(no_pdf_reading):
    files = [part("AT.pdf"), part("gi.pdf"), part("EM.pdf")]
    groups = multipart.section_groups(files, orders={REL: {"GI": 1, "EM": 2, "AT": 3}})
    assert list(groups) == [REL]
    assert [(p.label, p.pos) for p in groups[REL]] == [("GI", 1), ("EM", 2), ("AT", 3)]


def test_the_toc_file_is_the_sommaire_and_unknown_codes_follow_the_recorded_ones(no_pdf_reading):
    files = [part("ZZ.pdf"), part("fwd.pdf"), part("BR.pdf"), part("AB.pdf"), part("GI.pdf")]
    groups = multipart.section_groups(files, orders={REL: {"FWD": 0, "GI": 1, "BR": 2}})
    assert [(p.label, p.pos) for p in groups[REL]] == [("Sommaire", 0), ("GI", 1), ("BR", 2), ("AB", 3), ("ZZ", 4)]


def test_folders_without_a_recorded_order_keep_the_old_rules(no_pdf_reading):
    files = [part("AT.pdf"), part("GI.pdf")]  # fewer than MIN_SECTIONS: left alone, find_toc not even tried
    assert multipart.section_groups(files, orders={"Nissan manuels constructeur/other": {"GI": 1}}) == {}


def test_orders_are_read_back_from_the_numbers_the_organiser_gave():
    numbered = [part("fwd.pdf", "/lib/N/00-Sommaire.pdf"), part("GI.pdf", "/lib/N/01-GI.pdf"),
                part("ec.pdf", "/lib/N/05-EC.pdf")]  # fmt: skip
    other = "Nissan manuels constructeur/T31/data/07t31f"
    loose = [Part(f"/src/revues techniques/{other}/{n}", n, "s", f"/lib/{n}", 1) for n in ("AT.pdf", "BR.pdf")]
    assert multipart.orders_from_names(numbered + loose) == {REL: {"FWD": 0, "GI": 1, "EC": 5}}


def test_orders_are_stored_and_loaded_per_folder(tmp_path: Path):
    man = sqlite3.connect(tmp_path / "m.db")
    assert multipart.load_orders(man) == {}  # no table yet
    multipart.save_order(man, REL, {"gi": 1, "EM": 2})
    multipart.save_order(man, REL, {"GI": 1, "AT": 2})  # replaces the folder's previous order
    assert multipart.load_orders(man) == {REL: {"GI": 1, "AT": 2}}


def record(data: Path, rel_dir: str, positions: dict[str, int]) -> None:
    man = sqlite3.connect(data / "manifest.db")
    multipart.save_order(man, rel_dir, positions)
    man.close()


J10 = "Nissan manuels constructeur/J10/data/07j10f"


def test_build_uses_the_recorded_order_and_positions_when_no_toc_is_readable(tmp_path: Path, no_pdf_reading):
    data, _, structure = nissan_setup(tmp_path, NISSAN_CODES, toc_copied=False)
    order = ["GI", "EM", "ECH", "ECM", "BR", "BRC", "EXT", "EX", "MA", "EK", "ZZ"]
    record(data, J10, {code: i for i, code in enumerate(order, 1)})
    build_db.build(data, structure)
    works, files = library_rows(data)
    assert [w[1] for w in works] == ["Nissan-J10-07j10f"]
    assert [p for p, _ in files] == order
    lib = sqlite3.connect(data / "library.db")
    assert [r[0] for r in lib.execute("SELECT part_order FROM files ORDER BY part_order")] == list(range(1, 12))


def test_organise_names_the_files_after_the_recorded_positions(tmp_path: Path, no_pdf_reading):
    data, _, structure = nissan_setup(tmp_path, ["GI", "EM", "BR"], toc_copied=False)
    root, coll = tmp_path / "Bibliotheque", tmp_path
    structure.write_text(ORGANIZE_STRUCTURE.format(root=root, coll=coll))
    record(data, J10, {"GI": 1, "EM": 2, "BR": 3})
    build_db.build(data, structure)
    root.mkdir()
    moves, _ = organize.plan(data, root, coll, structure)
    assert organize.apply(data, moves, root=root) == (3, [])
    folder = root / "Auto/Manuels-constructeurs/Nissan/Nissan-J10-07j10f"
    assert sorted(p.name for p in folder.iterdir()) == ["01-GI.pdf", "02-EM.pdf", "03-BR.pdf"]
    build_db.build(data, structure)
    assert organize.plan(data, root, coll, structure)[0] == []  # the names it wrote are the ones it expects


def test_undo_can_be_limited_to_the_moves_after_a_given_id(tmp_path: Path):
    data, coll, root = tmp_path / "data", tmp_path / "coll", tmp_path / "lib"
    for folder in (data, coll, root):
        folder.mkdir()
    a, b = coll / "a.pdf", coll / "b.pdf"
    a.write_text("a")
    b.write_text("b")
    man = sqlite3.connect(data / "manifest.db")
    from biblio.copy_books import SCHEMA

    man.executescript(SCHEMA)
    man.executemany(
        "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES (?, ?, '.pdf', 1, ?, ?, 'copied')",
        [("/o/a.pdf", "a.pdf", "1", str(a)), ("/o/b.pdf", "b.pdf", "2", str(b))],
    )
    man.commit()
    organize.apply(data, [organize.Move("1", a, root / "x" / "a.pdf")], root=root)
    since = man.execute("SELECT max(id) FROM moves").fetchone()[0]
    organize.apply(data, [organize.Move("2", b, root / "y" / "b.pdf")], root=root)
    assert organize.undo(data, root, since_id=since) == (1, [])
    assert b.exists() and not a.exists() and (root / "x" / "a.pdf").exists()


def test_bundling_takes_a_small_recorded_folder_but_not_an_unrecorded_one(tmp_path: Path):
    lib = Library(tmp_path)
    for model, codes in (("Y61", ["EC", "AT", "EL"]), ("E11", ["GW", "PG"])):
        base = f"/src/revues techniques/Nissan manuels constructeur/{model}/data/s1"
        folder = lib.lib / "Auto/Manuels-constructeurs/Nissan" / f"Nissan-{model}-s1"
        for i, code in enumerate(codes, 1):
            lib.file(f"{base}/{code}.pdf", folder / f"{i:02d}-{code}.pdf", "Auto/Manuels-constructeurs/Nissan")
    lib.commit()
    multipart.save_order(lib.man, "Nissan manuels constructeur/Y61/data/s1", {"EC": 1, "AT": 2, "EL": 3})
    plans, _ = bundle_manuals.plan(lib.man, lib.lib, lib.structure)
    assert [(p.title, [f.label for f in p.parts]) for p in plans] == [("Nissan-Y61-s1", ["EC", "AT", "EL"])]


def test_cli_records_orders_from_a_csv_and_from_organised_names(tmp_path: Path, capsys):
    lib = Library(tmp_path)
    paths = lib.nissan("J10")  # organised: 00-Sommaire.pdf, 01-GI.pdf...
    lib.commit()
    table = tmp_path / "orders.csv"
    with table.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["rel_dir", "code", "pos"])
        w.writerows([(REL, "gi", 1), (REL, "AT", 2)])
    args = ["--data", str(lib.data), "--structure", str(lib.structure), "--library", str(lib.lib)]
    assert section_orders.main([*args, "--from-csv", str(table), "--from-names"]) == 0
    assert multipart.load_orders(lib.man) == {}  # dry run by default
    assert section_orders.main([*args, "--from-csv", str(table), "--from-names", "--apply"]) == 0
    orders = multipart.load_orders(lib.man)
    assert orders[REL] == {"GI": 1, "AT": 2}
    assert orders[J10][multipart.TOC_CODE] == 0 and orders[J10]["GI"] == 1 and len(orders[J10]) == len(paths)
    assert "2 dossiers" in capsys.readouterr().out
