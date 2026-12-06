import sqlite3
from pathlib import Path

from biblio import build_db, organize
from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA
from tests.test_manuals import NISSAN_CODES, nissan_setup

STRUCTURE = 'library_root = "{root}"\ncollection_dir = "{coll}"\nunsorted = "_A-classer"\n'


def setup(tmp_path: Path, books: list[tuple[str, str, str, str | None]]):
    """books: (file name, category, author, content)"""
    data, coll, root = tmp_path / "data", tmp_path / "Livres_la_totales", tmp_path / "Bibliotheque"
    data.mkdir()
    coll.mkdir()
    root.mkdir()
    structure = tmp_path / "structure.toml"
    structure.write_text(STRUCTURE.format(root=root, coll=coll))
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA)
    for i, (name, category, author, content) in enumerate(books):
        f = coll / name
        f.write_text(content or name)
        m.execute(
            "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES (?, ?, ?, 9, ?, ?, 'copied')",
            (f"/orig/{i}/{name}", name, f.suffix, f"{i:040d}", str(f)),
        )
        m.execute(
            "INSERT INTO classification(path, category, author, source, status) VALUES (?, ?, ?, 'rule', 'proposed')",
            (f"/orig/{i}/{name}", category, author),
        )
    m.commit()
    build_db.build(data, structure)
    return data, coll, root, structure


def run(data, root, coll, structure, **kw):
    moves, stats = organize.plan(data, root, coll, structure)
    return moves, stats, (organize.apply(data, moves, **kw) if moves else (0, []))


def test_books_move_into_genre_and_author_folders_with_a_journal(tmp_path: Path):
    data, coll, root, structure = setup(
        tmp_path,
        [
            ("Dune.epub", "Romans/Science-fiction", "Herbert, Frank", None),
            ("Python.pdf", "Informatique/Python", None, None),
        ],
    )
    moves, _, (done, errors) = run(data, root, coll, structure)
    assert (done, errors) == (2, [])
    assert (root / "Romans/Science-fiction/Herbert_Frank/Dune.epub").read_text() == "Dune.epub"
    assert (root / "Informatique/Python/Python.pdf").exists() and not (coll / "Dune.epub").exists()
    man = sqlite3.connect(data / "manifest.db")
    assert man.execute("SELECT count(*) FROM moves").fetchone()[0] == 2
    assert (
        man.execute("SELECT dest FROM files WHERE name = 'Dune.epub'").fetchone()[0].endswith("Herbert_Frank/Dune.epub")
    )


def test_a_second_run_does_nothing_and_a_reclassification_moves_the_book_again(tmp_path: Path):
    data, coll, root, structure = setup(tmp_path, [("Dune.epub", "Romans/_Genre-a-definir", "Frank Herbert", None)])
    run(data, root, coll, structure)
    build_db.build(data, structure)
    assert organize.plan(data, root, coll, structure)[0] == []  # idempotent

    man = sqlite3.connect(data / "manifest.db")
    man.execute("UPDATE classification SET category = 'Romans/Science-fiction', status = 'accepted'")
    man.commit()
    build_db.build(data, structure)
    moves, _, (done, _) = run(data, root, coll, structure)
    assert done == 1 and (root / "Romans/Science-fiction/Herbert_Frank/Dune.epub").exists()
    assert not (root / "Romans/_Genre-a-definir/Frank_Herbert/Dune.epub").exists()


def test_undo_puts_every_file_back(tmp_path: Path):
    data, coll, root, structure = setup(tmp_path, [("A.pdf", "Informatique/Python", None, None)])
    run(data, root, coll, structure)
    assert not (coll / "A.pdf").exists()
    done, errors = organize.undo(data)
    assert (done, errors) == (1, []) and (coll / "A.pdf").read_text() == "A.pdf"
    man = sqlite3.connect(data / "manifest.db")
    assert man.execute("SELECT dest FROM files").fetchone()[0] == str(coll / "A.pdf")


def test_two_different_files_with_the_same_name_in_one_folder_both_survive(tmp_path: Path):
    data, coll, root, structure = setup(
        tmp_path, [("x.pdf", "Sciences", None, "one"), ("x__2.pdf", "Sciences", None, "two")]
    )
    # a real clash: the destination already holds a different file called x.pdf
    (root / "Sciences").mkdir()
    (root / "Sciences" / "x.pdf").write_text("already there")
    moves, stats, (done, errors) = run(data, root, coll, structure)
    assert done == 2 and errors == []
    assert (root / "Sciences" / "x.pdf").read_text() == "already there"
    assert any(p.name.startswith("x__") for p in (root / "Sciences").iterdir() if p.read_text() == "one")


def test_nissan_sections_are_numbered_in_toc_order_inside_a_manual_folder(tmp_path: Path):
    data, lib, structure = nissan_setup(tmp_path, NISSAN_CODES)
    root, coll = tmp_path / "Bibliotheque", tmp_path
    structure.write_text(STRUCTURE.format(root=root, coll=coll))
    build_db.build(data, structure)
    root.mkdir()
    moves, stats, (done, errors) = run(data, root, coll, structure)
    folder = root / "Auto/Manuels-constructeurs/Nissan/Nissan-J10-07j10f"
    names = sorted(p.name for p in folder.iterdir())
    assert errors == [] and names[:5] == ["00-Sommaire.pdf", "01-GI.pdf", "02-EM.pdf", "03-ECH.pdf", "04-ECM.pdf"]
    assert "manuel à chapitres : laissé en place" not in stats


def test_books_of_a_series_go_to_a_series_folder_with_their_volume_number(tmp_path: Path):
    data, coll, root, structure = setup(
        tmp_path,
        [
            ("Hamilton - L'aube de la nuit - 1 - Emergence.epub", "Romans/Science-fiction", "Hamilton, Peter F", None),
            ("Hamilton - L'aube de la nuit - 2 - Expansion.epub", "Romans/Science-fiction", "Hamilton, Peter F", None),
            ("Manhattan.epub", "Romans/Science-fiction", "Hamilton, Peter F", None),
        ],
    )
    _, _, (done, errors) = run(data, root, coll, structure)
    assert (done, errors) == (3, [])
    folder = root / "Romans/Science-fiction/Hamilton_Peter_F"
    assert (folder / "L_aube_de_la_nuit/01-Hamilton-L_aube_de_la_nuit-1-Emergence.epub").exists()
    assert (folder / "L_aube_de_la_nuit/02-Hamilton-L_aube_de_la_nuit-2-Expansion.epub").exists()
    assert (folder / "Manhattan.epub").exists()  # not part of a series: stays at the author's level


def test_files_hidden_as_duplicates_go_to_the_doublons_folder_and_come_back_when_unhidden(tmp_path: Path):
    data, coll, root, structure = setup(
        tmp_path,
        [
            ("Dune.epub", "Romans/Science-fiction", "Herbert, Frank", None),
            ("Dune copie.epub", "Romans/Science-fiction", "Herbert, Frank", None),
        ],
    )
    man = sqlite3.connect(data / "manifest.db")
    man.executescript(
        "CREATE TABLE IF NOT EXISTS hidden_files (sha1 TEXT PRIMARY KEY, hidden_at TEXT DEFAULT (datetime('now')));"
    )
    man.execute("INSERT INTO hidden_files(sha1) VALUES (?)", (f"{1:040d}",))
    man.commit()
    build_db.build(data, structure)
    _, _, (done, errors) = run(data, root, coll, structure)
    assert errors == [] and done == 2
    assert (root / "Doublons/Romans/Science-fiction/Herbert_Frank/Dune_copie.epub").exists() and (
        root / "Romans/Science-fiction/Herbert_Frank/Dune.epub"
    ).exists()
    assert organize.plan(data, root, coll, structure)[0] == []  # nothing more to do
    man.execute("DELETE FROM hidden_files")
    man.commit()
    build_db.build(data, structure)
    moves, _ = organize.plan(data, root, coll, structure)
    assert [m.src.name for m in moves] == ["Dune_copie.epub"] and "Doublons" not in str(moves[0].dst)


def test_names_are_ascii_without_spaces_and_short():
    assert (
        organize.clean_file_name("Étoile du matin: l'œuvre (2ᵉ éd) [Eyrolles] - Zoë Œdipe.PDF")
        == "Etoile_du_matin_l_oeuvre_2e_ed_Eyrolles-Zoe_OEdipe.pdf"
    )
    assert (
        organize.clean_file_name(
            "Livre Roman bouquin francais epub pdf ebook elivre ibooks iphone ipad-Les Ummites - J-P Petit.epub"
        )
        == "Les_Ummites-J-P_Petit.epub"
    )
    assert organize.clean_segment("Dick, Philip K") == "Dick_Philip_K"
    assert (
        organize.clean_file_name("日本語.epub") == "_.epub"
    )  # nothing Latin left: the collision suffix tells files apart
    long = organize.clean_file_name(
        "Computer Organization and Design, The Hardware Software Interface (4th ed, 2009) {Scan} - [Elsevier] - David a Patterson.pdf"
    )
    assert len(long) <= organize.MAX_STEM + 4 and long.endswith(".pdf") and long.isascii() and " " not in long
