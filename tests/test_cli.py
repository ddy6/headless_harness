import json
import subprocess

from harness.cli import main


def test_machine_usage_error(capsys):
    assert main(["--json", "role", "typo"]) == 2
    assert json.loads(capsys.readouterr().out)["category"] == "validation"


def test_cli_from_subdirectory_and_drift(tmp_path, monkeypatch, capsys):
    project = tmp_path / "project"
    subprocess.run(["git", "init", "-q", project], check=True)
    nested = project / "nested"
    nested.mkdir()
    monkeypatch.chdir(nested)
    assert main(["--json", "init", "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["dry_run"]
    assert not (project / ".harness").exists()
    assert main(["init", "--json"]) == 0
    applied = json.loads(capsys.readouterr().out)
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
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    monkeypatch.chdir(tmp_path)
    assert main(["init", "--template", "missing", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["category"] == "validation"
    assert not (tmp_path / ".harness").exists()
