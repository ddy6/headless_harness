import json
import os
import subprocess

import pytest

from harness import launch, store
from harness.cli import main
from harness.discovery import deployment_for, discover


@pytest.fixture
def project(tmp_path, monkeypatch, capsys):
    path = tmp_path / "project"
    subprocess.run(["git", "init", "-q", path], check=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(path)
    assert main(["init", "--json"]) == 0
    capsys.readouterr()
    monkeypatch.setattr(
        launch.host,
        "host_report",
        lambda: {
            "cli_path": "/fixture/codex",
            "cli_version": "fixture",
            "models": {},
            "native_launch_available": True,
        },
    )
    return path


def test_launch_preview_creates_no_files_and_redacts_instructions(project, monkeypatch, capsys):
    def snapshot():
        return {str(f): f.read_bytes() for f in project.parent.rglob("*") if f.is_file()}

    before = snapshot()
    assert main(["launch", "engine", "--dry-run", "--effort", "medium", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["resolved"]["provenance"]["effort"] == "overrides.engine.effort"
    assert result["resolved"]["model"] == "gpt-6.2-sol" and result["wake_mode"] == "manual"
    assert "role-snapshots" not in str(result["argv"])
    assert snapshot() == before
    assert main(["launch", "unconfigured", "--dry-run", "--json"]) == 2
    assert not json.loads(capsys.readouterr().out)["ok"]
    monkeypatch.setattr(launch.host, "host_report", lambda: pytest.fail("status contacted Codex"))
    assert main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["roots"]["engine"]["phase"] == "unlaunched"


def test_one_seat_status_reports_only_requested_scope(project, monkeypatch, capsys):
    monkeypatch.setattr(launch.host, "host_report", lambda: pytest.fail("status contacted Codex"))
    assert main(["status", "review", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert not {"roots", "held", "pending_returns", "pending_transitions"} & result.keys()
    assert (result["actor_mode"], result["wake_mode"], result["job_mode"]) == (
        "operator-only",
        "manual",
        "session-local",
    )
    seat = result["seat"]
    assert seat["alias"] == "review" and seat["phase"] == "unlaunched" and seat["epoch"] is None
    assert seat["settings_source"] == "configuration"
    assert set(seat["startup_slots"]) == {"reviewer", "relay"}
    assert main(["status", "review"]) == 0
    output = capsys.readouterr().out
    assert "gpt-6.2-astra" in output and "high (configuration)" in output
    assert "relay (communicator): unverified (0/1 recorded)" in output
    assert main(["status", "unknown", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["category"] == "validation"


def test_other_clone_cannot_take_seat(project, tmp_path, capsys):
    foreign = tmp_path / "foreign"
    subprocess.run(["git", "init", "-q", foreign], check=True)
    config = project / ".harness/team.toml"
    contents = config.read_text().replace('worktree = "."', f'worktree = "{foreign.as_posix()}"', 1)
    config.write_text(contents)
    assert main(["launch", "engine", "--dry-run", "--json"]) == 3
    assert "existing worktree" in json.loads(capsys.readouterr().out)["message"]


def test_managed_is_explicit_and_unsupported_host_never_reserves(project, capsys):
    assert main(["launch", "engine", "--managed", "--dry-run", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["actor_mode"] == "managed-root-mail" and result["wake_mode"] == "manual"
    assert ":read-only" in result["policy_source"]
    assert "--remote" in result["argv"] and not result["cli_available"]
    assert main(["launch", "engine", "--managed", "--json"]) == 4
    capsys.readouterr()
    assert main(["status", "engine", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["seat"]["phase"] == "unlaunched"


def test_delegated_mail_requires_a_managed_launch_and_pins_its_handlers(project, capsys):
    assert main(["launch", "engine", "--delegate-mail", "--dry-run", "--json"]) == 2
    assert "--managed" in json.loads(capsys.readouterr().out)["message"]
    assert main(["launch", "review", "--managed", "--delegate-mail", "--dry-run", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    profiles = result["resolved"]["managed_mail_handlers"]
    assert set(profiles) == {"relay", "reviewer"} and len(set(profiles.values())) == 2
    assert all(p.startswith("harness_mail_") for p in profiles.values())
    assert "<advisory startup packet>" in result["argv"]


def test_delegated_native_role_uses_immutable_snapshot_and_per_session_file(tmp_path):
    import tomllib

    from harness import managed_delegation, store

    text = 'Use "quotes", Unicode ∆ and a newline.\n'
    slot = {
        "role": "luna",
        "model": "native-model",
        "effort": "high",
        "role_revision": "a" * 64,
        "activation": "startup",
        "count": 1,
    }
    spec = {
        "slots": {"reviewer": slot},
        "peer_mail_handlers": ["reviewer"],
        "instruction_digests": {"luna": store.fingerprint(text)},
    }
    spec["managed_mail_handlers"] = managed_delegation.profile_names(spec)
    snapshot = tmp_path / "role-snapshots" / slot["role_revision"] / "luna.md"
    snapshot.parent.mkdir(mode=0o700, parents=True)
    snapshot.write_text(text)
    scratch = tmp_path / "session"
    scratch.mkdir(mode=0o700)
    paths = managed_delegation.role_files(tmp_path, scratch, spec)
    profile = paths[spec["managed_mail_handlers"]["reviewer"]]
    assert profile.parent == scratch and profile.stat().st_mode & 0o777 == 0o600
    settings = tomllib.loads(profile.read_text())
    assert settings["developer_instructions"] == text and settings["sandbox_mode"] == "read-only"
    snapshot.write_text("changed")
    with pytest.raises(store.StateConflict, match="instructions changed"):
        managed_delegation.role_files(tmp_path, scratch, spec)


def test_definite_exec_failure_can_retry_without_reusing_uncertain_attempt(
    project, monkeypatch, capsys
):
    monkeypatch.setattr(os, "isatty", lambda _: True)
    attempts = []

    def failing(executable, argv):
        attempts.append(argv)
        raise FileNotFoundError(2, "fixture executable missing")

    monkeypatch.setattr(os, "execv", failing)
    assert main(["launch", "engine", "--json"]) == 4
    capsys.readouterr()
    assert main(["status", "--json"]) == 0
    first = json.loads(capsys.readouterr().out)["roots"]["engine"]
    assert first["epoch"] == 1 and first["launch_state"] == "failed"

    class Replaced(BaseException):
        pass

    def replacing(executable, argv):
        attempts.append(argv)
        raise Replaced

    monkeypatch.setattr(os, "execv", replacing)
    with pytest.raises(Replaced):
        main(["launch", "engine"])
    assert main(["launch", "engine", "--json"]) == 3
    assert "occupied" in json.loads(capsys.readouterr().out)["message"]
    assert len(attempts) == 2
    assert main(["status", "--json"]) == 0
    engine = json.loads(capsys.readouterr().out)["roots"]["engine"]
    assert engine["epoch"] == 2 and engine["binding"] == "unverified"
    assert main(["status", "engine", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["seat"] == engine
    assert (
        engine["launch_state"] == "attempted"
        and engine["startup_slots"]["reviewer"]["ready"] == "unverified"
    )
    deployment = deployment_for(discover(project))
    assert len(list((deployment.directory / "role-snapshots").glob("*/*.md"))) == 3


def test_interrupted_before_exec_remains_inspectable_and_occupied(project, monkeypatch, capsys):
    monkeypatch.setattr(os, "isatty", lambda _: True)

    def interrupt(db, reservation):
        raise KeyboardInterrupt

    monkeypatch.setattr(store, "launch_attempt", interrupt)
    with pytest.raises(KeyboardInterrupt):
        main(["launch", "engine"])
    assert main(["launch", "engine", "--json"]) == 3
    capsys.readouterr()
    assert main(["status", "--json"]) == 0
    row = json.loads(capsys.readouterr().out)["roots"]["engine"]
    assert (row["epoch"], row["launch_state"], row["binding"]) == (1, "reserved", "unverified")


def test_unavailable_cli_can_preview_but_cannot_reserve(project, monkeypatch, capsys):
    monkeypatch.setattr(
        launch.host,
        "host_report",
        lambda: {
            "cli_path": None,
            "cli_version": None,
            "models": None,
            "native_launch_available": False,
            "launch_problem": "codex-not-found",
        },
    )
    assert main(["launch", "review", "--dry-run", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert not result["cli_available"] and result["argv"][0] == "codex"
    assert main(["launch", "review", "--json"]) == 4
    assert json.loads(capsys.readouterr().out)["category"] == "unavailable"
    assert main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["roots"]["review"]["phase"] == "unlaunched"
