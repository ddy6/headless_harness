import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from test_discovery import add_commit, git
from test_maintenance import prepare_team, retire

import harness
from harness import store
from harness.cli import main


def test_machine_usage_error(capsys):
    assert main(["--json", "role", "typo"]) == 2
    assert json.loads(capsys.readouterr().out)["category"] == "validation"


def test_cold_status_skips_unrelated_command_imports(tmp_path, monkeypatch, capsys):
    project = tmp_path / "project"
    subprocess.run(["git", "init", "-q", project], check=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(project)
    assert main(["init", "--json"]) == 0
    deployment = json.loads(capsys.readouterr().out)["deployment"]

    # Use a fresh interpreter so earlier access and graph tests cannot mask eager imports.
    probe = """
import sys
before = set(sys.modules)
from harness.cli import main
assert main(["status", "--json"]) == 0
assert main(["--json", "status", "engine"]) == 0
assert "harness.repository_access" not in sys.modules
assert "harness.graph_cli" not in sys.modules
assert "harness.batches" in sys.modules
assert not {"http.client", "ssl", "_ssl"}.intersection(set(sys.modules) - before)
"""
    monkeypatch.setenv("PYTHONPATH", str(Path(harness.__file__).resolve().parents[1]))
    output = subprocess.check_output([sys.executable, "-c", probe], text=True)
    roster, selected = map(json.loads, output.splitlines())
    assert roster["deployment"] == selected["deployment"] == deployment
    assert selected["seat"] == {**roster["roots"]["engine"], "settings_source": "configuration"}


def test_status_parser_preserves_errors_and_nested_commands(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert main(["status", "--bad-option", "--json"]) == 2
    assert "unrecognized arguments" in json.loads(capsys.readouterr().out)["message"]
    assert main(["--json", "status", "engine"]) == 3
    assert json.loads(capsys.readouterr().out)["category"] == "conflict"
    assert main(["team", "status", "missing", "--json"]) == 3
    assert json.loads(capsys.readouterr().out)["command"] == "team status"
    assert not (tmp_path / "state").exists()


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


def test_root_archive_cli_preserves_roster_and_inspects_exact_lineage(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    project, deploy, _, review = prepare_team(tmp_path)
    with store.connect(deploy.directory, deploy.id) as db:
        retire(db, review)
        successor = store.reserve_launch(
            db,
            review.thread,
            expected_epoch=0,
            config_digest="fixture-config",
            role_revision="fixture-role",
            worktree=str(project),
        )
    monkeypatch.chdir(project)

    def root_json(*args, exit_code=0):
        assert main(["root", *args, "--json"]) == exit_code
        return json.loads(capsys.readouterr().out)

    roster = root_json("list")
    assert roster["roots"]["review"]["lineage"] == successor["lineage"]
    listed = root_json("list", "--retired")
    assert listed["schema"] == 1 and listed["deployment"] == deploy.id
    [row] = listed["retired"]
    assert row["lineage"] == review.lineage and row["alias"] == "review"
    assert row["epoch"] == review.epoch and row["eligible"] and not row["archived"]
    assert root_json("list", "--archived")["archived"] == []
    assert root_json("show", review.lineage)["lineage"] == row
    for wrong_id in ("review", review.lineage[:8], successor["lineage"]):
        assert root_json("archive", wrong_id, exit_code=3)["category"] == "conflict"
    assert root_json("list", "--archived", "--retired", exit_code=2)["category"] == "validation"

    archived = root_json("archive", review.lineage)["lineage"]
    assert archived["archived"] is True and archived["changed"] is True
    assert root_json("archive", review.lineage)["lineage"] == {**archived, "changed": False}
    assert root_json("list", "--retired")["retired"] == []
    assert root_json("list", "--archived")["archived"] == [
        root_json("show", review.lineage)["lineage"]
    ]
    assert main(["root", "show", review.lineage]) == 0
    summary = capsys.readouterr().out
    assert all(part in summary for part in (review.lineage, "review", "generation 1", "archived"))
    assert root_json("list") == roster

    restored = root_json("unarchive", review.lineage)["lineage"]
    assert restored["archived"] is False and restored["changed"] is True
    assert restored["revision"] != archived["revision"]
    assert root_json("list", "--archived")["archived"] == []
    assert root_json("list", "--retired")["retired"] == [
        root_json("show", review.lineage)["lineage"]
    ]
    assert root_json("list") == roster


def test_root_history_cli_resolves_only_the_current_registered_deployment(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    project, deploy, _, review = prepare_team(tmp_path)
    with store.connect(deploy.directory, deploy.id) as db:
        retire(db, review)
    git(project, "symbolic-ref", "HEAD", "refs/heads/main")
    add_commit(project)
    linked = tmp_path / "linked"
    git(project, "worktree", "add", "--quiet", "--detach", linked)

    def cli(cwd, *argv, exit_code=0):
        result = subprocess.run(
            [sys.executable, "-m", "harness.cli", *argv, "--json"],
            cwd=cwd,
            env={**os.environ, "PYTHONPATH": str(Path(harness.__file__).resolve().parents[1])},
            capture_output=True,
            text=True,
        )
        assert result.returncode == exit_code, result.stdout + result.stderr
        return json.loads(result.stdout)

    assert cli(linked, "root", "show", review.lineage)["deployment"] == deploy.id
    unrelated = tmp_path / "unrelated"
    subprocess.run(["git", "init", "-q", unrelated], check=True)
    assert cli(unrelated, "root", "list", "--retired", exit_code=3)["category"] == "conflict"
    assert cli(unrelated, "init")["deployment"] != deploy.id
    assert cli(unrelated, "root", "archive", review.lineage, exit_code=3)["category"] == "conflict"
    assert cli(project, "root", "show", review.lineage)["lineage"]["archived"] is False
