import json
import os
import subprocess
from pathlib import Path

import pytest

from harness import launch, store
from harness.cli import main
from harness.discovery import deployment_for, discover


@pytest.fixture
def project(tmp_path, monkeypatch, capsys, trust_checkout):
    path = tmp_path / "project"
    subprocess.run(["git", "init", "-q", path], check=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    trust_checkout(path)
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


@pytest.mark.parametrize(
    "case", ["cancel", "decline", "parent", "alias", "bad", "linked", "changed"]
)
def test_managed_trust_before_reservation(project, monkeypatch, capsys, trust_checkout, case):
    from harness import managed, terminal_settings

    config = Path(os.environ["CODEX_HOME"]) / "config.toml"
    trusted = config.read_text()
    alias = project.parent / "link"
    alias.symlink_to(project, target_is_directory=True)
    assert not terminal_settings.trusted_checkout(alias)
    if case == "cancel":
        config.unlink()
    elif case == "decline":
        config.write_text(trusted.replace('"trusted"', '"untrusted"'))
    elif case in ("parent", "alias"):
        config.write_text(
            trusted.replace(str(project), str(project.parent if case == "parent" else alias))
        )
    elif case == "bad":
        config.write_text("[projects")
    elif case == "linked":
        actual = config.rename(config.with_suffix(".original"))
        config.symlink_to(actual)

    monkeypatch.setattr(os, "isatty", lambda _: True)
    monkeypatch.setattr(managed, "availability", lambda report: None)
    calls = []
    monkeypatch.setattr(managed, "run", lambda *a, **kw: calls.append(1) or {})

    def qualify(*a, **kw):
        if case == "changed":
            config.unlink()
        return "fixture-receipt"

    monkeypatch.setattr("harness.codex_compat.qualify", qualify)
    before = config.read_bytes() if config.exists() else None
    args = ["launch", "engine", "--managed", "--json"]
    assert main([*args, "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["worktree"] == str(project)
    assert main(args) == 4
    assert "same Codex home" in json.loads(capsys.readouterr().out)["message"]
    assert not calls
    assert (config.read_bytes() if config.exists() else None) == (
        None if case == "changed" else before
    )
    deployment = deployment_for(discover(project))
    with store.connect(deployment.directory, deployment.id) as db:
        assert not list(store.seats(db))
        assert db.execute("SELECT count(*) FROM launch_intents").fetchone()[0] == 0
    if config.is_symlink():
        config.unlink()
    trust_checkout(project)
    monkeypatch.setattr("harness.codex_compat.qualify", lambda *a, **kw: "fixture-receipt")
    assert main(args) == 0
    assert calls == [1] and config.read_text() == trusted


def test_project_trust_never_forwarded_as_default_edit(project):
    from harness.terminal_settings import default_edit, user_config

    trust = dict(
        keyPath=f'projects."{project}".trust_level', value="trusted", mergeStrategy="replace"
    )
    model = dict(keyPath="model", value="gpt-6.2-sol", mergeStrategy="replace")
    for edits in [[trust], [model, trust], [trust, model]]:
        assert default_edit("config/batchWrite", {"edits": edits}, user_config(None)) is None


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
    assert "gpt-6.3-astra" in output and "high (configuration)" in output
    assert "relay (communicator): unverified (0/1 recorded)" in output
    assert main(["status", "unknown", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["category"] == "validation"


@pytest.mark.parametrize("missing_sibling", [False, True])
def test_other_clone_cannot_take_seat(project, tmp_path, capsys, monkeypatch, missing_sibling):
    if missing_sibling:
        from harness.config import _FIXTURE_MODELS

        report = launch.host.host_report()
        report["models"] = {k: v for k, v in _FIXTURE_MODELS.items() if k != "gpt-6.3-astra"}
        monkeypatch.setattr(launch.host, "host_report", lambda: report)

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


def test_workspace_write_requires_managed_and_is_visible_in_preview(project, monkeypatch, capsys):
    from harness import managed

    monkeypatch.setattr(managed, "availability", lambda report: None)
    before = {path: path.read_bytes() for path in project.parent.rglob("*") if path.is_file()}
    assert main(["launch", "engine", "--workspace-write", "--dry-run", "--json"]) == 2
    assert "--managed" in json.loads(capsys.readouterr().out)["message"]

    assert main(["launch", "engine", "--managed", "--dry-run", "--json"]) == 0
    readonly = json.loads(capsys.readouterr().out)
    assert readonly["workspace_mode"] == "read-only"
    assert readonly["workspace_write_requested"] is False
    assert readonly["resolved"]["managed_workspace_write"] is False
    assert "read-only" in readonly["policy_source"]

    incompatible = ["launch", "engine", "--managed", "--workspace-write", "--delegate-mail"]
    assert main([*incompatible, "--dry-run", "--json"]) == 0
    refused = json.loads(capsys.readouterr().out)
    assert not refused["cli_available"] and "read-only peer" in refused["launch_problem"]
    assert main([*incompatible, "--json"]) == 4
    assert "read-only peer" in json.loads(capsys.readouterr().out)["message"]

    assert main(["launch", "engine", "--managed", "--workspace-write", "--dry-run", "--json"]) == 0
    writable = json.loads(capsys.readouterr().out)
    assert writable["workspace_mode"] == "workspace-write"
    assert writable["workspace_write_requested"] is True
    assert writable["workspace_write_available"] is True
    assert writable["resolved"]["managed_workspace_write"] is True
    assert "explicit opt-in" in writable["policy_source"]
    assert main(["launch", "engine", "--managed", "--workspace-write", "--dry-run"]) == 0
    rendered_preview = capsys.readouterr().out
    assert "Workspace access: workspace-write" in rendered_preview
    assert "Workspace-write opt-in: available" in rendered_preview
    assert {
        path: path.read_bytes() for path in project.parent.rglob("*") if path.is_file()
    } == before


def test_development_preview_requires_managed_and_creates_no_scratch(project, monkeypatch, capsys):
    from harness import managed

    report = {**launch.host.host_report(), "cli_version": "0.174.0"}
    monkeypatch.setattr(launch.host, "host_report", lambda: report)
    monkeypatch.setattr(managed, "availability", lambda report: None)
    args = ["launch", "engine", "--development", "--dry-run", "--json"]
    assert main(args) == 2
    assert "--managed" in json.loads(capsys.readouterr().out)["message"]
    assert main([*args, "--managed"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["cli_available"] and preview["workspace_mode"] == "development"
    assert preview["resolved"]["managed_development"] is True
    assert not (project / ".harness-scratch").exists()
    assert main(["status", "engine", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["seat"]["phase"] == "unlaunched"


def test_workspace_write_unavailable_host_dry_runs_but_does_not_reserve(
    project, monkeypatch, capsys
):
    from harness import managed

    monkeypatch.setattr(
        managed,
        "availability",
        lambda report: "workspace-write is unavailable on this Codex host",
    )
    assert main(["launch", "engine", "--managed", "--workspace-write", "--dry-run", "--json"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["workspace_mode"] == "workspace-write"
    assert preview["workspace_write_available"] is False
    assert "unavailable" in preview["launch_problem"]
    assert main(["launch", "engine", "--managed", "--workspace-write", "--json"]) == 4
    capsys.readouterr()
    assert main(["status", "engine", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["seat"]["phase"] == "unlaunched"


def test_workspace_write_is_pinned_and_managed_resume_does_not_upgrade_old_rows(
    project, monkeypatch, capsys
):
    from harness import managed

    monkeypatch.setattr(managed, "availability", lambda report: None)
    monkeypatch.setattr(
        launch.host,
        "host_report",
        lambda: {
            "cli_path": "/fixture/codex",
            "cli_version": "0.173.0",
            "models": {},
            "native_launch_available": True,
        },
    )
    monkeypatch.setattr(os, "isatty", lambda _: True)
    calls = []

    def fake_run(deployment, reservation, alias, worktree, spec, argv, *, previous=None):
        calls.append((dict(spec), previous))
        return {
            "workspace_mode": "workspace-write"
            if spec.get("managed_workspace_write")
            else "read-only"
        }

    monkeypatch.setattr("harness.codex_compat.qualify", lambda *a, **kw: "fixture-receipt")
    monkeypatch.setattr(managed, "run", fake_run)
    assert main(["launch", "engine", "--managed", "--workspace-write", "--json"]) == 0
    capsys.readouterr()
    stored, _ = calls[-1]
    assert stored["managed_workspace_write"] is True
    deployment = deployment_for(discover(project))
    with store.connect(deployment.directory, deployment.id) as db:
        row = next(item for item in store.seats(db) if item["alias"] == "engine")
        assert row["spec"]["managed_workspace_write"] is True
        db.execute(
            "UPDATE generations SET phase='active',native_thread=?,endpoint=? WHERE lineage=? AND epoch=?",
            ("old-thread", "managed-mail:disconnected", row["lineage"], row["epoch"]),
        )

    assert main(["status", "engine", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)["seat"]
    assert status["workspace_access"] == "workspace-write"
    assert status["workspace_policy"] == "verified-at-enrollment"

    with store.connect(deployment.directory, deployment.id) as db:
        row = next(item for item in store.seats(db) if item["alias"] == "engine")
        old_spec = dict(row["spec"])
        old_spec.pop("managed_workspace_write")
        db.execute(
            "UPDATE launch_specs SET spec=? WHERE intent=(SELECT id FROM launch_intents WHERE lineage=? AND epoch=?)",
            (store.encoded(old_spec), row["lineage"], row["epoch"]),
        )

    assert main(["status", "engine", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)["seat"]
    assert status["workspace_access"] == "read-only"
    assert status["workspace_policy"] == "verified-at-enrollment"
    assert main(["status", "engine"]) == 0
    assert "Workspace access: read-only (verified-at-enrollment)" in capsys.readouterr().out
    assert main(["resume", "engine", "--managed", "--workspace-write", "--json"]) == 2
    capsys.readouterr()

    assert main(["resume", "engine", "--managed", "--json"]) == 0
    capsys.readouterr()
    resumed, previous = calls[-1]
    assert "managed_workspace_write" not in resumed
    assert previous.thread == "old-thread"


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


def test_managed_startup_diagnostic_is_visible_without_releasing_the_seat(
    project, monkeypatch, capsys
):
    from harness import managed

    monkeypatch.setattr(os, "isatty", lambda _: True)
    monkeypatch.setattr(managed, "availability", lambda report: None)

    def refuse(deployment, reservation, alias, path, spec, argv):
        box = managed.ManagedMailbox(deployment, reservation, alias, path, spec, "fixture")
        box.startup_issue("terminal setting mismatch (model)")
        raise store.UnresolvedEffect("Original terminal is held")

    monkeypatch.setattr("harness.codex_compat.qualify", lambda *a, **kw: "fixture-receipt")
    monkeypatch.setattr(managed, "run", refuse)
    assert main(["launch", "engine", "--managed", "--json"]) != 0
    capsys.readouterr()
    assert main(["status", "engine", "--json"]) == 0
    row = json.loads(capsys.readouterr().out)["seat"]
    assert row["launch_state"] == "attempted" and row["binding"] == "unverified"
    assert "terminal setting mismatch (model)" in row["next_action"]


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
