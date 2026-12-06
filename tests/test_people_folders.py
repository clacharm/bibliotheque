from biblio.people import folder_names, sort_name


def test_sort_name_puts_the_surname_first():
    assert sort_name("Philip K. Dick") == "Dick, Philip K"
    assert sort_name("Dick,Philip K") == "Dick, Philip K"
    assert sort_name("Dick, Philip K_") == "Dick, Philip K"
    assert sort_name("Scheer K.-H.") == "Scheer, K.-H"
    assert sort_name("Ursula K. Le Guin") == "Le Guin, Ursula K"
    assert sort_name("Homère") == "Homère"


def test_one_folder_per_person_from_the_commonest_spelling():
    rows = [("dick p", "Philip K. Dick")] * 3 + [("dick p", "Dick,Philip K"), ("dick p", "Dick, Phillip K")]
    assert folder_names(rows) == {"dick p": "Dick, Philip K"}
