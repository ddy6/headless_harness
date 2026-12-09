import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from harness import claude, config, dashboard_terminal, launch, store, teams, terminal_open
from harness.cli import main
from harness.discovery import deployment_for, discover


@pytest.fixture
def seat(tmp_path, monkeypatch, capsys):
    work = tmp_path / "project"
    subprocess.run(["git", "init", "-q", work], check=True)
    monkeypatch.chdir(work)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert main(["init", "--template", "claude-team", "--json"]) == 0
    capsys.readouterr()
    monkeypatch.setattr(launch.host, "host_report", lambda: pytest.fail("unexpected Codex lookup"))
    return discover(work)


@pytest.fixture
def interface(tmp_path, monkeypatch):
    entry = tmp_path / "binary"
    entry.write_bytes(b"\x7fELFfixture")
    entry.chmod(0o755)
    (tmp_path / "claude").symlink_to(entry)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])

    def read(argv, home, *, env):
        assert argv[0] == entry and Path(home).is_dir()
        assert Path(env["CLAUDE_CONFIG_DIR"]).parent == Path(home)
        return {
            "--version": "1.2.3 (Claude Code)",
            "--help": "Usage: claude [options]\n--model <id>\n--append-system-prompt <text>",
        }[argv[1]]

    monkeypatch.setattr(claude, "probe", read)
    return entry


def test_missing_and_script_hosts_do_not_reserve(seat, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert main(["doctor", "--host", "--provider", "claude", "--json"]) == 0
    missing = json.loads(capsys.readouterr().out)["host"]
    assert missing["cli_version"] is None and not missing["native_launch_available"]
    script = tmp_path / "claude"
    script.write_text("#!/bin/sh\nexit 99\n")
    script.chmod(0o755)
    assert "Script launchers" in claude.host_report()["launch_problem"]
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.defpath)
    assert main(["launch", "analysis", "--json"]) == 4
    assert launch.roster(seat, seat="analysis")["seat"]["lineage"] is None


def test_operator_preview_exec_and_unverified_identity(seat, interface, monkeypatch, capsys):
    def invoke(*args, code=0):
        assert main([*args, "--json"]) == code
        return json.loads(capsys.readouterr().out)

    provider = invoke("doctor", "--host", "--provider", "claude")["host"]
    assert provider["build"]["entry_sha256"] == claude.digest(interface)
    assert provider["cli_version"] == "1.2.3"
    role = (seat.worktree / ".harness/roles/claude-operator.md").read_text()
    dry = invoke("launch", "analysis", "--model=--resume", "--dry-run")
    assert dry["argv"] == [
        str(interface),
        "--model=--resume",
        "--append-system-prompt=<pinned instructions>",
    ]
    assert role.strip() not in json.dumps(dry) and dry["workspace_mode"] == "operator-controlled"
    monkeypatch.setattr(terminal_open, "_Tmux", lambda _: None)
    for opt in ([], ["--foreground"]):
        assert (
            invoke("open", "analysis", *opt, "--dry-run")["result"]["settings"]["Provider"]
            == "claude"
        )
    preview = invoke("open", "analysis", "--detach", "--dry-run", code=4)
    assert preview["message"] == invoke("open", "analysis", "--detach", code=4)["message"]
    for options in ({"workspace_write": True}, {"workspace_write": False}, {"managed": True}):
        with pytest.raises(launch.LaunchUnavailable):
            terminal_open.describe_terminal(seat, "analysis", options=options)
    pin = terminal_open.describe_terminal(seat, "analysis", options={"operator_access": True})
    assert pin["provider_evidence"]["provider_build"] == provider["build"]
    monkeypatch.setattr(os, "isatty", lambda _: True)
    interface.write_bytes(b"\x7fELFchanged")
    with pytest.raises(store.StateConflict, match="changed"):
        launch.launch(seat, "analysis", dry_run=False, expected_config=pin["configuration"])
    interface.write_bytes(b"\x7fELFfixture")

    class Executed(Exception):
        pass

    def execv(binary, argv):
        assert binary == str(interface) and argv == [binary, "--append-system-prompt=" + role]
        raise Executed

    monkeypatch.setattr(os, "execv", execv)
    monkeypatch.setattr(launch.host, "title_current_tty", lambda _: None)
    with pytest.raises(Executed):
        launch.launch(seat, "analysis", dry_run=False, expected_config=pin["configuration"])
    assert invoke("launch", "analysis", code=3)["category"] == "conflict"
    assert "attested" in invoke("resume", "analysis", "--managed", code=4)["message"]
    current = launch.roster(seat, seat="analysis")["seat"]
    assert current["provider_build"] == provider["build"]
    assert current["native_session"] == {
        "provider": "claude",
        "id": None,
        "disposition": "unverified",
    }
    assert current["native_thread"] is current["observed_model"] is None
    dep = deployment_for(seat)
    with store.connect(dep.directory, dep.id, readonly=True) as db:
        assert len(store.seats(db)) == 1


@pytest.mark.parametrize(
    "child_exit, command_exit, category", [(0, 0, "ok"), (17, 4, "unavailable")]
)
def test_foreground_exit_keeps_attempted_seat(
    seat, interface, monkeypatch, capsys, child_exit, command_exit, category
):
    monkeypatch.setattr(os, "isatty", lambda _: True)
    monkeypatch.setattr(os, "ttyname", lambda _: "/dev/fixture")
    monkeypatch.setattr(launch.host, "title_current_tty", lambda _: None)
    monkeypatch.setattr(
        claude,
        "launch_argv",
        lambda *_: [sys.executable, "-I", "-c", f"raise SystemExit({child_exit})"],
    )
    assert main(["open", "analysis", "--foreground", "--json"]) == command_exit
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["ok"] is (child_exit == 0)
    assert receipt["category"] == category
    assert receipt["exit_code"] == child_exit
    assert receipt["provider"] == "claude" and receipt["binding"] == "unverified"
    row = launch.roster(seat, seat="analysis")["seat"]
    assert row["launch_state"] == "attempted" and row["native_session"]["id"] is None
    assert main(["launch", "analysis", "--json"]) == 3


@pytest.mark.parametrize(
    "version,help_text",
    [
        ("1.2.3", "Usage: claude --append-system-prompt --model"),
        ("1.2.3 (Claude Code)", "Usage: claude --append-system-prompt-file --model"),
    ],
)
def test_unrecognized_interface(interface, monkeypatch, version, help_text):
    monkeypatch.setattr(
        claude, "probe", lambda args, *_a, **_k: version if args[-1] == "--version" else help_text
    )
    report = claude.host_report()
    assert not report["native_launch_available"] and report["cli_version"] is None


@pytest.mark.parametrize("mismatch", [None, "version", "digest", "system", "architecture"])
def test_native_evidence_requires_matching_host(interface, monkeypatch, mismatch):
    version = "2.1.331" if mismatch == "version" else "2.1.332"
    digest = "5b8214f8f082f3187420b27b4063b9b4f4d9412cd66ea436d6d1966ad582700f"
    monkeypatch.setattr(claude, "digest", lambda path: "0" * 64 if mismatch == "digest" else digest)
    monkeypatch.setattr(
        claude.platform, "system", lambda: "Linux" if mismatch == "system" else "Darwin"
    )
    monkeypatch.setattr(
        claude.platform, "machine", lambda: "x86_64" if mismatch == "architecture" else "arm64"
    )
    monkeypatch.setattr(
        claude,
        "probe",
        lambda args, *_a, **_k: (
            f"{version} (Claude Code)"
            if args[-1] == "--version"
            else "Usage: claude --append-system-prompt x --model id"
        ),
    )
    report = claude.host_report()
    assert report["native_launch_available"]
    rows = {row["operation"]: row for row in report["operations"]}
    for name in (
        "completed-session-resume",
        "peer-isolation",
        "completed-turn-fork",
        "streamed-reply",
        "supplied-counters",
        "interactive-onboarding",
    ):
        row = rows[name]
        assert row["transport"] == ("pty" if name == "interactive-onboarding" else "print")
        assert row["status"] == ("unverified" if mismatch else "observed")
        assert row.get("receipt_sha256") == (
            None if mismatch else "2f81653b06c9c6c8592cc086a8fd9225ed74a1104f1e941dd1a3caee6e3236cc"
        )
    for name in (
        "exact-resume",
        "managed-writer",
        "reattach",
        "mail",
        "graphs",
        "jobs",
        "children",
        "wait",
        "fork",
        "usage",
        "managed-access",
    ):
        assert rows[name]["status"] == "unavailable" and rows[name]["next_probe"]


def test_status_reads_original_generation_evidence_offline(seat, monkeypatch):
    dep = deployment_for(seat)
    historical = [{"operation": "session-capture", "status": "unverified", "reason": "fixture"}]
    with store.connect(dep.directory, dep.id) as db:
        res = store.reserve_launch(
            db,
            "analysis",
            expected_epoch=0,
            config_digest="fixture",
            role_revision="fixture",
            worktree=str(seat.worktree),
            spec={"provider": "claude", "role": "claude-operator", "operations": historical},
        )
        store.launch_attempt(db, res)
    monkeypatch.setattr(claude, "host_report", lambda: pytest.fail("status probed a live host"))
    row = launch.roster(seat, seat="analysis")["seat"]
    assert row["operations"] == historical and row["native_session"]["id"] is None


def test_review_displays_operator_provider_and_requires_its_access(seat, interface, monkeypatch):
    monkeypatch.setattr(terminal_open, "_Tmux", lambda _: None)
    monkeypatch.setattr(dashboard_terminal, "_require_terminal", lambda: None)
    deployment = deployment_for(seat)
    target = (deployment.id, teams.worktree_key(seat.worktree))
    for access in (None, "read-only", "workspace-write"):
        with pytest.raises(dashboard_terminal.TerminalControlError, match="operator-controlled"):
            dashboard_terminal.review(
                seat, target, "analysis", base="base", team="team", access=access
            )
    offered = dashboard_terminal.review(
        seat, target, "analysis", base="base", team="team", access="operator-controlled"
    )
    assert offered.proposal["provider"] == "claude"
    assert offered.proposal["access"] == "operator-controlled"
    assert dashboard_terminal.browser_preview(offered)["details"]["Provider"] == "claude"
    assert launch.roster(seat, seat="analysis")["seat"]["lineage"] is None


def test_mixed_configuration_keeps_codex_settings_and_refuses_managed_claude_roles():
    files = config.preset_files("mixed-team")
    codex = config.compile_config(files)["roots"]["engine"]
    files["team.toml"] = files["team.toml"].replace('provider = "qwen"', 'provider = "claude"')
    compiled = config.compile_config(files)
    assert compiled["roots"]["engine"] == codex
    root = compiled["roots"]["analysis"]
    assert root["provider"] == "claude" and root["native_slot_cap"] == 0
    assert root["effort"] is root["model"] is None
    with pytest.raises(config.ConfigError, match="qualified Claude mapping"):
        config.compile_config(files, overrides={"analysis": {"effort": "high"}})
    for direction in ('engineer = ["qwen-operator"]', 'qwen-operator = ["engineer"]'):
        with pytest.raises(config.ConfigError, match="managed peer mail, unavailable for Claude"):
            config.compile_config(
                {**files, "team.toml": files["team.toml"] + "\n[routes.by_role]\n" + direction}
            )
