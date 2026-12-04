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


def test_read_only_status_preserves_crash_wal_until_explicit_reconciliation(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    store.initialize(tmp_path, "fixture")
    source = """import os, sys
from pathlib import Path
from harness import store
with store.connect(Path(sys.argv[1]), 'fixture') as db:
    store.reserve_launch(db,'engine',expected_epoch=0,config_digest='x',role_revision='y',worktree='fixture')
    os._exit(19)
"""
    result = subprocess.run(
        [sys.executable, "-c", source, str(tmp_path)],
        env={**os.environ, "PYTHONPATH": str(Path(store.__file__).resolve().parents[1])},
    )
    assert result.returncode == 19
    wal = tmp_path / "state.sqlite3-wal"
    original = wal.read_bytes()
    assert original
    with pytest.raises(store.UnresolvedEffect, match="checkpoint"):
        with store.connect(tmp_path, "fixture", readonly=True):
            pass
    assert wal.read_bytes() == original
    store.initialize(tmp_path, "fixture")
    before = {f.name: f.read_bytes() for f in tmp_path.iterdir() if f.is_file()}
    with store.connect(tmp_path, "fixture", readonly=True) as db:
        assert store.seats(db)[0]["alias"] == "engine"
    assert {f.name: f.read_bytes() for f in tmp_path.iterdir() if f.is_file()} == before
