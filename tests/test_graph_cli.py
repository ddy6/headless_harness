import json
import os
import subprocess
from pathlib import Path

import pytest

from harness.cli import main


def make_project(tmp_path, monkeypatch, capsys):
    project = tmp_path / "project"
    subprocess.run(["git", "init", "-q", project], check=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private-state"))
    monkeypatch.chdir(project)
    assert main(["init", "--json"]) == 0
    capsys.readouterr()
    return project


def plain_plan():
    return {
        "schema": 1,
        "slices": [
            {
                "id": "slice-a",
                "nodes": [
                    {"id": "work-a", "kind": "work", "seat": "engine", "task": "Do bounded work."},
                    {
                        "id": "review-a",
                        "kind": "review",
                        "seat": "review",
                        "task": "Review work-a.",
                        "on_changes": {"target": "work-a", "limit": 2},
                    },
                ],
            }
        ],
    }


def save_private(path, value):
    path.write_text(json.dumps(value))
    path.chmod(0o600)
    return path


def run_json(capsys, args, expected=0):
    assert main([*args, "--json"]) == expected
    return json.loads(capsys.readouterr().out)


def test_graph_status_is_read_only_and_no_create(tmp_path, monkeypatch, capsys):
    project = tmp_path / "project"
    subprocess.run(["git", "init", "-q", project], check=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private-state"))
    monkeypatch.chdir(project)
    data = run_json(capsys, ["graph", "status"])
    assert data["graph"]["revision"] is None
    assert data["graph"]["plan"] is None
    assert not (tmp_path / "private-state").exists()


def test_graph_draft_creates_private_editable_template_outside_git(tmp_path, monkeypatch, capsys):
    project = make_project(tmp_path, monkeypatch, capsys)
    data = run_json(capsys, ["graph", "draft"])
    draft = data["graph_draft"]
    path = Path(draft["path"])
    assert path.is_file() and path.stat().st_mode & 0o777 == 0o600
    assert not path.is_relative_to(project)
    envelope = json.loads(path.read_text())
    assert envelope["format"] == "harness-graph-draft-v1"
    assert envelope["expected_revision"] is None
    nodes = envelope["plan"]["slices"][0]["nodes"]
    assert nodes[0]["seat"] == "engine"
    assert nodes[1]["seat"] == "review"
    assert nodes[1]["on_changes"] == {"target": "work-1", "limit": 2}
    second = run_json(capsys, ["graph", "draft"])["graph_draft"]
    assert second["path"] != draft["path"]
    assert Path(second["path"]).is_file()


def test_graph_apply_plain_initial_plan_then_status(tmp_path, monkeypatch, capsys):
    make_project(tmp_path, monkeypatch, capsys)
    invalid = plain_plan()
    invalid["slices"][0]["nodes"][0]["seat"] = "unconfigured"
    invalid_path = save_private(tmp_path / "invalid.json", invalid)
    assert (
        run_json(capsys, ["graph", "apply", str(invalid_path)], expected=2)["category"]
        == "validation"
    )

    plan_path = save_private(tmp_path / "plan.json", plain_plan())
    applied = run_json(capsys, ["graph", "apply", str(plan_path)])
    graph_state = applied["graph"]
    assert graph_state["revision"]
    assert graph_state["current"]["node"]["id"] == "work-a"
    assert graph_state["current"]["phase"] == "queued"

    status = run_json(capsys, ["graph", "status"])["graph"]
    assert status["revision"] == graph_state["revision"]
    assert status["plan"] == plain_plan()


def test_graph_apply_requires_private_path_single_link_and_revision_guard(
    tmp_path, monkeypatch, capsys
):
    project = make_project(tmp_path, monkeypatch, capsys)
    plan_path = save_private(tmp_path / "plan.json", plain_plan())
    first = run_json(capsys, ["graph", "apply", str(plan_path)])["graph"]

    revised = plain_plan()
    revised["slices"][0]["nodes"][0]["task"] = "Updated unattempted task."
    updated_path = save_private(tmp_path / "updated.json", revised)
    assert (
        run_json(capsys, ["graph", "apply", str(updated_path)], expected=2)["category"]
        == "validation"
    )
    stale = run_json(
        capsys,
        ["graph", "apply", str(updated_path), "--expected-revision", "stale"],
        expected=3,
    )
    assert stale["category"] == "conflict"
    updated = run_json(
        capsys,
        ["graph", "apply", str(updated_path), "--expected-revision", first["revision"]],
    )["graph"]
    assert updated["revision"] != first["revision"]

    inside = save_private(project / "private-plan.json", plain_plan())
    assert run_json(capsys, ["graph", "apply", str(inside)], expected=2)["category"] == "validation"

    hardlink = tmp_path / "linked-plan.json"
    os.link(updated_path, hardlink)
    assert (
        run_json(
            capsys,
            ["graph", "apply", str(hardlink), "--expected-revision", updated["revision"]],
            expected=2,
        )["category"]
        == "validation"
    )


def test_graph_apply_refuses_fifo_without_waiting_for_a_writer(tmp_path, monkeypatch, capsys):
    make_project(tmp_path, monkeypatch, capsys)
    fifo = tmp_path / "plan.fifo"
    os.mkfifo(fifo, 0o600)
    result = run_json(capsys, ["graph", "apply", str(fifo)], expected=2)
    assert result["category"] == "validation"


def test_graph_draft_carries_compare_and_swap_base(tmp_path, monkeypatch, capsys):
    make_project(tmp_path, monkeypatch, capsys)
    plan = save_private(tmp_path / "plan.json", plain_plan())
    original = run_json(capsys, ["graph", "apply", str(plan)])["graph"]

    draft_path = tmp_path / "draft.json"
    draft = run_json(capsys, ["graph", "draft", "--to", str(draft_path)])["graph_draft"]
    assert draft["expected_revision"] == original["revision"]
    envelope = json.loads(draft_path.read_text())
    envelope["plan"]["slices"][0]["nodes"][0]["task"] = "Changed task."
    draft_path.write_text(json.dumps(envelope))
    draft_path.chmod(0o600)

    # An intervening plan update makes this saved draft stale.
    intervening = plain_plan()
    intervening["slices"][0]["nodes"][0]["task"] = "Concurrent update."
    newer = save_private(tmp_path / "newer.json", intervening)
    run_json(
        capsys,
        ["graph", "apply", str(newer), "--expected-revision", original["revision"]],
    )
    result = run_json(capsys, ["graph", "apply", str(draft_path)], expected=3)
    assert result["category"] == "conflict"


def test_operator_graph_lifecycle_and_review_changes_loop(tmp_path, monkeypatch, capsys):
    make_project(tmp_path, monkeypatch, capsys)
    plan_path = save_private(tmp_path / "plan.json", plain_plan())
    run_json(capsys, ["graph", "apply", str(plan_path)])

    reserved = run_json(capsys, ["graph", "reserve", "--seat", "engine"])["graph"]
    assert reserved["phase"] == "reserved" and reserved["operator"] is True
    token = reserved["token"]
    run_json(capsys, ["graph", "delivery", token, "delivered"])
    done = run_json(capsys, ["graph", "complete", token, "done", "--evidence", "work complete"])
    assert done["graph"]["current"]["node"]["id"] == "review-a"

    reserved = run_json(capsys, ["graph", "reserve", "--seat", "review"])["graph"]
    run_json(capsys, ["graph", "delivery", reserved["token"], "delivered"])
    changed = run_json(
        capsys,
        ["graph", "complete", reserved["token"], "changes", "--evidence", "Fix the edge case."],
    )
    assert changed["graph"]["current"]["node"]["id"] == "work-a"
    assert changed["graph"]["current"]["handoff"]["outcome"] == "changes"


def test_operator_can_retry_a_blocked_occurrence_without_erasing_receipt(
    tmp_path, monkeypatch, capsys
):
    make_project(tmp_path, monkeypatch, capsys)
    plan = plain_plan()
    plan["slices"][0]["nodes"] = [plan["slices"][0]["nodes"][0]]
    path = save_private(tmp_path / "work-only.json", plan)
    run_json(capsys, ["graph", "apply", str(path)])
    reserved = run_json(capsys, ["graph", "reserve", "--seat", "engine"])["graph"]
    token = reserved["token"]
    run_json(capsys, ["graph", "delivery", token, "delivered"])
    blocked = run_json(
        capsys,
        ["graph", "complete", token, "block", "--evidence", "Need operator decision."],
    )["graph"]
    assert blocked["blocked"] == "node-blocked"
    retried = run_json(
        capsys,
        ["graph", "reconcile", token, "retry", "--evidence", "Retry after correction."],
    )["graph"]
    assert retried["paused"] is True
    assert retried["blocked"] is None
    assert retried["current"]["phase"] == "queued"
    assert any(
        event["kind"] == "operator-reconciled" and event["detail"]["disposition"] == "retry"
        for event in retried["history"]
    )
    resumed = run_json(capsys, ["graph", "resume", "--evidence", "Ready for retry."])["graph"]
    assert resumed["paused"] is False


def test_managed_delivery_reconcile_requires_and_records_exact_native_turn(
    tmp_path, monkeypatch, capsys
):
    project = make_project(tmp_path, monkeypatch, capsys)
    plan_path = save_private(tmp_path / "plan.json", plain_plan())
    run_json(capsys, ["graph", "apply", str(plan_path)])
    from harness import graph
    from harness.discovery import deployment_for, discover

    deployment = deployment_for(discover(project))
    # A URL-safe random suffix can begin with a dash. The full token must still
    # work as a positional argument alongside options in a recovery command.
    monkeypatch.setattr(graph.secrets, "token_urlsafe", lambda _: "--random-suffix")
    claim = graph.reserve(
        deployment.directory,
        seat="engine",
        lineage="native-lineage",
        epoch=7,
        boundary="turn-before-dispatch",
    )
    graph.delivery(deployment.directory, token=claim["token"], disposition="unknown")

    missing_turn = run_json(
        capsys,
        ["graph", "reconcile", claim["token"], "delivered", "--evidence", "Observed delivery."],
        expected=2,
    )
    assert missing_turn["category"] == "validation"
    reconciled = run_json(
        capsys,
        [
            "graph",
            "reconcile",
            claim["token"],
            "delivered",
            "--native-turn",
            "exact-delivery-turn",
            "--evidence",
            "Observed the exact native turn receipt.",
        ],
    )["graph"]
    assert reconciled["current"]["phase"] == "delivered"
    assert reconciled["current"]["native_turn"] == "exact-delivery-turn"


def test_launch_graph_is_explicit_and_managed_only(tmp_path, monkeypatch, capsys):
    project = make_project(tmp_path, monkeypatch, capsys)
    from harness import launch
    from harness.discovery import discover

    calls = []
    monkeypatch.setattr(
        launch, "launch", lambda *args, **kwargs: calls.append(kwargs) or {"ok": True}
    )
    assert main(["launch", "engine", "--managed", "--graph", "--dry-run", "--json"]) == 0
    capsys.readouterr()
    assert calls[-1]["graph_work"] is True
    args = main(["launch", "engine", "--graph", "--dry-run", "--json"])
    assert args == 0  # Parser forwards the explicit request; launch validates the pairing.
    capsys.readouterr()
    monkeypatch.undo()
    with pytest.raises(ValueError, match="--graph requires --managed"):
        launch.launch(discover(project), "engine", dry_run=True, graph_work=True)


def test_preview_shows_execution_pins_without_applying(tmp_path, monkeypatch, capsys):
    make_project(tmp_path, monkeypatch, capsys)
    work = plain_plan()["slices"][0]["nodes"][0]
    execution = {"id": "build", "seat": "engine", "nodes": [work]}
    save_private(tmp_path / "work.json", execution)
    plan = save_private(
        tmp_path / "plan.json",
        {
            "schema": 1,
            "enrollment": {"mode": "auto", "coordinator": "engine"},
            "slices": [{"id": "candidate", "execution_file": "work.json"}],
        },
    )
    preview = run_json(capsys, ["graph", "apply", str(plan), "--dry-run"])["graph_preview"]
    (ref,) = preview["execution_refs"]
    assert ref["slice"] == "candidate" and ref["id"] == "build" and ref["seat"] == "engine"
    assert run_json(capsys, ["graph", "status"])["graph"]["revision"] is None
    assert (
        run_json(capsys, ["graph", "apply", str(plan)])["graph"]["plan"]["slices"][0]["execution"][
            "revision"
        ]
        == ref["revision"]
    )
