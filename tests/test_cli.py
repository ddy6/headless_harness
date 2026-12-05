import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import harness
from harness.cli import main


def test_machine_usage_error(capsys):
    assert main(["--json", "role", "typo"]) == 2
    assert json.loads(capsys.readouterr().out)["category"] == "validation"


def test_self_test_refuses_combined_ledger_command_before_discovery(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["doctor", "--self-test", "--migrate", "--json"]) == 2
    response = json.loads(capsys.readouterr().out)
    assert response["category"] == "validation" and "separately" in response["message"]
    assert not list(tmp_path.iterdir())


def test_cli_from_subdirectory_and_drift(tmp_path, monkeypatch, capsys):
    state = tmp_path / "private"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    project = tmp_path / "project"
    subprocess.run(["git", "init", "-q", project], check=True)
    nested = project / "nested"
    nested.mkdir()
    monkeypatch.chdir(nested)
    assert main(["--json", "init", "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["dry_run"]
    assert not (project / ".harness").exists()
    assert not state.exists()
    assert main(["init", "--json"]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["deployment"] and applied["actor_mode"] == "operator-only"
    assert main(["role", "list", "--json"]) == 0
    roster = json.loads(capsys.readouterr().out)
    assert roster["digest"] == applied["digest"]
    assert set(roster["roles"]) >= {"engineer", "integrator", "luna"}
    assert not (nested / ".harness").exists()
    manifest = project / ".harness" / "team.toml"
    manifest.write_text(manifest.read_text() + "# operator change\n")
    assert main(["init", "--json"]) == 3
    conflict = json.loads(capsys.readouterr().out)
    assert conflict["category"] == "conflict" and not conflict["ok"]
    row = next(row for row in conflict["files"] if row["action"] == "conflict")
    assert row["path"] == "team.toml" and "+# operator change" in row["local_diff"]


def test_missing_preset_is_validation_without_writes(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path.parent / "state"))
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    monkeypatch.chdir(tmp_path)
    assert main(["init", "--template", "missing", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["category"] == "validation"
    assert not (tmp_path / ".harness").exists()


def test_linked_worktrees_init_through_independent_cli_processes(tmp_path):
    project, linked = tmp_path / "project", tmp_path / "linked"
    subprocess.run(["git", "init", "-qb", "main", "--object-format=sha256", project], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            project,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "seed",
        ],
        check=True,
    )
    subprocess.run(
        ["git", "-C", project, "worktree", "add", "-q", "-b", "review", linked], check=True
    )
    env = {
        **os.environ,
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PYTHONPATH": str(Path(harness.__file__).resolve().parents[1]),
    }

    def init(cwd):
        result = subprocess.run(
            [sys.executable, "-m", "harness.cli", "init", "--json"],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(result.stdout)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(init, [project, linked])
    assert first["deployment"] == second["deployment"]
    assert first["revision"] == second["revision"]
    commit = subprocess.check_output(["git", "-C", project, "rev-parse", "HEAD"], text=True).strip()
    assert first["revision"] == {"algorithm": "sha256", "commit": commit}
    assert (project / ".harness/lock.json").read_bytes() == (
        linked / ".harness/lock.json"
    ).read_bytes()
