import sqlite3
from contextlib import closing

import pytest

from harness import store


def test_missing_initialized_database_cannot_recreate_a_fresh_history(tmp_path):
    store.initialize(tmp_path, "fixture")
    path = tmp_path / "state.sqlite3"
    path.rename(tmp_path / "saved-test-database")
    with pytest.raises(store.StateConflict, match="missing"):
        store.initialize(tmp_path, "fixture")
    assert not path.exists()


def test_unrelated_unversioned_database_keeps_its_contents(tmp_path):
    path = tmp_path / "state.sqlite3"
    path.touch(mode=0o600)
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE example(txt)")
    with pytest.raises(store.StateConflict, match="Unrecognized"):
        store.initialize(tmp_path, "fixture")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT name FROM sqlite_schema").fetchall() == [("example",)]
