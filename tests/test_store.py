import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

import pytest

from harness import store


def reserve(db, alias="engine"):
    return store.reserve_launch(
        db,
        alias,
        expected_epoch=0,
        config_digest="config",
        role_revision="role",
        worktree="/fixture",
    )


def test_two_callers_get_single_reservation_and_distinct_events(tmp_path):
    ready = Barrier(2)

    def attempt():
        ready.wait(timeout=4)
        store.initialize(tmp_path, "deployment")
        with store.connect(tmp_path, "deployment") as db:
            try:
                return reserve(db)
            except store.StateConflict:
                return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))
    (reservation,) = [item for item in results if item]
    with store.connect(tmp_path, "deployment") as db:
        assert [r["phase"] for r in store.seats(db)] == ["reserved"]
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert [row[0] for row in db.execute("SELECT seq FROM events ORDER BY seq")] == [1, 2]
        store.launch_attempt(db, reservation)
        with pytest.raises(store.StateConflict):
            store.launch_attempt(db, reservation)
        assert store.seats(db)[0]["launch_state"] == "attempted"
    assert (tmp_path / "state.sqlite3").stat().st_mode & 0o077 == 0
    with pytest.raises(store.StateConflict):
        store.initialize(tmp_path, "different-deployment")


def test_binding_is_atomic_and_bound_to_the_reserved_epoch(tmp_path):
    store.initialize(tmp_path, "deployment")
    with store.connect(tmp_path, "deployment") as db:
        res = reserve(db)
        store.launch_attempt(db, res)
        child = {
            "child": "c1",
            "parent": "parent",
            "slot": "reviewer",
            "ordinal": 0,
            "role": "luna",
            "model": "fixture",
            "effort": "medium",
        }
        kwargs = {
            "parent": "parent",
            "endpoint": "fixture-endpoint",
            "policy": {"source": "fixture-only"},
        }
        with pytest.raises(store.StateConflict):
            store.commit_binding(
                db, res, **kwargs, children=[child, {**child, "child": "c2", "parent": "wrong"}]
            )
        assert db.execute("SELECT COUNT(*) FROM child_bindings").fetchone()[0] == 0
        s = store.seats(db)[0]
        assert (s["phase"], s["launch_state"], s["native_thread"]) == (
            "reserved",
            "attempted",
            None,
        )
        with pytest.raises(store.StateConflict):
            store.commit_binding(db, {**res, "nonce": "other"}, **kwargs, children=[])
        store.commit_binding(db, res, **kwargs, children=[child])
        assert store.seats(db)[0]["phase"] == "active"
        assert db.execute("SELECT child FROM child_bindings").fetchone()[0] == "c1"
        with pytest.raises(store.StateConflict):
            store.commit_binding(db, res, **kwargs, children=[child])


def test_crash_after_outside_effect_preserves_uncertain_attempt(tmp_path):
    store.initialize(tmp_path, "deployment")
    with store.connect(tmp_path, "deployment") as db:
        r = reserve(db)
    # A separate process records the attempt, writes a harmless effect, and exits without a receipt.
    source = """import os, sys
from pathlib import Path
from harness import store
path=Path(sys.argv[1])
with store.connect(path, 'deployment') as db:
    store.reserve_effect(db, 'operation', sys.argv[2], 1, 'fixture-write', {'value': 1})
with (path/'outside').open('x') as f:
    f.write('once')
os._exit(17)
"""
    child = subprocess.run(
        [sys.executable, "-c", source, str(tmp_path), r["lineage"]],
        env={**os.environ, "PYTHONPATH": str(Path(store.__file__).resolve().parents[1])},
    )
    assert child.returncode == 17 and (tmp_path / "outside").read_text() == "once"
    with store.connect(tmp_path, "deployment") as db:
        with pytest.raises(store.UnresolvedEffect):
            store.reserve_effect(db, "operation", r["lineage"], 1, "fixture-write", {"value": 1})
        with pytest.raises(store.StateConflict):
            store.record_effect(db, "operation", r["lineage"], 2, "confirmed", {})
        store.record_effect(db, "operation", r["lineage"], 1, "confirmed", {"receipt": "retained"})
        store.record_effect(db, "operation", r["lineage"], 1, "confirmed", {"receipt": "retained"})
        with pytest.raises(store.StateConflict):
            store.record_effect(db, "operation", r["lineage"], 1, "denied", {})
        assert (
            db.execute("SELECT COUNT(*) FROM events WHERE kind='effect-recorded'").fetchone()[0]
            == 1
        )


def test_upgrade_backs_up_consistent_database_specs_and_attachments(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(store, "MIGRATIONS", store.MIGRATIONS[:1])
        store.initialize(tmp_path, "deployment")
        with store.connect(tmp_path, "deployment") as db:
            reserve(db)
    assets = tmp_path / "attachments"
    assets.mkdir(mode=0o700)
    (assets / "fixture").write_bytes(b"example")
    store.initialize(tmp_path, "deployment")
    (backup,) = list((tmp_path / "backups").glob("*.sqlite3"))
    with closing(sqlite3.connect(backup)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert db.execute("SELECT alias FROM lineages").fetchone()[0] == "engine"
    meta = json.loads(backup.with_suffix(".json").read_bytes())
    assert meta["database_sha256"] == hashlib.sha256(backup.read_bytes()).hexdigest()
    assert meta["generation_specs"][0]["config_digest"] == "config"
    assert meta["attachment_sha256"] == {"fixture": hashlib.sha256(b"example").hexdigest()}
    store.initialize(tmp_path, "deployment")
    assert len(list((tmp_path / "backups").glob("*.sqlite3"))) == 1


def test_readonly_and_newer_schema_fail_without_mutation(tmp_path):
    store.initialize(tmp_path, "deployment")
    with store.connect(tmp_path, "deployment", readonly=True) as db:
        with pytest.raises(sqlite3.OperationalError):
            reserve(db)
    with closing(sqlite3.connect(tmp_path / "state.sqlite3")) as db:
        db.execute("PRAGMA user_version=999")
    with pytest.raises(store.StateConflict, match="newer"):
        store.initialize(tmp_path, "deployment")


def test_native_identity_cannot_occupy_both_parent_and_child_bindings(tmp_path):
    store.initialize(tmp_path, "deployment")
    child = {
        "child": "child-a",
        "parent": "parent-a",
        "slot": "reviewer",
        "ordinal": 0,
        "role": "luna",
        "model": "fixture",
        "effort": "medium",
    }
    with store.connect(tmp_path, "deployment") as db:
        first, other = reserve(db), reserve(db, "review")
        store.launch_attempt(db, first)
        store.launch_attempt(db, other)
        args = {"endpoint": "fixture", "policy": {"source": "fixture"}}
        store.commit_binding(db, first, parent="parent-a", children=[child], **args)
        with pytest.raises(store.StateConflict):
            store.commit_binding(db, other, parent="child-a", children=[], **args)
        with pytest.raises(store.StateConflict):
            store.commit_binding(
                db,
                other,
                parent="parent-b",
                children=[{**child, "child": "parent-a", "parent": "parent-b"}],
                **args,
            )
        assert store.seats(db)[1]["phase"] == "reserved"
