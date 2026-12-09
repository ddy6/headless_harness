import json
import os
import subprocess

import pytest

from harness import launch, maintenance, qwen, store, terminal_open
from harness.cli import main
from harness.discovery import deployment_for, discover


@pytest.fixture
def mixed(tmp_path, monkeypatch, capsys):
    path = tmp_path / "project"
    subprocess.run(["git", "init", "-q", path], check=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(path)
    assert main(["init", "--template", "mixed-team", "--json"]) == 0
    capsys.readouterr()
    monkeypatch.setattr(
        launch.host, "host_report", lambda: pytest.fail("unexpected Codex discovery")
    )
    return discover(path)


def report():
    return {
        "provider": "qwen",
        "cli_path": "/pkg/qwen",
        "cli_version": "0.13.0",
        "build": {"runtime": "/pkg/node", "entry": "/pkg/cli.js", "entry_sha256": "a" * 64},
        "operations": qwen.operations(True),
        "native_launch_available": True,
        "launch_problem": None,
    }


def test_preview_is_private_and_missing_host_leaves_seat_free(mixed, monkeypatch, capsys):
    monkeypatch.setattr(qwen, "host_report", report)
    assert main(["launch", "analysis", "--model", "operator-choice", "--dry-run", "--json"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["argv"] == [
        "/pkg/node",
        "/pkg/cli.js",
        "--model=operator-choice",
        "--append-system-prompt=<pinned instructions>",
    ]
    assert preview["resolved"]["provider_source"] == "roots.analysis.provider"
    assert preview["resolved"]["provenance"]["model"] == "overrides.analysis.model"
    assert preview["workspace_mode"] == "operator-controlled"
    assert main(["open", "analysis", "--dry-run", "--json"]) == 0
    opener = json.loads(capsys.readouterr().out)["result"]
    assert opener["settings"]["Provider"] == "qwen"
    assert opener["provider_build"] == preview["resolved"]["provider_build"]
    assert opener["operations"] == preview["resolved"]["operations"]
    assert (mixed.worktree / ".harness/roles/qwen-operator.md").read_text().strip() not in str(
        preview
    )
    assert qwen.launch_argv({}, "--resume", "a\nb")[-2:] == [
        "--model=--resume",
        "--append-system-prompt=a\nb",
    ]
    with pytest.raises(launch.LaunchUnavailable, match="Managed"):
        launch.launch(mixed, "analysis", managed=True, dry_run=False)
    monkeypatch.setattr(
        qwen,
        "host_report",
        lambda: {
            **report(),
            "native_launch_available": False,
            "launch_problem": "qwen unavailable",
        },
    )
    assert main(["launch", "analysis", "--json"]) == 4
    capsys.readouterr()
    seat = launch.roster(mixed, seat="analysis")["seat"]
    assert seat["epoch"] is seat["native_thread"] is seat["observed_model"] is None


def test_detached_open_and_preview_refuse_same_unavailable_action(mixed, monkeypatch, capsys):
    monkeypatch.setattr(qwen, "host_report", report)
    monkeypatch.setattr(terminal_open, "_Tmux", lambda _: None)
    command = ["open", "analysis", "--detach", "--json"]
    assert main([*command, "--dry-run"]) == 4
    preview = json.loads(capsys.readouterr().out)
    assert main(command) == 4
    actual = json.loads(capsys.readouterr().out)
    assert preview["category"] == actual["category"] == "unavailable"
    assert preview["message"] == actual["message"]
    assert "attached terminal" in actual["message"]
    assert launch.roster(mixed, seat="analysis")["seat"]["lineage"] is None

    assert main(["open", "analysis", "--foreground", "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["result"]["action"] == "launch"


def test_opener_rechecks_build_and_preserves_unbound_attempt(mixed, monkeypatch, tmp_path):
    monkeypatch.setattr(qwen, "host_report", report)
    monkeypatch.setattr(terminal_open, "_Tmux", lambda _: None)
    with pytest.raises(launch.LaunchUnavailable):
        terminal_open.describe_terminal(mixed, "analysis", options={"workspace_write": False})
    pin = terminal_open.describe_terminal(mixed, "analysis", options={"operator_access": True})
    assert pin["settings"]["Workspace access"] == "operator-controlled"
    monkeypatch.setattr(os, "isatty", lambda _: True)
    monkeypatch.setattr(launch.host, "title_current_tty", lambda role: True)
    monkeypatch.setattr(
        qwen,
        "host_report",
        lambda: {**report(), "build": {**report()["build"], "entry_sha256": "b" * 64}},
    )
    with pytest.raises(store.StateConflict, match="changed"):
        launch.launch(mixed, "analysis", dry_run=False, expected_config=pin["configuration"])
    assert launch.roster(mixed, seat="analysis")["seat"]["lineage"] is None
    monkeypatch.setattr(qwen, "host_report", report)

    class Executed(Exception):
        pass

    def execv(binary, argv):
        assert binary == argv[0] == "/pkg/node"
        assert argv[1] == "/pkg/cli.js" and len(argv) == 3
        assert (
            argv[-1]
            == "--append-system-prompt="
            + (mixed.worktree / ".harness/roles/qwen-operator.md").read_text()
        )
        raise Executed

    monkeypatch.setattr(os, "execv", execv)
    with pytest.raises(Executed):
        launch.launch(mixed, "analysis", dry_run=False, expected_config=pin["configuration"])
    with pytest.raises(store.StateConflict):
        launch.launch(mixed, "analysis", dry_run=False)
    with pytest.raises(launch.LaunchUnavailable, match="attested"):
        launch.resume_managed(mixed, "analysis")
    seat = launch.roster(mixed, seat="analysis")["seat"]
    assert seat["epoch"] == 1 and seat["binding"] == "unverified" and seat["native_thread"] is None
    assert seat["provider_build"] == report()["build"]
    deploy = deployment_for(mixed)
    backup, restored = tmp_path / "backup", tmp_path / "restored"
    maintenance.backup(deploy, mixed.worktree, backup)
    maintenance.restore(backup, restored)
    with store.connect(restored, deploy.id, readonly=True) as db:
        (row,) = store.seats(db)
        assert row["spec"]["provider_build"] == report()["build"]
        assert row["lineage"] == seat["lineage"] and row["native_thread"] is None


def test_failed_generation_cannot_change_provider(mixed):
    deploy = deployment_for(mixed)
    args = dict(config_digest="config", role_revision="role", worktree=str(mixed.worktree))
    with store.connect(deploy.directory, deploy.id) as db:
        original = store.reserve_launch(
            db, "analysis", expected_epoch=0, spec={"provider": "qwen"}, **args
        )
        store.launch_attempt(db, original)
        with pytest.raises(store.StateConflict, match="binding adapter"):
            store.commit_binding(
                db,
                original,
                parent="same-id",
                endpoint="codex",
                policy={"mode": "read-only"},
                children=[],
            )
        store.record_exec_failure(db, original, OSError("fixture"))
        with pytest.raises(store.StateConflict, match="distinct lineage"):
            store.reserve_launch(db, "analysis", expected_epoch=1, spec={}, **args)
        assert store.seats(db)[0]["epoch"] == 1


def test_doctor_checks_absolute_package_and_runtime_without_project_settings(tmp_path, monkeypatch):
    package = tmp_path / "installed"
    package.mkdir()
    entry = package / "cli.js"
    entry.write_text("// fixture")
    entry.chmod(0o755)
    (tmp_path / "qwen").symlink_to(entry)
    manifest = package / "package.json"
    metadata = {"name": "@qwen-code/qwen-code", "bin": {"qwen": "cli.js"}, "version": "0.13.0"}
    manifest.write_text(json.dumps(metadata))
    runtime = tmp_path / "node"
    runtime.write_text(
        "#!/bin/sh\n"
        'test -z "$QWEN_API_KEY" && test "$PWD" -ef "$HOME" || exit 7\n'
        'case "$#:$1:$2" in\n'
        "1:--version:) echo v24.14.0 ;;\n"
        "2:*:--version) echo 0.13.0 ;;\n"
        "2:*:--help) echo 'Usage: qwen --model name --append-system-prompt text' ;;\n"
        "*) exit 4 ;;\nesac\n"
    )
    runtime.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("QWEN_API_KEY", "fixture-only")
    monkeypatch.setenv("PATH", ".")
    assert not qwen.host_report()["native_launch_available"]
    monkeypatch.setenv("PATH", str(tmp_path))
    observed = qwen.host_report()
    assert observed["native_launch_available"], observed["launch_problem"]
    assert observed["build"]["runtime_sha256"] == qwen.digest(runtime)
    assert observed["build"]["entry_sha256"] == qwen.digest(entry)
    assert (
        next(op for op in observed["operations"] if op["operation"] == "acp-initialize")["status"]
        == "unverified"
    )
    manifest.write_text(json.dumps({**metadata, "version": "2.0.0"}))
    assert not qwen.host_report()["native_launch_available"]
    manifest.write_text(json.dumps({**metadata, "bin": {"qwen": "other.js"}}))
    assert not qwen.host_report()["native_launch_available"]
