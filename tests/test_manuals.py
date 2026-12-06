import sqlite3
from pathlib import Path

from PIL import Image
from pypdf import PdfReader

from biblio import build_db, merge_manuals
from biblio.classify import SCHEMA as CLASSIFICATION_SCHEMA
from biblio.copy_books import SCHEMA as MANIFEST_SCHEMA

STRUCTURE = 'library_root = "{lib}"\nunsorted = "_A-classer"\n'


def pdf(path: Path, shade: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (120, 160), (shade, 80, 120)).save(path, "PDF")


def setup(tmp_path: Path, chapters: list[str], not_copied: tuple[str, ...] = ()) -> tuple[Path, Path, Path]:
    data, lib = tmp_path / "data", tmp_path / "Bibliotheque"
    data.mkdir()
    structure = tmp_path / "structure.toml"
    structure.write_text(STRUCTURE.format(lib=lib))
    folder = tmp_path / "Mecanique  Auto" / "revues techniques" / "Alfa Romeo" / "159 (05-)"
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA)
    for i, name in enumerate(chapters):
        f = folder / name
        pdf(f, 10 * (i + 1))
        copied = name not in not_copied
        m.execute(
            "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES (?, ?, '.pdf', 5, ?, ?, ?)",
            (
                str(f),
                name,
                f"sha{i}" if copied else None,
                str(f) if copied else None,
                "copied" if copied else "pending",
            ),
        )
        m.execute(
            "INSERT INTO classification(path, category, source)"
            " VALUES (?, 'Auto/Manuels-constructeurs/Alfa Romeo', 'rule')",
            (str(f),),
        )
    m.commit()
    return data, lib, structure


def library_rows(data: Path):
    db = sqlite3.connect(data / "library.db")
    works = db.execute("SELECT id, title, category FROM works").fetchall()
    files = db.execute("SELECT part, path FROM files ORDER BY part_order").fetchall()
    return works, files


def test_chapters_are_one_work_in_reading_order_and_never_separate_books(tmp_path: Path):
    data, _, structure = setup(tmp_path, ["01a.pdf", "sommaire.pdf", "00a.pdf", "02.pdf"])
    build_db.build(data, structure)
    works, files = library_rows(data)
    assert works == [(1, "Alfa Romeo-159 (05-)", "Auto/Manuels-constructeurs/Alfa Romeo")]
    assert [p for p, _ in files] == ["Sommaire", "00a", "01a", "02"]


def test_only_complete_manuals_are_merged_and_chapters_are_left_alone(tmp_path: Path):
    data, lib, structure = setup(tmp_path, ["00a.pdf", "01.pdf", "02.pdf"], not_copied=("02.pdf",))
    res = merge_manuals.run(data, lib, structure)
    assert res["incomplete"] == 1 and res["merged"] == 0 and not lib.exists()


def test_merge_creates_one_pdf_with_bookmarks_and_the_library_shows_only_it(tmp_path: Path):
    data, lib, structure = setup(tmp_path, ["sommaire.pdf", "00a.pdf", "01.pdf"])
    res = merge_manuals.run(data, lib, structure)
    assert res["merged"] == 1 and res["failed"] == 0
    target = lib / "Auto/Manuels-constructeurs/Alfa Romeo/Alfa Romeo-159 (05-).pdf"
    reader = PdfReader(str(target))
    assert len(reader.pages) == 3
    assert [o.title for o in reader.outline] == ["Sommaire", "00a", "01"]

    build_db.build(data, structure)
    works, files = library_rows(data)
    assert len(works) == 1 and files == [(None, str(target))]  # the chapters no longer appear
    assert merge_manuals.run(data, lib, structure)["already"] == 1  # idempotent
    assert all(
        (Path(p)).is_file() for p in (data.parent / "Mecanique  Auto/revues techniques/Alfa Romeo/159 (05-)/00a.pdf",)
    )


def text_pdf(path: Path, lines: list[str]) -> None:
    """A minimal one-page PDF whose text pypdf can read back (one line per entry)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "BT /F1 11 Tf 14 TL 40 780 Td " + " ".join(f"({ln}) Tj T*" for ln in lines) + " ET"
    objs = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Contents 4 0 R"
        " /Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(body)} >>\nstream\n{body}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = "%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n" + "".join(f"{o:010d} 00000 n \n" for o in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    path.write_bytes(out.encode("latin-1"))


NISSAN_TOC = ["SERIE DES MODELES J10", "GI Generalites", "EM Elements du Moteur", "EC Systeme de Gestion Moteur",
              "BR Systeme de Freinage", "BRC Commande de Freinage", "EXTExterieur", "EX Echappement", "MA Entretien",
              "TABLE DE REFERENCE RAPIDE"]  # fmt: skip


def nissan_setup(tmp_path: Path, codes: list[str], toc_copied: bool = True):
    data, lib = tmp_path / "data", tmp_path / "Bibliotheque"
    data.mkdir()
    structure = tmp_path / "structure.toml"
    structure.write_text(STRUCTURE.format(lib=lib))
    folder = (
        tmp_path / "Mecanique  Auto" / "revues techniques" / "Nissan manuels constructeur" / "J10" / "data" / "07j10f"
    )
    m = sqlite3.connect(data / "manifest.db")
    m.executescript(MANIFEST_SCHEMA + CLASSIFICATION_SCHEMA)
    for code in ["fwd", *codes]:
        f = folder / f"{code}.pdf"
        if code == "fwd":
            text_pdf(f, NISSAN_TOC)
        else:
            pdf(f, 50)
        ok = code != "fwd" or toc_copied
        m.execute(
            "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES (?, ?, '.pdf', 5, ?, ?, ?)",
            (str(f), f.name, f"s_{code}" if ok else None, str(f) if ok else None, "copied" if ok else "pending"),
        )
        m.execute(
            "INSERT INTO classification(path, category, source)"
            " VALUES (?, 'Auto/Manuels-constructeurs/Nissan', 'rule')",
            (str(f),),
        )
    m.commit()
    return data, lib, structure


NISSAN_CODES = ["MA", "BRC", "ECM", "EXT", "GI", "EM", "BR", "ECH", "EX", "ek", "ZZ"]  # no EC file, only variants


def test_nissan_sections_follow_the_table_of_contents_file(tmp_path: Path):
    data, lib, structure = nissan_setup(tmp_path, NISSAN_CODES)
    build_db.build(data, structure)
    works, files = library_rows(data)
    assert [w[1] for w in works] == ["Nissan-J10-07j10f"]
    assert [p for p, _ in files] == [
        "Sommaire", "GI", "EM", "ECH", "ECM", "BR", "BRC", "EXT", "EX", "MA", "EK", "ZZ",
    ]  # fmt: skip


def test_without_a_readable_toc_nothing_is_grouped_or_guessed(tmp_path: Path):
    data, lib, structure = nissan_setup(tmp_path, NISSAN_CODES, toc_copied=False)
    build_db.build(data, structure)
    works, _ = library_rows(data)
    assert len(works) == len(NISSAN_CODES)  # every file stays a separate book until the TOC is there


def test_section_coded_manuals_are_kept_as_a_folder_not_merged(tmp_path: Path):
    data, lib, structure = nissan_setup(tmp_path, NISSAN_CODES)
    res = merge_manuals.run(data, lib, structure)
    assert res["merged"] == 0 and res["kept_as_folder"] == 1 and not lib.exists()


def test_a_manual_that_gains_a_chapter_is_merged_again_without_leaving_the_old_pdf(tmp_path: Path):
    data, lib, structure = setup(tmp_path, ["sommaire.pdf", "00a.pdf", "01.pdf"])
    merge_manuals.run(data, lib, structure)
    target = lib / "Auto/Manuels-constructeurs/Alfa Romeo/Alfa Romeo-159 (05-).pdf"
    assert len(PdfReader(str(target)).pages) == 3

    extra = tmp_path / "Mecanique  Auto" / "revues techniques" / "Alfa Romeo" / "159 (05-)" / "AIDE.pdf"
    pdf(extra, 200)
    m = sqlite3.connect(data / "manifest.db")
    m.execute(
        "INSERT INTO files(path, name, ext, size, sha1, dest, status) VALUES (?, 'AIDE.pdf', '.pdf', 5, 'shaX', ?, 'copied')",
        (str(extra), str(extra)),
    )
    m.execute(
        "INSERT INTO classification(path, category, source) VALUES (?, 'Auto/Manuels-constructeurs/Alfa Romeo', 'rule')",
        (str(extra),),
    )
    m.commit()
    res = merge_manuals.run(data, lib, structure)
    assert res["merged"] == 1 and res["already"] == 0
    assert len(PdfReader(str(target)).pages) == 4 and [o.title for o in PdfReader(str(target)).outline][-1] == "aide"
    assert merge_manuals.run(data, lib, structure)["already"] == 1
