import pytest


@pytest.fixture(autouse=True)
def trash(tmp_path, monkeypatch):
    """Processed originals go to the Mac's trash: a throw-away one in every test, never the real ~/.Trash."""
    folder = tmp_path / "mac-trash"
    folder.mkdir()
    monkeypatch.setenv("BIBLIO_TRASH", str(folder))
    return folder
