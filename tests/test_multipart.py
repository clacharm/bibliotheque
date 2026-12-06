from biblio.multipart import Part, duplicate_groups, group_parts, is_chapter, part_order, title_of


def part(path: str, sha: str = "x") -> Part:
    return Part(path=path, name=path.rsplit("/", 1)[1], sha1=sha, dest="/d/" + sha, size=1)


R = "/Users/x/CloudDocs/Livre PDF /Mecanique  Auto/revues techniques/"


def test_chapter_names():
    for ok in ("00.pdf", "00a.pdf", "03B.PDF", "010.pdf", "sommaire.pdf", "SOMMAIRE.PDF"):
        assert is_chapter(ok), ok
    for ko in ("AT.pdf", "notice.pdf", "1234.pdf", "00a.epub", "readme.txt"):
        assert not is_chapter(ko), ko


def test_reading_order_puts_toc_first_and_treats_010_as_ten():
    names = ["02.pdf", "010.pdf", "01b.pdf", "sommaire.pdf", "00a.pdf", "01a.pdf", "011.pdf"]
    assert sorted(names, key=part_order) == [
        "sommaire.pdf", "00a.pdf", "01a.pdf", "01b.pdf", "02.pdf", "010.pdf", "011.pdf",
    ]  # fmt: skip


def test_a_directory_of_chapters_becomes_one_manual():
    files = [part(f"{R}Alfa Romeo/159 (05-)/{n}.pdf", n) for n in ("01a", "00a", "sommaire", "02")]
    files.append(part(f"{R}Alfa Romeo/159 (05-)/notice.pdf", "n"))  # a stray file does not break the group
    groups = group_parts(files)
    assert list(groups) == ["Alfa Romeo/159 (05-)"]
    assert [p.name for p in groups["Alfa Romeo/159 (05-)"]] == ["sommaire.pdf", "00a.pdf", "01a.pdf", "02.pdf"]
    assert title_of("Alfa Romeo/159 (05-)") == "Alfa Romeo-159 (05-)"


def test_code_named_sections_and_small_folders_are_left_alone():
    nissan = [part(f"{R}Nissan/J10/data/{n}.pdf", n) for n in ("AT", "AV", "BR", "BL")]
    few = [part(f"{R}Audi/A4/{n}.pdf", n) for n in ("01", "02")]
    mostly_other = [part(f"{R}Fiat/Punto/{n}.pdf", n) for n in ("01", "02", "03", "a", "b", "c", "d", "e")]
    assert group_parts(nissan + few + mostly_other) == {}


def test_deeper_folders_join_all_levels():
    files = [part(f"{R}Citroen/C4/Picasso (07-)/{n}.pdf", n) for n in ("01", "02", "03")]
    assert title_of(next(iter(group_parts(files)))) == "Citroen-C4-Picasso (07-)"


def test_files_outside_the_configured_root_are_ignored():
    files = [part(f"/elsewhere/book/{n}.pdf", n) for n in ("01", "02", "03")]
    assert group_parts(files) == {}


def names_of(group):
    return [p.name for p in group]


def test_page_range_files_form_one_manual_titled_like_the_folder():
    files = [part(f"{R}Peugeot/807 (02-)/807 (02-)/{n}.pdf", n) for n in ("40-49", "10-16", "20-26")]
    groups = group_parts(files)
    ((rel_dir, group),) = groups.items()
    assert title_of(rel_dir) == "Peugeot-807 (02-)"
    assert names_of(group) == ["10-16.pdf", "20-26.pdf", "40-49.pdf"]


def test_numbered_headings_and_shared_prefixes_are_grouped_in_natural_order():
    headings = [
        part(f"{R}Mitsubishi/L200/{n}.pdf", n)
        for n in ("11B MOTEUR", "00 GENERALITES", "11A MOTEUR", "12 LUBRIFICATION")
    ]
    prefixed = [part(f"{R}Renault/1 - Manuels de réparation/Megane II/MR364MEGANE{n}.pdf", str(n)) for n in (10, 2, 1)]
    groups = group_parts(headings + prefixed)
    assert names_of(groups["Mitsubishi/L200"])[0] == "00 GENERALITES.pdf"
    mega = groups["Renault/1 - Manuels de réparation/Megane II"]
    assert names_of(mega) == ["MR364MEGANE1.pdf", "MR364MEGANE2.pdf", "MR364MEGANE10.pdf"]
    assert title_of("Renault/1 - Manuels de réparation/Megane II") == "Renault-Megane II"


def test_section_codes_need_a_big_folder_and_distinct_documents_stay_apart():
    codes = [
        part(f"{R}Renault/Scenic I/{n}.pdf", n)
        for n in ("BVAUTO", "CARNET", "CARROS", "DIESEL", "ESSENCE", "FREINS", "ELEC", "CLIM")
    ]
    few_codes = [part(f"{R}Peugeot/306/{n}.pdf", n) for n in ("diesel", "essence", "essence2")]
    rtas = [part(f"{R}Peugeot_Vrac/RTA Peugeot {n}.pdf", n) for n in ("106", "205", "306")]
    assert list(group_parts(codes + few_codes + rtas)) == ["Renault/Scenic I"]


def test_section_coded_nissan_folders_are_not_merged_by_the_loose_rules():
    nissan = [
        part(f"{R}Nissan manuels constructeur/J10/data/{n}.pdf", n) for n in "AT AV BR BL EM EC FE GI HA LC MA".split()
    ]
    assert group_parts(nissan) == {}


def test_titles_ignore_the_repair_manual_folder_even_with_decomposed_accents():
    import unicodedata

    nfd = unicodedata.normalize("NFD", "Renault/1 - Manuels de réparation/Alpine")
    assert title_of(nfd) == "Renault-Alpine"


def test_one_folder_holding_several_numbered_manuals_gives_one_group_per_number():
    d = f"{R}Renault/1 - Manuels de réparation/Scenic II/"
    files = [part(f"{d}MR370SCENIC{n}.pdf", f"a{n}") for n in (1, 2, 3, 6)]
    files += [part(f"{d}MR372SCENIC{n}.pdf", f"b{n}") for n in (1, 2, 3)]
    files += [part(f"{d}MR371SCENIC5.pdf", "c")]
    groups = group_parts(files)
    assert sorted(groups) == [
        "Renault/1 - Manuels de réparation/Scenic II/MR370",
        "Renault/1 - Manuels de réparation/Scenic II/MR372",
    ]


def test_oddly_named_chapters_and_help_files_join_their_manual():
    d = f"{R}Renault/Twingo I/"
    files = [part(f"{d}{n}.pdf", n) for n in ("sommaire", "01", "02_", "03a", "11_1", "AIDE")]
    (group,) = group_parts(files).values()
    assert names_of(group)[-1] == "AIDE.pdf" and "02_.pdf" in names_of(group) and "11_1.pdf" in names_of(group)


def test_the_same_manual_stored_in_two_folders_is_one_group_only():
    a = [part(f"{R}Renault/Logan/logan/MR388LOGAN{n}.pdf", f"s{n}") for n in (1, 2, 3)]
    b = [part(f"{R}Renault/Logan (05-)/Logan MR/MR388LOGAN{n}.pdf", f"s{n}") for n in (1, 2, 3)]
    groups = group_parts(a + b)
    assert len(groups) == 2 and len(duplicate_groups(groups)) == 1
