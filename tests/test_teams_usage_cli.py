import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from test_discovery import add_commit, git
from test_usage import CHILD, LINEAGE, ROOT, counts, recorder, stamp, utc_day

import harness
from harness import teams, usage
from harness.cli import main
from harness.discovery import deployment_for, discover


@pytest.fixture
def state(tmp_path, monkeypatch):
    home = tmp_path / "private-state"
    monkeypatch.setenv("XDG_STATE_HOME", str(home))
    return home


def initialized(path, monkeypatch, capsys):
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-qb", "main", path], check=True)
    monkeypatch.chdir(path)
    assert main(["init", "--json"]) == 0
    deployment = deployment_for(discover(path))
    assert json.loads(capsys.readouterr().out)["deployment"] == deployment.id
    return deployment


def payload(capsys, *args, code=0):
    assert main(["teams", "usage", *args, "--json"]) == code
    return json.loads(capsys.readouterr().out)


def state_image(state):
    return {
        path.relative_to(state): (
            path.stat().st_mtime_ns,
            path.read_bytes() if path.is_file() else None,
        )
        for path in state.rglob("*")
    }


def assert_report(output, deployment, seat=None):
    assert {key: output[key] for key in ("schema", "command", "category", "ok", "deployment")} == {
        "schema": 1,
        "command": "teams usage",
        "category": "ok",
        "ok": True,
        "deployment": deployment.id,
    }
    assert datetime.fromisoformat(output["refreshed_at"]).utcoffset() == timedelta(0)
    assert output["usage"] == usage.report(deployment.directory, seat=seat)


def test_exact_deployments_outside_worktree_and_partial_registry(
    state, tmp_path, monkeypatch, capsys
):
    first, second = [tmp_path / owner / "same" for owner in ("one", "two")]
    one = initialized(first, monkeypatch, capsys)
    two = initialized(second, monkeypatch, capsys)
    linked = tmp_path / "linked"
    add_commit(first)
    git(first, "worktree", "add", "-q", "--detach", linked)
    assert deployment_for(discover(linked)) == one

    manifest = first / ".harness/team.toml"
    manifest.write_text(
        manifest.read_text().replace('worktree = "."', 'worktree = "../missing"', 1)
    )
    inventory, directories = teams.snapshot()
    by_id = {row["deployment"]: row for row in inventory["teams"]}
    assert by_id[one.id]["repository"] == by_id[two.id]["repository"] == "same"
    assert by_id[one.id]["name"] == by_id[two.id]["name"]
    assert by_id[one.id]["coverage"] == "partial" and directories[one.id] == one.directory

    assert usage.configure(two.directory, enabled=True)["enabled"]
    before = state_image(state)

    def request(cwd, deployment, seat):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "harness.cli",
                "teams",
                "usage",
                "--deployment",
                deployment.id,
                "--seat",
                seat,
                "--json",
            ],
            cwd=cwd,
            env={**os.environ, "PYTHONPATH": str(Path(harness.__file__).resolve().parents[1])},
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        return json.loads(result.stdout)

    with ThreadPoolExecutor(2) as pool:
        outside = pool.submit(request, tmp_path, one, "engine")
        from_linked = pool.submit(request, linked, two, "review")
        first_output, second_output = outside.result(), from_linked.result()
    assert_report(first_output, one, "engine")
    assert_report(second_output, two, "review")
    assert not first_output["usage"]["enabled"] and second_output["usage"]["enabled"]
    assert first_output["usage"]["timing"]["tokens_per_hour"] is None
    assert not (one.directory / usage.DATABASE).exists()
    assert state_image(state) == before


def test_projects_retained_usage_without_mutation(state, tmp_path, monkeypatch, capsys):
    deployment = initialized(tmp_path / "project", monkeypatch, capsys)
    directory = deployment.directory
    usage.configure(directory, enabled=True, max_threads=12)
    historical = recorder(directory, seat="historical")
    day = int(time.time() // 86400)
    historical.connected(stamp=stamp(day, 0))
    historical.turn_started("fixture-turn", stamp=stamp(day, 1))
    assert historical.observe(ROOT, None, counts(4), fresh=True, stamp=stamp(day, 2)) == "counted"
    assert historical.observe(CHILD, ROOT, counts(2), fresh=True, stamp=stamp(day, 3)) == "counted"
    historical.turn_completed("fixture-turn", stamp=stamp(day, 4))
    historical.disconnected(stamp=stamp(day, 5))
    engine = recorder(directory, thread="fixture-engine")
    assert engine.observe("fixture-engine", None, counts(1), fresh=True) == "counted"
    assert engine.observe("fixture-engine", None, counts(0)) == "gap"
    usage.configure(directory, enabled=False)
    before = state_image(state)
    monkeypatch.chdir(tmp_path)

    aggregate = payload(capsys, "--deployment", deployment.id)
    historical_output = payload(capsys, "--deployment", deployment.id, "--seat", "historical")
    empty_output = payload(capsys, "--deployment", deployment.id, "--seat", "unobserved")
    assert_report(aggregate, deployment)
    assert_report(historical_output, deployment, "historical")
    assert_report(empty_output, deployment, "unobserved")

    assert not aggregate["usage"]["enabled"] and aggregate["usage"]["max_threads"] == 12
    assert aggregate["usage"]["coverage"]["counter_gaps"] == 1
    selected = historical_output["usage"]
    assert selected["totals"]["root"]["totalTokens"] == 12
    assert selected["totals"]["child"]["totalTokens"] == 6
    timing = selected["timing"]
    assert timing["active_seconds"] == 3 and timing["connected_seconds"] == 5
    assert timing["tokens_per_hour"] > 0 and list(timing["days"]) == [utc_day(day)]
    assert empty_output["usage"]["coverage"]["threads"] == 0
    assert empty_output["usage"]["timing"]["tokens_per_hour"] is None
    assert all(
        private not in json.dumps(aggregate) for private in (ROOT, CHILD, LINEAGE, "fixture-turn")
    )
    assert state_image(state) == before


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("--deployment", ""),
        ("--deployment", "unknown", "--seat", ""),
        ("--deployment", "unknown", "--seat", "../review"),
        ("--deployment", "unknown", "--seat", "x" * 129),
    ],
)
def test_invalid_arguments_are_validation_before_registry_lookup(state, capsys, args):
    result = payload(capsys, *args, code=2)
    assert result["schema"] == 1 and not result["ok"]
    assert result["category"] == "validation" and "usage" not in result
    assert not state.exists()


def test_unknown_moved_and_rebound_deployments(state, tmp_path, monkeypatch, capsys):
    original = tmp_path / "project"
    deployment = initialized(original, monkeypatch, capsys)
    monkeypatch.chdir(tmp_path)
    assert (
        payload(capsys, "--deployment", str(deployment.directory), code=3)["category"] == "conflict"
    )
    moved = original.rename(tmp_path / "moved")
    unavailable = payload(capsys, "--deployment", deployment.id, code=4)
    assert unavailable["schema"] == 1 and unavailable["command"] == "teams usage"
    assert unavailable["category"] == "unavailable" and "usage" not in unavailable
    assert str(tmp_path) not in unavailable["message"]
    monkeypatch.chdir(moved)
    assert (
        main(["rebind", "--from", str(original / ".git"), "--deployment", deployment.id, "--json"])
        == 0
    )
    assert json.loads(capsys.readouterr().out)["deployment"] == deployment.id
    replacement = initialized(original, monkeypatch, capsys)
    assert replacement.id != deployment.id
    assert_report(payload(capsys, "--deployment", deployment.id), deployment)


@pytest.mark.parametrize("failure", ["registry", "ledger", "missing-ledger", "usage"])
def test_unreadable_registry_or_store_gives_safe_unavailable(
    state, tmp_path, monkeypatch, capsys, failure
):
    deployment = initialized(tmp_path / "project", monkeypatch, capsys)
    if failure == "registry":
        path = state / "headless-harness/registry.sqlite3"
    elif failure == "usage":
        usage.configure(deployment.directory, enabled=True)
        path = deployment.directory / usage.DATABASE
    else:
        path = deployment.directory / "state.sqlite3"
    if failure == "missing-ledger":
        path.unlink()
    else:
        path.write_bytes(b"private-fixture-invalid-sqlite")
    before = state_image(state)
    result = payload(capsys, "--deployment", deployment.id, code=4)
    assert result["category"] == "unavailable" and "usage" not in result and not result["ok"]
    assert str(tmp_path) not in result["message"] and "private-fixture" not in result["message"]
    assert state_image(state) == before
