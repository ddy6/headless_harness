import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from test_lifecycle import evidence, park

from harness import dispatch, jobs, launch, lifecycle, mail, maintenance, store
from harness.config import compile_config, read_config
from harness.discovery import deployment_for, discover
from harness.install import install

GRACE = 30 * 86400
BIG = "s" * mail.INLINE_LIMIT


def prepare_team(base):
    project = base / "fixture-repo"
    subprocess.run(["git", "init", "-q", "--object-format=sha256", project], check=True)
    deploy = deployment_for(discover(project), create=True)
    store.initialize(deploy.directory, deploy.id)
    install(project, "small-team")
    files = read_config(project / ".harness")
    resolved = compile_config(files)
    launch._materialize(
        deploy.directory,
        {
            deploy.directory
            / "role-snapshots"
            / resolved["role_revisions"][name]
            / f"{name}.md": files[role["instructions"]]
            for name, role in resolved["roles"].items()
        },
    )
    roots = []
    with store.connect(deploy.directory, deploy.id) as db:
        mail.approve_roles(db, resolved["routes"]["by_role"])
        for alias in ("engine", "review"):
            spec = resolved["roots"][alias]
            roles = {spec["role"], *(slot["role"] for slot in spec["slots"].values())}
            spec = {
                **spec,
                "instruction_digests": {
                    role: store.fingerprint(files[resolved["roles"][role]["instructions"]])
                    for role in roles
                },
            }
            reservation = store.reserve_launch(
                db,
                alias,
                expected_epoch=0,
                config_digest=resolved["digest"],
                role_revision=spec["role_revision"],
                worktree=str(project),
                spec=spec,
            )
            store.launch_attempt(db, reservation)
            store.commit_binding(
                db,
                reservation,
                parent=alias,
                endpoint="fixture-endpoint",
                policy={"fixture": True},
                children=[],
            )
            roots.append(mail.Root(reservation["lineage"], reservation["epoch"], alias))
    return project, deploy, *roots


@pytest.fixture
def deployed(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private-registry"))
    return prepare_team(tmp_path)


def publish(db, deploy, engine, mid, body):
    return mail.publish(
        db, deploy.directory, engine, to="review", kind="request", body=body, message_id=mid
    )


def acknowledge(db, review, mid):
    claim = mail.claim(db, review, mid)
    assert claim and mail.acknowledge(db, review, review.thread, claim["claim"])
    return claim


def retire(db, review, *, decline=()):
    handoff = park(db, review)
    lifecycle.retire(
        db, review, proof=evidence(db, review, "released", handoff), decline_messages=decline
    )
    (retired_at,) = db.execute(
        "SELECT retired FROM retirements WHERE lineage=?", (review.lineage,)
    ).fetchone()
    return retired_at


def test_backup_restore_images_keep_pins_and_unresolved_effects_after_live_changes(
    deployed, tmp_path
):
    project, deploy, engine, _ = deployed
    note = project / ".harness/roles/luna.md"
    original = note.read_bytes()
    lock = (project / ".harness/lock.json").read_bytes()
    (project / ".harness/unmanaged.txt").write_text("fixture-local setting\n", encoding="utf-8")
    with store.connect(deploy.directory, deploy.id) as db:
        first = publish(db, deploy, engine, "original", {"payload": BIG})
        store.reserve_effect(
            db, "held-fixture", engine.lineage, engine.epoch, "fixture", {"mid": first["id"]}
        )

    saved = tmp_path / "backup"
    receipt = maintenance.backup(deploy, project, saved)
    source = maintenance.inspect_snapshot(saved)
    assert source["git_revision"] == {"algorithm": "sha256", "commit": None}
    assert source["runtime_sha256"] == maintenance.runtime_digest()
    assert len(source["runtime_sha256"]) == 64
    assert receipt["manifest_sha256"] == store.fingerprint(
        (saved / "snapshot.json").read_text(encoding="utf-8")
    )
    assert len(receipt["manifest_sha256"]) == 64
    assert maintenance.compare(deploy, saved)["changed_tables"] == []

    note.write_text("Future portable reviewer content.\n", encoding="utf-8")
    with store.connect(deploy.directory, deploy.id) as db:
        publish(db, deploy, engine, "newer", {"fixture": "later"})
        store.reserve_effect(db, "later-fixture", engine.lineage, engine.epoch, "fixture", {})

    restored = tmp_path / "restored"
    outcome = maintenance.restore(saved, restored)
    assert outcome["isolated"] is True and outcome["external_mutations"] is False
    assert maintenance.inspect_snapshot(restored) == source
    assert (restored / "managed/roles/luna.md").read_bytes() == original != note.read_bytes()
    assert (restored / "managed/lock.json").read_bytes() == lock
    assert not (restored / "managed/unmanaged.txt").exists()
    pinned = next((restored / "role-snapshots").glob("*/luna.md"))
    assert pinned.read_bytes() == original
    assert json.loads((restored / "attachments" / first["digest"]).read_bytes()) == {"payload": BIG}
    changed = maintenance.compare(deploy, restored)
    assert {"effects", "events", "messages"} <= set(changed["changed_tables"])
    assert "Preserve the newer ledger" in changed["next_action"]

    with store.connect(restored, deploy.id, readonly=True) as db:
        assert [row["id"] for row in mail.inbox(db, "review")] == [first["id"]]
        assert [tuple(row) for row in db.execute("SELECT id,status,receipt FROM effects")] == [
            ("held-fixture", "unknown", None)
        ]
    with pytest.raises(store.StateConflict, match="read-only"), store.connect(restored, deploy.id):
        pytest.fail("An isolated restore cannot become a writer")
    with pytest.raises(store.StateConflict, match="read-only"):
        store.initialize(restored, deploy.id)


def test_backup_refuses_unrelated_registered_worktree(deployed, tmp_path):
    _, deploy, _, _ = deployed
    separate = tmp_path / "separate"
    separate.mkdir()
    unrelated_project, unrelated_deploy, _, _ = prepare_team(separate)
    assert unrelated_deploy != deploy
    destination = tmp_path / "mixed-backup"
    with pytest.raises(store.StateConflict, match="same registered deployment"):
        maintenance.backup(deploy, unrelated_project, destination)
    assert not destination.exists()


@pytest.mark.parametrize("kind", ["pending-edit", "missing-pin", "tampered-image"])
def test_backup_restore_rejects_incomplete_or_changed_inputs(deployed, tmp_path, kind):
    project, deploy, _, _ = deployed
    backup = tmp_path / "backup"
    if kind == "tampered-image":
        maintenance.backup(deploy, project, backup)
        (backup / "managed/team.toml").write_text("edited\n", encoding="utf-8")
        with pytest.raises(store.StateConflict, match="inventory"):
            maintenance.restore(backup, tmp_path / "restored")
        assert not (tmp_path / "restored").exists()
        return
    if kind == "pending-edit":
        (project / ".harness/.pending-edit.json").write_text("{}", encoding="utf-8")
        expected = "pending managed edit"
    else:
        next((deploy.directory / "role-snapshots").glob("*/luna.md")).unlink()
        expected = "missing its pinned instruction bytes"
    with pytest.raises(store.StateConflict, match=expected):
        maintenance.backup(deploy, project, backup)
    assert not backup.exists()


def test_retired_recipient_compaction_preserves_pins_replies_shared_bytes_and_replay(
    deployed, tmp_path
):
    project, deploy, engine, review = deployed
    with store.connect(deploy.directory, deploy.id) as db:
        shared_body = {"shared": BIG}
        candidates = {
            name: publish(db, deploy, engine, name, body)
            for name, body in {
                "reclaim": {"unique": BIG},
                "shared": shared_body,
                "pinned": shared_body,
                "with-reply": {"depends": BIG},
                "inline": {"fixture": 9},
            }.items()
        }
        for mid in candidates:
            if mid == "with-reply":
                claim = mail.claim(db, review, mid)
                reply = mail.publish(
                    db,
                    deploy.directory,
                    review,
                    to="engine",
                    kind="reply",
                    body={"ok": True},
                    reply_to=mid,
                    message_id="dependent-reply",
                )
                assert mail.acknowledge(db, review, review.thread, claim["claim"])
                acknowledge(db, engine, reply["id"])
            elif mid == "reclaim":
                claim = mail.claim(db, review, mid)
                mail.reserve_claim_effect(
                    db,
                    review,
                    review.thread,
                    claim["claim"],
                    "recorded-effect",
                    "fixture",
                    {"mid": mid},
                )
                store.record_effect(
                    db,
                    "recorded-effect",
                    review.lineage,
                    review.epoch,
                    "confirmed",
                    {"fixture": True},
                )
                assert mail.acknowledge(
                    db, review, review.thread, claim["claim"], effect="recorded-effect"
                )
            else:
                acknowledge(db, review, mid)
        assert not maintenance.compact(db, deploy.directory, now=9_000_000_000)["candidates"]
        completed = retire(db, review)
        assert not maintenance.compact(db, deploy.directory, now=completed + GRACE - 0.5)[
            "candidates"
        ]
        after_grace = completed + GRACE + 1
        preview = maintenance.compact(db, deploy.directory, now=after_grace)
        assert {entry["id"] for entry in preview["candidates"]} == {
            "reclaim",
            "shared",
            "pinned",
            "inline",
        }
        unique_path = deploy.directory / "attachments" / candidates["reclaim"]["digest"]
        assert unique_path.stat().st_size == candidates["reclaim"]["size"]
        db.execute("INSERT INTO retention_pins VALUES(?,?)", ("pinned", "fixture-rollback"))
        applied = maintenance.compact(db, deploy.directory, apply=True, now=after_grace)
        assert {entry["id"] for entry in applied["candidates"]} == {"reclaim", "shared", "inline"}
        assert applied["attachment_bytes_reclaimed"] == candidates["reclaim"]["size"]
        assert not unique_path.exists()
        for held in ("pinned", "with-reply"):
            assert (deploy.directory / "attachments" / candidates[held]["digest"]).is_file()

        prior = publish(db, deploy, engine, "reclaim", {"unique": BIG})
        assert (prior["id"], prior["digest"], prior["status"]) == (
            "reclaim",
            candidates["reclaim"]["digest"],
            "acked",
        )
        with pytest.raises(store.StateConflict, match="different request"):
            publish(db, deploy, engine, "reclaim", {"new": True})
        assert not unique_path.exists()

    backup = tmp_path / "compacted-backup"
    restored = tmp_path / "compacted-restore"
    maintenance.backup(deploy, project, backup)
    maintenance.restore(backup, restored)
    with store.connect(restored, deploy.id, readonly=True) as db:
        assert {row[0] for row in db.execute("SELECT message FROM message_tombstones")} == {
            "reclaim",
            "shared",
            "inline",
        }
        assert tuple(
            db.execute("SELECT status,receipt FROM effects WHERE id='recorded-effect'").fetchone()
        ) == ("confirmed", '{"fixture":true}')
        assert tuple(
            db.execute("SELECT reply_to,status FROM messages WHERE id='dependent-reply'").fetchone()
        ) == ("with-reply", "acked")


def test_retention_holds_unknown_notices(deployed):
    _, deploy, engine, review = deployed

    def connect():
        return store.connect(deploy.directory, deploy.id)

    with connect() as db:
        publish(db, deploy, engine, "held-notice", {"fixture": True})
        endpoint = dispatch.NoticeEndpoint(review.thread, review.epoch, dispatch.EndpointState.IDLE)
    mail.attempt_notice(
        connect,
        engine,
        "held-notice",
        endpoint,
        sender=lambda _: dispatch.NoticeReceipt(dispatch.NoticeOutcome.AMBIGUOUS, None),
    )
    with connect() as db:
        handoff = park(db, review)
        with pytest.raises(store.UnresolvedEffect, match="unsettled notices"):
            lifecycle.retire(
                db,
                review,
                proof=evidence(db, review, "released", handoff),
                decline_messages=["held-notice"],
            )
        assert not maintenance.compact(db, deploy.directory, apply=True, now=9_000_000_000)[
            "candidates"
        ]


def test_sender_job_and_unknown_effect_block_mature_retention(deployed):
    _, deploy, engine, review = deployed
    with store.connect(deploy.directory, deploy.id) as db:
        publish(db, deploy, engine, "job-hold", {"fixture": True})
        acknowledge(db, review, "job-hold")
        eligible = retire(db, review) + GRACE + 1
        jobs.register_session(db, engine, "fixture-owned-job", "local-marker")
        assert not maintenance.compact(db, deploy.directory, apply=True, now=eligible)["candidates"]
        jobs.record_session_result(db, engine, "fixture-owned-job", "local-marker", exit_code=0)
        store.reserve_effect(db, "unknown-retention", engine.lineage, engine.epoch, "fixture", {})
        assert not maintenance.compact(db, deploy.directory, apply=True, now=eligible)["candidates"]
        store.record_effect(
            db, "unknown-retention", engine.lineage, engine.epoch, "denied", {"fixture": True}
        )
        assert [
            row["id"]
            for row in maintenance.compact(db, deploy.directory, apply=True, now=eligible)[
                "candidates"
            ]
        ] == ["job-hold"]


def test_compaction_restarts_cleanup_after_tombstone_commit(deployed):
    _, deploy, engine, review = deployed
    with store.connect(deploy.directory, deploy.id) as db:
        envelope = publish(db, deploy, engine, "crash-cleanup", {"fixture": BIG})
        acknowledge(db, review, "crash-cleanup")
        eligible = retire(db, review) + GRACE + 1
    payload = deploy.directory / "attachments" / envelope["digest"]
    crash = """import os, sys
from pathlib import Path
from harness import maintenance, store
directory, deployment, eligible = Path(sys.argv[1]), sys.argv[2], float(sys.argv[3])
def crash_before_unlink(self):
    assert self.parent.name == 'attachments'
    os._exit(47)
Path.unlink = crash_before_unlink
with store.connect(directory, deployment) as db:
    maintenance.compact(db, directory, apply=True, now=eligible)
"""
    stopped = subprocess.run(
        [sys.executable, "-B", "-c", crash, str(deploy.directory), deploy.id, str(eligible)],
        env={**os.environ, "PYTHONPATH": str(Path(store.__file__).resolve().parents[1])},
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert stopped.returncode == 47, stopped.stderr
    assert payload.exists()
    store.initialize(deploy.directory, deploy.id)
    with store.connect(deploy.directory, deploy.id) as db:
        assert (
            db.execute(
                "SELECT digest FROM message_tombstones WHERE message=?", (envelope["id"],)
            ).fetchone()[0]
            == envelope["digest"]
        )
        recovery = maintenance.compact(db, deploy.directory, apply=True, now=eligible)
        assert recovery["candidates"] == []
        assert recovery["attachment_bytes_reclaimed"] == envelope["size"]
        assert (
            maintenance.compact(db, deploy.directory, apply=True, now=eligible)[
                "attachment_bytes_reclaimed"
            ]
            == 0
        )
    assert not payload.exists()


def test_process_exit_during_migration_preserves_previous_schema_and_backup(tmp_path, monkeypatch):
    directory = tmp_path / "old-ledger"
    directory.mkdir(mode=0o700)
    previous = len(store.MIGRATIONS) - 1
    with monkeypatch.context() as old:
        old.setattr(store, "MIGRATIONS", store.MIGRATIONS[:previous])
        store.initialize(directory, "fixture-old")
        with store.connect(directory, "fixture-old") as db:
            intent = store.reserve_launch(
                db,
                "engine",
                expected_epoch=0,
                config_digest="fixture-config",
                role_revision="fixture-role",
                worktree=str(tmp_path),
            )["intent"]
    crash = """import os, sqlite3, sys
from pathlib import Path
from harness import store
class InterruptedSqlite(sqlite3.Connection):
    def execute(self, sql, *args):
        result = super().execute(sql, *args)
        if sql.startswith('CREATE TABLE retirements'):
            os._exit(46)
        return result
connect = sqlite3.connect
sqlite3.connect = lambda *args, **kwargs: connect(*args, factory=InterruptedSqlite, **kwargs)
store.initialize(Path(sys.argv[1]), 'fixture-old')
"""
    stopped = subprocess.run(
        [sys.executable, "-B", "-c", crash, str(directory)],
        env={**os.environ, "PYTHONPATH": str(Path(store.__file__).resolve().parents[1])},
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert stopped.returncode == 46, stopped.stderr
    (saved,) = (directory / "backups").glob("*.sqlite3")
    for database in (directory / "state.sqlite3", saved):
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert db.execute("PRAGMA user_version").fetchone()[0] == previous
            assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='retirements'").fetchone()
            assert db.execute("SELECT id FROM launch_intents").fetchone()[0] == intent
    store.initialize(directory, "fixture-old")
    with store.connect(directory, "fixture-old", readonly=True) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == previous + 1
        assert db.execute("SELECT id FROM launch_intents").fetchone()[0] == intent
