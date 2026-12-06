import gzip
import sqlite3
import time

import pytest

from biblio import backup


def make_db(data):
    data.mkdir(exist_ok=True)
    db = sqlite3.connect(data / "manifest.db")
    db.execute("CREATE TABLE t(x)")
    db.execute("INSERT INTO t VALUES (1)")
    db.commit()
    db.close()


def test_snapshot_is_a_readable_copy_and_skipped_when_nothing_changed(tmp_path):
    make_db(tmp_path)
    first = backup.snapshot(tmp_path)
    assert first and first.name.startswith("manifest-")
    restored = tmp_path / "restored.db"
    restored.write_bytes(gzip.decompress(first.read_bytes()))
    assert sqlite3.connect(restored).execute("SELECT x FROM t").fetchone() == (1,)
    assert backup.snapshot(tmp_path) is None  # unchanged: no second snapshot
    time.sleep(1.1)
    db = sqlite3.connect(tmp_path / "manifest.db")
    db.execute("INSERT INTO t VALUES (2)")
    db.commit()
    assert backup.snapshot(tmp_path) is not None


def test_prune_keeps_recent_and_one_per_day(tmp_path):
    for day in (1, 2):
        for h in range(8):
            (tmp_path / f"manifest-202610{day:02d}-{h:02d}0000.db.gz").write_bytes(b"x")
    gone = backup.prune(tmp_path)
    left = [p.name for p in backup.snapshots(tmp_path)]
    assert (
        len(left) + len(gone) == 16
        and "manifest-20261001-070000.db.gz" in left
        and "manifest-20261002-070000.db.gz" in left
    )
    assert len(left) == 10 and "manifest-20261001-000000.db.gz" not in left


def test_offline_keeps_snapshots_and_the_next_run_sends(tmp_path, monkeypatch):
    make_db(tmp_path)
    network = {"up": False}
    sent = []
    monkeypatch.setattr(backup, "online", lambda remote: network["up"])
    monkeypatch.setattr(backup, "push", lambda folder, remote: sent.append(len(backup.snapshots(folder))) or True)
    result = backup.run(tmp_path, "dropbox:x")
    assert result["waiting"] and not sent and backup.snapshots(tmp_path / "backup" / "auto")
    network["up"] = True
    assert backup.run(tmp_path, "dropbox:x")["sent"] and sent == [1]  # the snapshot made offline goes out now


def stub_remote(monkeypatch, names):
    monkeypatch.setattr(backup, "remote_names", lambda remote: names)
    backup.STATUS.clear()
    backup.STATUS["status"] = "unknown"


def test_a_newer_snapshot_from_another_machine_is_taken_when_nothing_changed_here(tmp_path, monkeypatch):
    make_db(tmp_path)
    backup.write_state(tmp_path, "manifest-20261001-000000-mac.db.gz", backup.last_change(tmp_path / "manifest.db"))
    stub_remote(monkeypatch, ["manifest-20261001-000000-mac.db.gz", "manifest-20261002-000000-linux.db.gz"])
    assert backup.check(tmp_path, "dropbox:x")["status"] == "newer"
    taken = []
    monkeypatch.setattr(backup, "restore", lambda data, remote, force=False: taken.append(force))
    monkeypatch.setattr(backup, "last_change", lambda db: 5.0)
    result = backup.sync_from_remote(tmp_path, "dropbox:x", lambda data: taken.append("rebuilt"))
    assert result["status"] == "restored" and taken == [True, "rebuilt"]


def test_work_done_here_since_the_last_sync_is_never_overwritten(tmp_path, monkeypatch):
    make_db(tmp_path)
    backup.write_state(tmp_path, "manifest-20261001-000000-mac.db.gz", 0.0)  # the file changed since: unsynced work
    stub_remote(monkeypatch, ["manifest-20261002-000000-linux.db.gz"])
    taken = []
    monkeypatch.setattr(backup, "restore", lambda *a, **k: taken.append(1))
    result = backup.sync_from_remote(tmp_path, "dropbox:x", lambda data: None)
    assert result["status"] == "conflict" and not taken
    pushed = []
    monkeypatch.setattr(backup, "online", lambda remote: True)
    monkeypatch.setattr(backup, "push", lambda *a: pushed.append(1) or True)
    assert backup.run(tmp_path, "dropbox:x")["sent"] is False and not pushed  # ours would bury theirs


def test_own_and_older_snapshots_are_not_news(tmp_path, monkeypatch):
    make_db(tmp_path)
    stub_remote(monkeypatch, [f"manifest-20261002-000000-{backup.HOST}.db.gz"])
    assert backup.check(tmp_path, "dropbox:x")["status"] == "current"
    stub_remote(monkeypatch, [])
    assert backup.check(tmp_path, "dropbox:x")["status"] == "none"
    stub_remote(monkeypatch, None)
    assert backup.check(tmp_path, "dropbox:x")["status"] == "offline"


def test_the_server_opens_at_once_whatever_the_network_does(tmp_path, monkeypatch):
    import time

    from fastapi.testclient import TestClient

    from biblio.web import app as webapp

    make_db(tmp_path)
    monkeypatch.setattr(webapp, "DB_PATH", tmp_path / "library.db")
    monkeypatch.setattr(backup, "sync_from_remote", lambda *a, **k: time.sleep(3))
    monkeypatch.setattr(backup, "run", lambda *a, **k: {})
    started = time.monotonic()
    with TestClient(webapp.app):
        assert time.monotonic() - started < 1  # the slow network work runs in the background


def test_a_local_folder_can_hold_the_snapshots(tmp_path, monkeypatch):
    """A machine with a local clone of Dropbox (rclone bisync) reads and writes the snapshots there: no network."""
    from biblio import libpath

    data, store = tmp_path / "data", tmp_path / "dropbox" / "Bibliotheque_Cedric_data" / "manifest"
    data.mkdir()
    monkeypatch.delenv("BIBLIO_BACKUP_REMOTE", raising=False)
    assert backup.remote_for(data) == backup.DEFAULT_REMOTE
    libpath.set_local(data, backup_remote=str(store))
    assert backup.remote_for(data) == str(store)
    assert backup.is_local(str(store)) and not backup.is_local(backup.DEFAULT_REMOTE)
    assert backup.online(str(store)) is False  # not there yet
    store.mkdir(parents=True)
    assert backup.online(str(store)) is True
    monkeypatch.setenv("BIBLIO_BACKUP_REMOTE", "other:manifest")
    assert backup.remote_for(data) == "other:manifest"  # the environment wins
