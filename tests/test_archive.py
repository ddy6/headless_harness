from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from test_maintenance import prepare_team, retire

from harness import archive, lifecycle, maintenance, store


def test_visibility_is_reversible_and_preserves_history_across_backup(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "registry"))
    project, deployment, _, root = prepare_team(tmp_path)
    with store.connect(deployment.directory, deployment.id) as db:
        retire(db, root)
        original = archive.lookup(db, root.lineage)
        assert original["eligible"] and not original["archived"]
        before = lifecycle.history(db, root.lineage)
        with pytest.raises(store.StateConflict, match="Refresh"):
            archive.set_archived(db, root.lineage, archived=True, expected_epoch=root.epoch + 1)
        saved = archive.set_archived(db, root.lineage, archived=True)
        assert saved["changed"] and saved["revision"] > original["revision"]
        assert not archive.set_archived(db, root.lineage, archived=True)["changed"]
        assert archive.list_retired(db, archived=False) == []
        assert archive.list_retired(db, archived=True) == [archive.lookup(db, root.lineage)]

    backup, restored = tmp_path / "backup", tmp_path / "restored"
    maintenance.backup(deployment, project, backup)
    with store.connect(deployment.directory, deployment.id) as db:
        result = archive.set_archived(
            db,
            root.lineage,
            archived=False,
            expected_epoch=root.epoch,
            expected_revision=saved["revision"],
        )
        assert result["changed"] and not result["archived"]
        assert not archive.set_archived(db, root.lineage, archived=False)["changed"]
        # The boolean returned to its original value. An old confirmation is still stale.
        with pytest.raises(store.StateConflict, match="Refresh"):
            archive.set_archived(
                db, root.lineage, archived=True, expected_revision=original["revision"]
            )
        history = lifecycle.history(db, root.lineage)
        assert history[:-2] == before
        assert [e["kind"] for e in history[-2:]] == ["root-archived", "root-unarchived"]
    maintenance.restore(backup, restored)
    assert maintenance.compare(deployment, restored)["changed_tables"] == [
        "events",
        "sqlite_sequence",
    ]
    with store.connect(restored, deployment.id, readonly=True) as db:
        assert archive.lookup(db, root.lineage) == {
            k: v for k, v in saved.items() if k != "changed"
        }


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE lineages SET retired=0 WHERE id=?",
        "UPDATE generations SET phase='parked' WHERE lineage=?",
        "UPDATE generations SET native_thread=NULL WHERE lineage=?",
        "UPDATE launch_intents SET phase='failed' WHERE lineage=?",
        "DELETE FROM retirements WHERE lineage=?",
        "UPDATE writer_receipts SET epoch=epoch+1 WHERE lineage=? AND disposition='released'",
        "UPDATE writer_receipts SET disposition='parked' WHERE lineage=?",
        "UPDATE events SET detail='{}' WHERE lineage=? AND kind='retired'",
        "UPDATE events SET detail='[' WHERE lineage=? AND kind='retired'",
        "DELETE FROM events WHERE lineage=? AND kind='retired'",
    ],
)
def test_incomplete_retirement_is_visible_and_has_no_archive_action(active, damage):
    db, _, _, root = active
    retire(db, root)
    archive.set_archived(db, root.lineage, archived=True)
    db.execute(damage, (root.lineage,))
    item = archive.lookup(db, root.lineage)
    assert not item["eligible"] and not item["archived"] and item["reason"]
    assert archive.list_retired(db, archived=False) == [item]
    events = db.execute("SELECT count(*) FROM events").fetchone()[0]
    for desired in (True, False):
        with pytest.raises(store.StateConflict) as error:
            archive.set_archived(db, root.lineage, archived=desired)
        assert str(error.value) == item["reason"]
    assert db.execute("SELECT count(*) FROM events").fetchone()[0] == events


def test_concurrent_writers_append_one_event(bound_team):
    directory, _, root = bound_team
    with store.connect(directory, "team") as db:
        retire(db, root)
    ready = Barrier(2)

    def request():
        ready.wait(timeout=5)
        with store.connect(directory, "team") as db:
            return archive.set_archived(db, root.lineage, archived=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [pool.submit(request) for _ in range(2)]
        results = [request.result() for request in requests]
    assert sorted(item["changed"] for item in results) == [False, True]
    assert results[0]["revision"] == results[1]["revision"]
    with store.connect(directory, "team", readonly=True) as db:
        assert (
            db.execute("SELECT count(*) FROM events WHERE kind='root-archived'").fetchone()[0] == 1
        )


def test_exec_failure_and_legacy_retired_flag_do_not_prove_release(active):
    db, _, _, _ = active
    failed = store.reserve_launch(
        db,
        "failed",
        expected_epoch=0,
        config_digest="fixture",
        role_revision="fixture",
        worktree=".",
    )
    store.launch_attempt(db, failed)
    store.record_exec_failure(db, failed, FileNotFoundError(2, "fixture"))
    with pytest.raises(store.StateConflict):
        archive.set_archived(db, failed["lineage"], archived=True)
    db.execute("UPDATE lineages SET retired=1 WHERE id=?", (failed["lineage"],))
    with pytest.raises(store.StateConflict):
        archive.set_archived(db, failed["lineage"], archived=True)
    assert not archive.list_retired(db, archived=False)[0]["eligible"]
