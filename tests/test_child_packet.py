import hashlib
import json
import os
import subprocess
import sys

import pytest

from harness import cli, launch, store
from harness.discovery import Repository, deployment_for

ROLE_MARKER = "Synthetic assignment"
ROLE_TEXT = f"# {ROLE_MARKER}\n\nCompare café settings.\nPreserve the next line.\n\n"
ROLE_HASH = hashlib.sha256(ROLE_TEXT.encode("utf-8")).hexdigest()
READ_REVIEWER = ["child", "instructions", "--seat", "engine", "--slot", "reviewer", "--json"]


class ExecIntercepted(BaseException):
    """Stop at the exec boundary after the real reservation has been recorded."""


@pytest.fixture
def deployment(tmp_path, monkeypatch, capsys):
    project = tmp_path / "project"
    common_dir = project / ".git"
    common_dir.mkdir(parents=True)
    identity = common_dir.stat()
    repo = Repository(project, common_dir, "sha256", None, identity.st_dev, identity.st_ino)
    monkeypatch.setattr(cli, "discover", lambda _: repo)
    monkeypatch.setattr(launch, "discover", lambda _: repo)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(project)
    assert cli.main(["init", "--json"]) == 0
    capsys.readouterr()
    (project / ".harness/roles/luna.md").write_text(ROLE_TEXT, encoding="utf-8")
    monkeypatch.setattr(
        launch.host,
        "host_report",
        lambda: {
            "cli_path": "/fixture/codex",
            "cli_version": "fixture",
            "native_launch_available": True,
        },
    )
    monkeypatch.setattr(os, "isatty", lambda _: True)
    attempts = []

    def intercept(_, argv):
        attempts.append(argv)
        raise ExecIntercepted

    monkeypatch.setattr(os, "execv", intercept)
    return project, deployment_for(repo), attempts


@pytest.fixture
def attempted(deployment):
    project, deploy, attempts = deployment
    with pytest.raises(ExecIntercepted):
        cli.main(["launch", "engine"])
    return project, deploy, attempts


def private_rows(deploy):
    with store.connect(deploy.directory, deploy.id, readonly=True) as db:
        return {
            table: [tuple(row) for row in db.execute(f"SELECT * FROM {table}")]
            for table in ("launch_intents", "generations", "child_slots", "child_bindings")
        }


def read_reviewer(capsys, expected=0):
    assert cli.main(READ_REVIEWER) == expected
    return json.loads(capsys.readouterr().out)


def snapshot_path(deploy):
    return next((deploy.directory / "role-snapshots").glob("*/luna.md"))


def test_new_pin_serves_original_instructions_after_portable_drift(attempted, capsys):
    project, deploy, _ = attempted
    pinned = snapshot_path(deploy)
    source = project / ".harness/roles/luna.md"
    source.write_text("Future settings for a different reviewer revision.\n", encoding="utf-8")

    response = read_reviewer(capsys)

    assert (response["seat"], response["slot"], response["role"]) == ("engine", "reviewer", "luna")
    assert (response["model"], response["effort"]) == ("gpt-6-luna", "medium")
    assert response["role_revision"] == pinned.parent.name
    assert response["sha256"] == ROLE_HASH
    assert (
        response["instructions"].encode("utf-8") == pinned.read_bytes() == ROLE_TEXT.encode("utf-8")
    )


@pytest.mark.parametrize("failure", ["changed-bytes", "missing", "linked"])
def test_new_pin_refuses_untrusted_snapshot(attempted, tmp_path, capsys, failure):
    _, deploy, _ = attempted
    pinned = snapshot_path(deploy)
    if failure == "changed-bytes":
        pinned.write_text("Unverified fixture instructions.\n", encoding="utf-8")
    else:
        pinned.unlink()
        if failure == "linked":
            outside = tmp_path / "lookalike.md"
            outside.write_text(ROLE_TEXT, encoding="utf-8")
            pinned.symlink_to(outside)

    response = read_reviewer(capsys, expected=3)

    assert response["category"] == "conflict"
    assert "snapshot" in response["message"]
    assert "instructions" not in response
    assert "Unverified fixture instructions" not in response["message"]


def test_legacy_pin_requires_original_portable_role_and_matching_bytes(attempted, capsys):
    project, deploy, _ = attempted
    # Older launch specs contain the semantic role revision but omit instruction_digests.
    with store.connect(deploy.directory, deploy.id) as db, store.transaction(db):
        spec = store.seats(db)[0]["spec"]
        del spec["instruction_digests"]
        db.execute("UPDATE launch_specs SET spec = ?", (json.dumps(spec),))

    assert read_reviewer(capsys)["instructions"] == ROLE_TEXT
    team = project / ".harness/team.toml"
    contents = team.read_text(encoding="utf-8")
    team.write_text(contents.replace('"frozen-review", ', "", 1), encoding="utf-8")

    # Instructions are still byte-exact, but the changed role can no longer back the old pin.
    response = read_reviewer(capsys, expected=3)
    assert "original portable role revision" in response["message"]
    assert "instructions" not in response
    team.write_text(contents, encoding="utf-8")
    pinned = snapshot_path(deploy)
    pinned.write_text("Different snapshot bytes.\n", encoding="utf-8")
    response = read_reviewer(capsys, expected=3)
    assert "launch-time pin" in response["message"]
    assert "instructions" not in response


def test_startup_argv_reveals_assignment_only_via_parent_reader(attempted, capsys):
    _, deploy, attempts = attempted
    real_argv = attempts[0]
    instructions, raw_packet = real_argv[-1].split("Startup packet follows.\n", 1)
    packet = json.loads(raw_packet)
    (reviewer,) = packet["startup_slots"]
    assert (reviewer["slot"], reviewer["count"]) == ("reviewer", 1)
    assert reviewer["instruction_sha256"] == ROLE_HASH
    assert reviewer["instruction_path"] == str(snapshot_path(deploy))
    assert reviewer["parent_read_argv"] == [
        sys.executable,
        "-I",
        "-m",
        "harness.cli",
        *READ_REVIEWER,
    ]
    assert "fork_turns none" in instructions
    assert "default native agent type" in instructions
    assert "full verified instruction text verbatim" in instructions
    assert "actual native task identity for one direct follow-up" in instructions
    assert "Preserve the original child reservation" in instructions
    assert ROLE_MARKER not in real_argv[-1]

    # Prove the installed console entry can start without a `harness` executable on PATH.
    interpreter, *reader_args = reviewer["parent_read_argv"]
    help_result = subprocess.run(
        [interpreter, "-B", *reader_args, "--help"],
        env={**os.environ, "PATH": ""},
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--seat SEAT" in help_result.stdout and "--slot SLOT" in help_result.stdout

    assert cli.main(["launch", "engine", "--dry-run", "--json"]) == 0
    preview = capsys.readouterr().out
    assert json.loads(preview)["argv"] == [*real_argv[:-1], "<advisory startup packet>"]
    for private_detail in (ROLE_MARKER, "role-snapshots", "parent_read_argv"):
        assert private_detail not in preview


def test_repeated_reader_recovers_same_slot_without_early_ready(attempted, capsys):
    _, deploy, attempts = attempted
    before = private_rows(deploy)
    assert len(before["launch_intents"]) == 1
    assert before["child_slots"] == before["child_bindings"] == []

    first = read_reviewer(capsys)
    assert read_reviewer(capsys) == first
    assert cli.main(["launch", "engine", "--json"]) == 3
    assert "occupied" in json.loads(capsys.readouterr().out)["message"]
    assert cli.main(["status", "--json"]) == 0
    output = capsys.readouterr().out
    engine = json.loads(output)["roots"]["engine"]

    assert len(attempts) == 1 and private_rows(deploy) == before
    assert (engine["epoch"], engine["launch_state"], engine["binding"]) == (
        1,
        "attempted",
        "unverified",
    )
    assert engine["startup_slots"]["reviewer"] == {
        "role": "luna",
        "count": 1,
        "ready": "unverified",
        "observed": 0,
    }
    assert ROLE_MARKER not in output and "role-snapshots" not in output
