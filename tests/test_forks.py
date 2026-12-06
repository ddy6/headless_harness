import json
import subprocess
from contextlib import nullcontext

import pytest

from harness import fork_native, forks, launch, managed, store
from harness.cli import main
from harness.config import compile_config, preset_files
from harness.discovery import deployment_for, discover

SOURCE = "6900fec0-0b18-4d38-b72e-dace85ce2a36"
DEST = "6c44879e-07e3-4d47-b026-5ae5524cf7a3"
BRANCH = ["root", "branch", "engine", "--as", "research", "--no-launch"]


@pytest.fixture
def project(tmp_path, monkeypatch, capsys):
    path = tmp_path / "team"
    subprocess.run(["git", "init", "-q", path], check=True)
    monkeypatch.chdir(path)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert main(["init", "--json"]) == 0
    capsys.readouterr()
    deployment = deployment_for(discover(path))
    config = compile_config(preset_files("small-team"))
    spec = config["roots"]["engine"]
    with store.connect(deployment.directory, deployment.id) as db:
        reservation = store.reserve_launch(
            db,
            "engine",
            expected_epoch=0,
            config_digest=config["digest"],
            role_revision=spec["role_revision"],
            worktree=str(path),
            spec=spec,
        )
        store.launch_attempt(db, reservation)
        store.commit_binding(
            db,
            reservation,
            parent=SOURCE,
            endpoint="managed-mail:fixture",
            policy={"read": True},
            children=[],
        )
    monkeypatch.setattr(
        launch.host,
        "host_report",
        lambda: {
            "cli_path": "/fake/codex",
            "cli_version": "0.173.0",
            "models": {},
        },
    )
    monkeypatch.setattr(managed, "availability", lambda report: None)
    monkeypatch.setattr(forks, "ManagedTransport", lambda cli, worktree: nullcontext(object()))
    monkeypatch.setattr(fork_native, "select_boundary", lambda transport, source, at: at or "A")
    calls = []

    def create(transport, source, cutoff, tag, selected):
        assert source == SOURCE and selected["managed_workspace_write"] is False
        calls.append((cutoff, tag))
        return DEST

    monkeypatch.setattr(fork_native, "create", create)
    return path, deployment, calls


def cli(capsys, args, category="ok"):
    code = main([*args, "--json"])
    data = json.loads(capsys.readouterr().out)
    assert data["category"] == category, data
    assert (code == 0) == (category == "ok")
    return data


def test_preview_reserve_adopt_and_repeat(project, capsys):
    path, deployment, calls = project
    config = (path / ".harness/team.toml").read_bytes()
    assert cli(capsys, [*BRANCH, "--dry-run"])["fork"]["state"] == "preview"
    with store.connect(deployment.directory, deployment.id) as db:
        assert len(store.seats(db)) == 1
    assert not calls
    result = cli(capsys, [*BRANCH, "--at", "A", "--role", "integrator"])["fork"]
    assert result["state"] == "pending-adoption" and result["thread"] == DEST
    pending = cli(capsys, ["status", "research"])["seat"]
    assert pending["role"] == "integrator" and pending["binding"] == "unverified"
    assert pending["fork"] == {key: value for key, value in result.items() if key != "alias"}
    assert pending["fork"]["source_thread"] == SOURCE and pending["fork"]["thread"] == DEST
    assert pending["fork"]["turn"] == "A" and pending["startup_slots"]["reviewer"]["observed"] == 0
    assert (path / ".harness/team.toml").read_bytes() == config
    cli(capsys, BRANCH, "conflict")
    cli(capsys, [*BRANCH, "--recover", "--candidate", SOURCE], "conflict")
    assert cli(capsys, [*BRANCH, "--recover"])["fork"] == result
    with store.connect(deployment.directory, deployment.id) as db:
        source, fork = store.seats(db)
        assert source["native_thread"] == SOURCE and source["lineage"] != fork["lineage"]
        reserved, exact = forks.claim_adoption(db, fork)
        assert exact == DEST and fork["spec"]["managed_workspace_write"] is False
        store.commit_binding(
            db,
            reserved,
            parent=exact,
            endpoint="managed-mail:fixture2",
            policy={"read": True},
            children=[],
        )
        with pytest.raises(store.StateConflict):
            forks.claim_adoption(db, fork)
    assert cli(capsys, ["status", "research"])["seat"]["fork"]["state"] == "adopted"
    cli(capsys, [*BRANCH, "--recover"], "conflict")
    assert len(calls) == 1


def test_lost_response_only_reconciles_original_attempt(project, monkeypatch, capsys):
    _, deployment, calls = project

    def lose(*args):
        calls.append("attempt")
        raise fork_native.NativeForkError("Response lost")

    monkeypatch.setattr(fork_native, "create", lose)
    cli(capsys, BRANCH, "unresolved")
    seat = cli(capsys, ["status", "research"])["seat"]
    assert seat["fork"]["state"] == "unresolved" and "--recover" in seat["next_action"]
    with store.connect(deployment.directory, deployment.id) as db:
        with pytest.raises(store.UnresolvedEffect):
            forks.claim_adoption(db, store.seats(db)[1])

    def reconcile(transport, source, cutoff, tag, spec, candidate):
        assert source == SOURCE and cutoff == "A"
        if candidate != DEST:
            raise fork_native.NativeForkError("No match")
        return DEST

    monkeypatch.setattr(fork_native, "reconcile", reconcile)
    cli(capsys, [*BRANCH, "--recover", "--candidate", SOURCE], "unresolved")
    cli(capsys, [*BRANCH, "--recover", "--at", "B"], "validation")
    assert cli(capsys, [*BRANCH, "--recover", "--candidate", DEST])["fork"]["thread"] == DEST
    assert calls == ["attempt"]


@pytest.mark.parametrize(
    "flags", [["--role", "missing"], ["--worktree", "missing"], ["--candidate", DEST]]
)
def test_invalid_request_does_not_reserve(project, flags, capsys):
    _, deployment, calls = project
    cli(capsys, [*BRANCH, *flags], "validation")
    with store.connect(deployment.directory, deployment.id) as db:
        assert len(store.seats(db)) == 1
    assert not calls


def test_original_source_must_still_be_connected_before_native_attempt(
    project, monkeypatch, capsys
):
    _, deployment, calls = project

    def disconnect(transport, source, at):
        with store.connect(deployment.directory, deployment.id) as db, store.transaction(db):
            db.execute(
                "UPDATE generations SET endpoint=? WHERE native_thread=?",
                (managed.DISCONNECTED, source),
            )
        return "A"

    monkeypatch.setattr(fork_native, "select_boundary", disconnect)
    cli(capsys, BRANCH, "conflict")
    with store.connect(deployment.directory, deployment.id) as db:
        assert len(store.seats(db)) == 1
    assert not calls


def test_candidate_cannot_initiate_a_never_attempted_fork(project, monkeypatch, capsys):
    _, _, calls = project
    real_arm = forks._arm_effect

    def stop_before_reserving(*args):
        raise store.UnresolvedEffect("Stopped before submission")

    monkeypatch.setattr(forks, "_arm_effect", stop_before_reserving)
    cli(capsys, BRANCH, "unresolved")
    monkeypatch.setattr(forks, "_arm_effect", real_arm)
    cli(capsys, [*BRANCH, "--recover", "--candidate", DEST], "conflict")
    assert not calls
    assert cli(capsys, [*BRANCH, "--recover"])["fork"]["thread"] == DEST
    assert len(calls) == 1


def test_native_preflight_failure_leaves_no_intent_or_effect(project, monkeypatch, capsys):
    _, deployment, calls = project

    def invalid(*args):
        raise fork_native.NativeForkError("Invalid local inputs")

    monkeypatch.setattr(fork_native, "validate_inputs", invalid)
    cli(capsys, BRANCH, "validation")
    with store.connect(deployment.directory, deployment.id) as db:
        assert len(store.seats(db)) == 1
        assert db.execute("SELECT COUNT(*) FROM effects").fetchone()[0] == 0
    assert not calls
