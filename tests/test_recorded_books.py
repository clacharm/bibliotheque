"""Manuals in several files whose order is recorded (section_orders) outside the Nissan sections: a folder named by
section (Land Rover "BVAUTO.pdf"...), or a book carved out of a folder that holds another one (Peugeot 807: the
wiring diagrams "10-16.pdf"... next to the numbered chapters of the study). And bundle_manuals --only."""

import sqlite3
from pathlib import Path

from pdfbundle import Bundle

from biblio import build_db, bundle_manuals, multipart
from biblio.multipart import Part
from tests.test_bundle_manuals import AUTO, Library, full_library

R = "/src/Mecanique  Auto/revues techniques/"
DISCOVERY = "Land rover/Discovery (89-98)"
P807 = "Peugeot/807 (02-)/807 (02-)"
WIRING = f"{P807}/Equipement electrique"


def parts(folder: str, names: list[str]) -> list[Part]:
    return [Part(f"{R}{folder}/{n}", n, f"s_{folder}_{n}", f"/lib/{n}", 1) for n in names]


def test_a_recorded_folder_is_one_manual_in_that_order_with_its_sommaire_first():
    files = parts(DISCOVERY, ["BVAUTO.pdf", "SOMMAIRE.pdf", "ESSAIS.pdf", "DIESEL.pdf"])
    assert multipart.group_parts(files) == {}  # four section names alone are not a manual
    orders = {DISCOVERY: {"SOMMAIRE": 0, "ESSAIS": 1, "DIESEL": 2, "BVAUTO": 3}}
    group = multipart.group_parts(files, orders=orders)[DISCOVERY]
    assert [(p.label, p.pos) for p in group] == [("Sommaire", 0), ("ESSAIS", 1), ("DIESEL", 2), ("BVAUTO", 3)]


def test_a_recorded_book_is_carved_out_of_a_folder_that_holds_another_one():
    files = parts(P807, ["sommaire.pdf", "01.pdf", "02.pdf", "03.pdf", "20-26.pdf", "10-16.pdf"])
    plain = multipart.group_parts(files)
    assert list(plain) == [P807] and [p.name for p in plain[P807]] == ["sommaire.pdf", "01.pdf", "02.pdf", "03.pdf"]
    groups = multipart.group_parts(files, orders={WIRING: {"10-16": 1, "20-26": 2}})
    assert [p.name for p in groups[P807]] == ["sommaire.pdf", "01.pdf", "02.pdf", "03.pdf"]  # the study, unchanged
    assert [(p.label, p.pos) for p in groups[WIRING]] == [("10-16", 1), ("20-26", 2)]
    assert multipart.title_of(WIRING) == "Peugeot-807 (02-)-Equipement electrique"


def test_a_recorded_book_that_matches_no_file_is_ignored():
    files = parts(P807, ["sommaire.pdf", "01.pdf", "02.pdf", "03.pdf"])
    groups = multipart.group_parts(files, orders={WIRING: {"10-16": 1}, "Nowhere/at all": {"X": 1}})
    assert list(groups) == [P807]


def peugeot_library(tmp_path: Path) -> Library:
    lib = Library(tmp_path)
    lib.chapters(P807, ["sommaire.pdf", "01.pdf", "02.pdf", "03.pdf", "10-16.pdf", "20-26.pdf"], f"{AUTO}/Peugeot")
    lib.man.execute(
        "INSERT INTO merged VALUES (?, 'Peugeot-807 (02-)', ?, ?, 'x', 1, 4, datetime('now'))",
        (P807, f"{AUTO}/Peugeot", f"{AUTO}/Peugeot/Peugeot-807_02.pdf"),
    )
    lib.commit()
    multipart.save_order(lib.man, WIRING, {"10-16": 1, "20-26": 2})
    return lib


def test_the_carved_book_is_one_work_and_its_files_are_no_longer_separate_books(tmp_path: Path):
    lib = peugeot_library(tmp_path)
    build_db.build(lib.data, lib.structure)
    db = sqlite3.connect(lib.data / "library.db")
    works = db.execute(
        "SELECT w.key, count(f.id), group_concat(f.part) FROM works w JOIN files f ON f.work_id = w.id GROUP BY w.id"
    ).fetchall()
    assert sorted(works) == [(f"manual|{P807}", 1, None), (f"manual|{WIRING}", 2, "10-16,20-26")]


def test_the_carved_book_is_bundled_next_to_the_merged_study(tmp_path: Path):
    lib = peugeot_library(tmp_path)
    plans, _ = bundle_manuals.plan(lib.man, lib.lib, lib.structure)
    states = {p.rel_dir: p.status for p in plans}
    assert states == {P807: "déjà fusionné", WIRING: "prêt"}
    res = bundle_manuals.apply(lib.man, plans, lib.lib)
    assert res["packed"] == 1, res["messages"]
    target = lib.lib / AUTO / "Peugeot" / "Peugeot-807_02--Equipement_electrique.manuel.zip"
    with Bundle(target) as b:
        assert b.verify() == [] and [p.label for p in b.parts] == ["10-16", "20-26"]
        assert (b.manifest.make, b.manifest.model) == ("Peugeot", "807 (02-)")


def test_only_restricts_the_dry_run_the_packing_and_the_removal_to_the_chosen_manuals(tmp_path: Path, capsys):
    lib = full_library(tmp_path)
    lib.man.close()
    args = ["--data", str(lib.data), "--structure", str(lib.structure), "--library", str(lib.lib)]
    assert bundle_manuals.main([*args, "--only", "Renault/Clio"]) == 0
    assert "1 manuels" in capsys.readouterr().out
    assert bundle_manuals.main([*args, "--apply", "--include-merged", "--only", "Renault/Clio"]) == 0
    archives = sorted(p.name for p in lib.lib.rglob("*.manuel.zip"))
    assert archives == ["Renault-Clio.manuel.zip"]  # Alfa and the Nissan J10 were ready too, but not chosen
    assert bundle_manuals.main([*args, "--apply"]) == 0  # the others, so that two archives could lose originals
    aside = tmp_path / "aside"
    assert bundle_manuals.main([*args, "--remove-originals", "--only", "Renault/Clio", "--move-to", str(aside)]) == 0
    man = sqlite3.connect(lib.data / "manifest.db")
    removed = man.execute("SELECT rel_dir, count(*) FROM bundled WHERE removed_at IS NOT NULL GROUP BY 1").fetchall()
    assert removed == [("Renault/Clio", 3)]
    assert len(list(aside.rglob("*.pdf"))) == 3 and next(lib.coll.glob("00a__*Alfa*")).is_file()
