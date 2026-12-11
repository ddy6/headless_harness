import json
import os
import subprocess
import uuid

import pytest

from harness import development, mail, managed, store
from harness.discovery import deployment_for, discover
from harness.managed_policy import RootPermissions, runtime_controls


def make_root(tmp_path, monkeypatch, *, mode="workspace-write", endpoint=None, managed_spec=True):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "registry"))
    worktree = tmp_path / "repo"
    worktree.mkdir()
    subprocess.run(["git", "init", "-q", "--object-format=sha256", str(worktree)], check=True)
    (worktree / "README.md").write_text("isolated permission fixture\n")
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Harness fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "add",
            "README.md",
        ],
        cwd=worktree,
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Harness fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "fixture",
        ],
        cwd=worktree,
        capture_output=True,
        check=True,
    )
    repo = discover(worktree)
    deployment = deployment_for(repo, create=True)
    store.initialize(deployment.directory, deployment.id)
    spec = {"managed_workspace_write": managed_spec}
    with store.connect(deployment.directory, deployment.id) as db:
        reservation = store.reserve_launch(
            db,
            "lead",
            expected_epoch=0,
            config_digest="fixture-config",
            role_revision="fixture-role",
            worktree=str(worktree),
            spec=spec,
        )
        store.launch_attempt(db, reservation)
        if mode == "development":
            development.prepare_scratch(worktree)
        controls = runtime_controls(worktree, "/opt/codex", repo.common_dir)
        permissions = RootPermissions.for_generation(
            worktree,
            reservation,
            spec,
            control_dirs=controls,
            development=mode == "development",
        )
        policy = {**permissions.binding(), "approval": "on-request"}
        thread = str(uuid.uuid4())
        store.commit_binding(
            db,
            reservation,
            parent=thread,
            endpoint=endpoint or managed.DISCONNECTED,
            policy=policy,
            children=[],
        )
    return repo, deployment, reservation, policy, thread


@pytest.fixture
def host_0174(monkeypatch):
    report = {
        "cli_version": "0.174.0",
        "cli_path": "/opt/codex",
        "native_launch_available": True,
    }
    monkeypatch.setattr(development.host, "host_report", lambda: report)
    monkeypatch.setattr(managed, "availability", lambda _report: None)
    return report


def permission_events(directory, deployment):
    with store.connect(directory, deployment.id, readonly=True) as db:
        return [
            dict(row)
            for row in db.execute(
                "SELECT seq,kind,lineage,epoch,detail FROM events WHERE kind=? ORDER BY seq",
                (development.EVENT,),
            )
        ]


def test_request_pins_generation_worktree_and_both_policy_bindings(
    tmp_path, monkeypatch, host_0174
):
    repo, deployment, reservation, prior_policy, thread = make_root(tmp_path, monkeypatch)

    first = development.configure(repo, "lead", "development")
    assert first == {
        "alias": "lead",
        "lineage": reservation["lineage"],
        "epoch": reservation["epoch"],
        "effective": "workspace-write",
        "requested": "development",
        "pending": True,
    }
    rows = permission_events(deployment.directory, deployment)
    assert len(rows) == 1
    detail = json.loads(rows[0]["detail"])
    assert (rows[0]["lineage"], rows[0]["epoch"]) == (
        reservation["lineage"],
        reservation["epoch"],
    )
    assert detail["mode"] == "development"
    assert detail["thread"] == thread
    assert detail["worktree"] == [
        str(repo.worktree),
        repo.worktree.stat().st_dev,
        repo.worktree.stat().st_ino,
        repo.device,
        repo.inode,
    ]
    assert detail["from"] == prior_policy
    assert detail["to"]["development"] is True
    assert detail["to"]["approvals_reviewer"] == "auto_review"
    assert len(detail["to"]["workspace_scope_sha256"]) == 64
    assert (repo.worktree / ".harness-scratch" / "tmp").stat().st_mode & 0o777 == 0o700

    repeated = development.configure(repo, "lead", "development")
    assert repeated == first
    assert len(permission_events(deployment.directory, deployment)) == 1


def test_status_is_read_only_but_change_refuses_a_connected_writer(
    tmp_path, monkeypatch, host_0174
):
    repo, deployment, reservation, prior_policy, _thread = make_root(
        tmp_path, monkeypatch, endpoint="managed-mail:/tmp/harness-mail-fixture/inbox"
    )
    status = development.configure(repo, "lead", "status")
    assert status["effective"] == status["requested"] == "workspace-write"
    assert status["pending"] is False
    assert permission_events(deployment.directory, deployment) == []

    with pytest.raises(store.StateConflict, match="Exit the original managed terminal"):
        development.configure(repo, "lead", "development")
    assert permission_events(deployment.directory, deployment) == []
    with store.connect(deployment.directory, deployment.id, readonly=True) as db:
        row = db.execute(
            "SELECT policy FROM generations WHERE lineage=? AND epoch=?",
            (reservation["lineage"], reservation["epoch"]),
        ).fetchone()
    assert json.loads(row["policy"]) == prior_policy


def test_cancelling_a_pending_request_appends_history_and_keeps_original_binding(
    tmp_path, monkeypatch, host_0174
):
    repo, deployment, reservation, prior_policy, _thread = make_root(tmp_path, monkeypatch)

    pending = development.configure(repo, "lead", "development")
    assert pending["pending"] is True
    cancelled = development.configure(repo, "lead", "workspace-write")
    assert cancelled["effective"] == cancelled["requested"] == "workspace-write"
    assert cancelled["pending"] is False
    rows = permission_events(deployment.directory, deployment)
    assert len(rows) == 2
    assert [json.loads(row["detail"])["mode"] for row in rows] == [
        "development",
        "workspace-write",
    ]
    assert json.loads(rows[0]["detail"])["from"] == prior_policy
    assert all(row["lineage"] == reservation["lineage"] for row in rows)
    assert all(row["epoch"] == reservation["epoch"] for row in rows)


def test_development_request_requires_supported_host_without_writing_history(tmp_path, monkeypatch):
    repo, deployment, _reservation, prior_policy, _thread = make_root(tmp_path, monkeypatch)
    monkeypatch.setattr(
        development.host,
        "host_report",
        lambda: {
            "cli_version": "0.173.0",
            "cli_path": "/opt/codex",
            "native_launch_available": True,
        },
    )
    monkeypatch.setattr(managed, "availability", lambda _report: "Unsupported protocol")

    with pytest.raises(store.StateConflict, match="Unsupported protocol"):
        development.configure(repo, "lead", "development")
    assert permission_events(deployment.directory, deployment) == []
    with store.connect(deployment.directory, deployment.id, readonly=True) as db:
        saved = db.execute("SELECT policy FROM generations").fetchone()["policy"]
    assert json.loads(saved) == prior_policy


@pytest.mark.parametrize("damage", ["linked-worktree", "hardlinked-git-file", "wrong-mode"])
def test_development_request_rejects_unsafe_scratch_or_checkout(
    tmp_path, monkeypatch, host_0174, damage
):
    repo, deployment, _, _, _thread = make_root(tmp_path, monkeypatch)
    if damage == "linked-worktree":
        extra = tmp_path / "linked"
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(extra)],
            cwd=repo.worktree,
            capture_output=True,
            check=True,
        )
    elif damage == "hardlinked-git-file":
        git_file = repo.common_dir / "objects" / "permission-check"
        git_file.write_text("fixture")
        os.link(git_file, tmp_path / "hardlink-outside")
    else:
        scratch = repo.worktree / ".harness-scratch"
        scratch.mkdir(mode=0o700)
        (scratch / "tmp").mkdir(mode=0o755)
        (scratch / "tmp").chmod(0o755)

    with pytest.raises((ValueError, store.StateConflict)):
        development.configure(repo, "lead", "development")
    assert permission_events(deployment.directory, deployment) == []


def test_resume_accepts_only_exact_disconnected_policy_transition(tmp_path, monkeypatch, host_0174):
    repo, deployment, reservation, prior_policy, thread = make_root(tmp_path, monkeypatch)
    development.configure(repo, "lead", "development")
    with store.connect(deployment.directory, deployment.id, readonly=True) as db:
        grant = development.latest(db, reservation["lineage"], reservation["epoch"])

    previous = mail.Root(reservation["lineage"], reservation["epoch"], thread)
    defaults = ("gpt-6.2-astra", "high")
    assert (
        managed._resume_settings(
            deployment,
            previous,
            defaults,
            binding=grant["to"],
            permission_grant=grant,
        )
        == defaults
    )

    with pytest.raises(store.StateConflict, match="permission profile differs"):
        managed._resume_settings(deployment, previous, defaults, binding=grant["to"])
    for key, value in (
        ("thread", "another-native-thread"),
        ("from", {**prior_policy, "profile": "different"}),
        ("to", {**grant["to"], "development": False}),
    ):
        stale = {**grant, key: value}
        with pytest.raises(store.StateConflict, match="permission profile differs"):
            managed._resume_settings(
                deployment,
                previous,
                defaults,
                binding=grant["to"],
                permission_grant=stale,
            )


def test_resume_denies_permission_grant_while_writer_is_connected(tmp_path, monkeypatch, host_0174):
    repo, deployment, reservation, _prior_policy, thread = make_root(tmp_path, monkeypatch)
    development.configure(repo, "lead", "development")
    with store.connect(deployment.directory, deployment.id, readonly=True) as db:
        grant = development.latest(db, reservation["lineage"], reservation["epoch"])
    with store.connect(deployment.directory, deployment.id) as db, store.transaction(db):
        db.execute(
            "UPDATE generations SET endpoint=? WHERE lineage=? AND epoch=?",
            (
                "managed-mail:/tmp/harness-mail-fixture/inbox",
                reservation["lineage"],
                reservation["epoch"],
            ),
        )

    previous = mail.Root(reservation["lineage"], reservation["epoch"], thread)
    with pytest.raises(store.StateConflict, match="permission profile differs"):
        managed._resume_settings(
            deployment,
            previous,
            ("gpt-6.2-astra", "high"),
            binding=grant["to"],
            permission_grant=grant,
        )


def test_resume_accepts_policy_after_native_reconnect_commits_it(tmp_path, monkeypatch, host_0174):
    repo, deployment, reservation, _prior_policy, thread = make_root(tmp_path, monkeypatch)
    development.configure(repo, "lead", "development")
    with store.connect(deployment.directory, deployment.id, readonly=True) as db:
        grant = development.latest(db, reservation["lineage"], reservation["epoch"])
    effective = {**grant["to"], "approval": "on-request", "actor_mode": managed.MODE}
    with store.connect(deployment.directory, deployment.id) as db, store.transaction(db):
        db.execute(
            "UPDATE generations SET endpoint=?,policy=? WHERE lineage=? AND epoch=?",
            (
                "managed-mail:/tmp/harness-mail-fixture/inbox",
                store.encoded(effective),
                reservation["lineage"],
                reservation["epoch"],
            ),
        )

    previous = mail.Root(reservation["lineage"], reservation["epoch"], thread)
    assert managed._resume_settings(
        deployment,
        previous,
        ("gpt-6.2-astra", "high"),
        binding=grant["to"],
    ) == ("gpt-6.2-astra", "high")


def test_explicit_root_narrowing_and_reselection_preserve_family(tmp_path, monkeypatch, host_0174):
    repo, dep, reservation, policy, thread = make_root(tmp_path, monkeypatch)
    first = development.configure(repo, "lead", "read-only")
    assert (
        first["pending"]
        and first["effective"] == "workspace-write"
        and first["requested"] == "read-only"
    )
    assert first["root_selection"]["thread"] == thread
    again = development.configure(repo, "lead", "read-only")
    assert again["root_selection"]["revision"] == first["root_selection"]["revision"]
    restored = development.configure(repo, "lead", "workspace-write")
    assert restored["root_selection"]["revision"] > first["root_selection"]["revision"]
    assert restored["root_selection"]["mode"] == "enrolled"
    with store.connect(dep.directory, dep.id, readonly=True) as db:
        assert json.loads(db.execute("SELECT policy FROM generations").fetchone()[0]) == policy
