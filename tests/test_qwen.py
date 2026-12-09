import json
import os
import subprocess

import pytest

from harness import cli, jobs, launch, mail, maintenance, qwen, store, terminal_open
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


def test_adapter_controls_preview_argument_order(mixed, monkeypatch):
    monkeypatch.setattr(qwen, "host_report", report)
    monkeypatch.setattr(
        qwen,
        "launch_argv",
        lambda build, model, instructions: [build["entry"], "--role", instructions, "--tty"],
    )
    preview = launch.launch(mixed, "analysis", dry_run=True)
    assert preview["argv"] == ["/pkg/cli.js", "--role", "<pinned instructions>", "--tty"]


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


def test_transport_observations_do_not_grant_interactive_operations():
    reference = {op["operation"]: op for op in qwen.operations(True, True)}
    unrelated = {op["operation"]: op for op in qwen.operations(True)}
    for name in (
        "session-replay",
        "tool-events",
        "agent-result",
        "shell-result",
        "background-start",
        "optional-counters",
    ):
        assert reference[name]["status"] == "observed"
        assert reference[name]["transport"] == (
            "headless" if name == "optional-counters" else "acp"
        )
        assert unrelated[name]["status"] == "unverified"
    assert reference["concurrent-session-access"]["transport"] == "acp/pty"
    assert unrelated["concurrent-session-access"]["status"] == "unverified"
    for name in ("managed-writer", "mail", "graphs", "jobs", "wait", "children", "fork", "usage"):
        assert reference[name]["status"] == unrelated[name]["status"] == "unavailable"
        assert reference[name]["next_probe"]


@pytest.fixture(params=["qwen", "claude"])
def operator_provider(mixed, request):
    if request.param == "claude":
        config = mixed.worktree / ".harness"
        manifest = config / "team.toml"
        manifest.write_text(manifest.read_text().replace("qwen", "claude"))
        (config / "roles/claude-operator.md").write_text("Inspect this disposable team.")
    return request.param


def test_mixed_routes_mail_and_original_job(
    mixed, operator_provider, monkeypatch, capsys, tmp_path
):
    deploy = deployment_for(mixed)
    args = dict(
        config_digest="test", role_revision="test", worktree=str(mixed.worktree), expected_epoch=0
    )
    with store.connect(deploy.directory, deploy.id) as db:
        codex = store.reserve_launch(db, "engine", spec={"role": "engineer"}, **args)
        store.launch_attempt(db, codex)
        store.commit_binding(
            db,
            codex,
            parent="fixture-codex",
            endpoint="fixture",
            policy={"source": "fixture"},
            children=[],
        )
        engine = mail.Root(codex["lineage"], 1, "fixture-codex")
        analysis = store.reserve_launch(
            db,
            "analysis",
            spec={"role": f"{operator_provider}-operator", "provider": operator_provider},
            **args,
        )
        store.launch_attempt(db, analysis)
        jobs.register_session(db, engine, "work", 73)

    def run(argv, expected=0):
        assert main([*argv, "--json"]) == expected
        return json.loads(capsys.readouterr().out)

    for sender, receiver in (("engine", "analysis"), ("analysis", "engine")):
        refusal = run(["route", "allow", sender, receiver], 3)
        assert refusal["category"] == "conflict" and "verified root" in refusal["message"]
        row = run(["peers", "--from", sender, "--to", receiver])["result"]
        assert row["route_approved"] is False
        assert row["source"]["provider"] == ("codex" if sender == "engine" else operator_provider)
        assert row["target"]["provider"] == ("codex" if receiver == "engine" else operator_provider)
        assert row["sender_binding_ready"] == (sender == "engine")
        assert row["recipient_binding_ready"] == (receiver == "engine")
    run(["peers", "--to", "analysis"], 2)
    body = tmp_path / "message.json"
    body.write_text('{"task":"inspect job work"}')
    send = ["mail", "send", "--kind", "request", "--id", "request-1", "--file", str(body), "--to"]
    run([*send, "engine"], 4)  # An operator terminal has no authenticated mail channel.
    monkeypatch.setattr(cli, "require_actor", lambda: engine)
    for _ in range(2):
        run([*send, "analysis"], 3)
    assert run(["job", "status", "work"])["jobs"][0]["state"] == "running"
    with store.connect(deploy.directory, deploy.id) as db:
        assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
        with pytest.raises(store.StateConflict):
            jobs.record_session_result(
                db, mail.Root(analysis["lineage"], 1, engine.thread), "work", 73, exit_code=0
            )
        with pytest.raises(store.StateConflict):
            jobs.record_session_result(db, engine, "work", 74, exit_code=0)
        jobs.record_session_result(db, engine, "work", 73, exit_code=0)
    recorded = run(["job", "result", "work"])
    assert recorded["source"] == "recorded ledger"
    assert recorded["jobs"][0]["exit_code"] == 0


@pytest.mark.parametrize(
    ("source", "target"), [("engineer", "qwen-operator"), ("qwen-operator", "engineer")]
)
def test_mixed_role_route_is_rejected_by_configuration(mixed, capsys, source, target):
    manifest = mixed.worktree / ".harness/team.toml"
    with manifest.open("a") as stream:
        stream.write(f'\n[routes.by_role]\n{source} = ["{target}"]\n')
    assert main(["launch", "analysis", "--dry-run", "--json"]) == 2
    refusal = json.loads(capsys.readouterr().out)
    assert refusal["category"] == "validation"
    assert f"routes.by_role.{source} requires managed peer mail" in refusal["message"]


def test_operator_graph_mixed_handoff_and_correction(operator_provider, tmp_path, capsys):
    from test_graph_cli import plain_plan, run_json, save_private

    plan = plain_plan()
    plan["slices"][0]["nodes"][1]["seat"] = "analysis"
    path = save_private(tmp_path / "mixed-plan.json", plan)
    run_json(capsys, ["graph", "apply", str(path)])
    for seat, outcome, previous in (
        ("engine", "done", None),
        ("analysis", "changes", "done"),
        ("engine", "done", "changes"),
        ("analysis", "approve", "done"),
    ):
        reserved = run_json(capsys, ["graph", "reserve", "--seat", seat])["graph"]
        assert reserved["operator"] is True
        token = reserved["token"]
        if previous:
            assert reserved["handoff"]["outcome"] == previous
        run_json(capsys, ["graph", "delivery", token, "delivered"])
        end = run_json(
            capsys,
            ["graph", "complete", token, outcome, "--evidence", f"Operator recorded {outcome}"],
        )
    assert end["graph"]["current"] is None
