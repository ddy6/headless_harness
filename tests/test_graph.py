import copy
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from harness import graph


@pytest.fixture
def directory(tmp_path):
    path = tmp_path / "graph-state"
    path.mkdir(mode=0o700)
    return path


def plan():
    return {
        "schema": 1,
        "slices": [
            {
                "id": "build",
                "nodes": [
                    {"id": "implement", "kind": "work", "seat": "engine", "task": "Implement."}
                ],
            },
            {
                "id": "release",
                "nodes": [
                    {
                        "id": "check",
                        "kind": "review",
                        "seat": "review",
                        "task": "Check.",
                        "on_changes": {"target": "implement", "limit": 1},
                    },
                    {"id": "finish", "kind": "work", "seat": "engine", "task": "Finish."},
                ],
            },
        ],
    }


def scope(seat="engine"):
    return {"seat": seat, "lineage": seat + "-lineage", "epoch": 1}


def dispatch(directory, boundary, *, seat="engine"):
    result = graph.reserve(directory, **scope(seat), boundary=boundary)
    assert result["phase"] == "reserved"
    native_turn = boundary + "-result"
    graph.delivery(
        directory,
        token=result["token"],
        disposition="delivered",
        native_turn=native_turn,
        compact=True,
    )
    return result, native_turn


def finish(directory, dispatch_result, outcome, evidence, *, seat="engine"):
    reservation, turn = dispatch_result
    pending = graph.complete(
        directory,
        token=reservation["token"],
        outcome=outcome,
        evidence=evidence,
        **scope(seat),
        native_turn=turn,
        compact=True,
    )
    assert pending["current"]["phase"] == "awaiting-turn"
    assert graph.reserve(directory, **scope("review"), boundary="overlap") is None
    return graph.end_turn(
        directory,
        token=reservation["token"],
        native_turn=turn,
        lineage=scope(seat)["lineage"],
        epoch=1,
        status="completed",
    )


def test_plan_cas_frozen_active_node_and_editable_future_handoff(directory):
    assert graph.draft(directory)["revision"] is None
    assert graph.cursor(directory)["current"] is None
    assert not list(directory.iterdir())
    initial = graph.apply(directory, plan(), expected_revision=None)
    assert initial["seats"] == ["engine", "review"]
    revision = initial["revision"]
    assert graph.apply(directory, plan(), expected_revision=revision) == initial
    assert graph.reserve(directory, **scope("review"), boundary="foreign-boundary") is None
    work = dispatch(directory, "turn-a")
    attempted = graph.cursor(directory)["current"]
    edited = plan()
    edited["slices"][1]["nodes"][0]["task"] = "Check evidence and report."
    next_revision = graph.apply(directory, edited, expected_revision=revision)["revision"]
    assert next_revision != revision
    assert graph.cursor(directory)["current"] == attempted
    with pytest.raises(graph.GraphConflict, match="revision changed"):
        graph.apply(directory, plan(), expected_revision=revision)
    edited_bad = copy.deepcopy(edited)
    edited_bad["slices"][0]["nodes"][0]["seat"] = "review"
    with pytest.raises(graph.GraphConflict, match="attempted"):
        graph.apply(directory, edited_bad, expected_revision=next_revision)
    reviewed = finish(directory, work, "done", {"checks": ["focused suite"]})
    assert reviewed["current"]["node"]["task"] == "Check evidence and report."
    before = reviewed["current"]["handoff"]
    assert before == {
        "node": "implement",
        "outcome": "done",
        "evidence": {"checks": ["focused suite"]},
    }
    edited["slices"][1]["nodes"][0]["task"] = "Recheck the original result."
    applied = graph.apply(directory, edited, expected_revision=next_revision)
    assert applied["current"]["handoff"] == before
    assert applied["current"]["node"]["task"] == "Recheck the original result."
    assert "history" not in graph.cursor(directory)


def test_explicit_work_iteration_and_separate_cross_slice_review_loop(directory):
    value = plan()
    value["slices"][0]["nodes"][0]["on_repeat"] = {"target": "implement", "limit": 1}
    graph.apply(directory, value, expected_revision=None)
    first = dispatch(directory, "work-1")
    repeated = finish(directory, first, "repeat", "One more independent check.")
    assert repeated["current"]["node"]["id"] == "implement"
    assert repeated["current"]["handoff"]["outcome"] == "repeat"
    second = dispatch(directory, "work-2")
    assert second[0]["token"] != first[0]["token"]
    assert finish(directory, second, "done", "Work complete.")["current"]["seat"] == "review"
    review = dispatch(directory, "review-1", seat="review")
    with pytest.raises(graph.GraphConflict, match="assigned native seat"):
        finish(directory, review, "approve", "Self approval does not qualify.")
    loop = finish(directory, review, "changes", "Update the flagged case.", seat="review")
    assert loop["current"]["slice"] == "build"
    assert loop["current"]["handoff"] == {
        "node": "check",
        "outcome": "changes",
        "evidence": "Update the flagged case.",
    }
    third = dispatch(directory, "work-3")
    with pytest.raises(graph.GraphConflict, match="current graph occurrence"):
        finish(directory, first, "done", "Replay old receipt.")
    assert finish(directory, third, "done", "Flagged case fixed.")["current"]["seat"] == "review"
    second_review = dispatch(directory, "review-2", seat="review")
    held = finish(directory, second_review, "changes", "Still needs revision.", seat="review")
    assert held["blocked"] == "loop-budget-exhausted"
    assert held["paused"] and held["current"]["outcome"] == "changes"
    assert graph.reserve(directory, **scope("review"), boundary="no-replay") is None
    with pytest.raises(graph.GraphConflict, match="Reconcile"):
        graph.resume(directory, evidence="A pause alone cannot reset the budget.")
    override = graph.reconcile(
        directory,
        token=second_review[0]["token"],
        disposition="advance",
        evidence="The operator reconciled the remaining issue independently.",
    )
    assert override["current"]["node"]["id"] == "finish" and override["paused"]
    assert override["current"]["handoff"]["outcome"] == "changes"
    assert [row["kind"] for row in override["history"]].count("review-loop") == 1
    assert [row["kind"] for row in override["history"]].count("work-loop") == 1


def test_work_repeat_budget_survives_reopening(directory):
    value = plan()
    value["slices"][0]["nodes"][0]["on_repeat"] = {"target": "implement", "limit": 1}
    graph.apply(directory, value, expected_revision=None)
    finish(directory, dispatch(directory, "start-1"), "repeat", "One explicit iteration.")
    later = dispatch(directory, "start-2")
    state = finish(directory, later, "repeat", "A second iteration is needed.")
    assert state["blocked"] == "loop-budget-exhausted"
    assert state["current"]["phase"] == "completed"
    assert graph.reserve(directory, **scope(), boundary="no-implicit-iteration") is None


@pytest.mark.parametrize("uncertain", ["reserved", "unknown", "denied"])
def test_delivery_reconciliation_preserves_single_use_and_handoff(directory, uncertain):
    graph.apply(directory, plan(), expected_revision=None)
    original = dispatch(directory, "build-1")
    finish(directory, original, "done", "Ready to review.")
    reserved = graph.reserve(directory, **scope("review"), boundary="review-old")
    if uncertain != "reserved":
        graph.delivery(directory, token=reserved["token"], disposition=uncertain)
    assert graph.reserve(directory, **scope("review"), boundary="review-new") is None
    with pytest.raises(graph.GraphConflict, match="Reconcile"):
        graph.resume(directory, evidence="There is a held prior delivery.")
    with pytest.raises(graph.GraphConflict, match="Reconcile"):
        graph.complete(
            directory,
            token=reserved["token"],
            outcome="approve",
            evidence="Too early.",
            operator=True,
        )
    reconciled = graph.reconcile(
        directory,
        token=reserved["token"],
        disposition="not-delivered",
        evidence="Exact recipient inspection confirmed the original input never arrived.",
    )
    assert reconciled["paused"] and reconciled["current"]["handoff"] == reserved["handoff"]
    assert graph.reserve(directory, **scope("review"), boundary="review-new") is None
    graph.resume(directory, evidence="Allow a fresh boundary after the proven refusal.")
    assert graph.reserve(directory, **scope("review"), boundary="review-old") is None
    retried = dispatch(directory, "review-new", seat="review")
    assert retried[0]["token"] != reserved["token"]
    with pytest.raises(graph.GraphConflict, match="current graph occurrence"):
        graph.delivery(directory, token=reserved["token"], disposition="denied")
    assert (
        finish(directory, retried, "approve", "Verified.", seat="review")["current"]["seat"]
        == "engine"
    )


def test_operator_completion_and_exact_lost_delivery_resolve(directory):
    graph.apply(directory, plan(), expected_revision=None)
    started = graph.reserve(directory, **scope(), boundary="lost-turn")
    assert started["native_turn"] is None
    reconciled = graph.reconcile(
        directory,
        token=started["token"],
        disposition="delivered",
        native_turn="found",
        evidence="Original terminal confirms the input reached turn found.",
    )
    assert reconciled["paused"] and reconciled["current"]["native_turn"] == "found"
    with pytest.raises(graph.GraphConflict, match="delivery turn"):
        graph.complete(
            directory,
            token=started["token"],
            outcome="done",
            evidence="Different turn.",
            native_turn="foreign",
            **scope(),
        )
    graph.complete(
        directory,
        token=started["token"],
        outcome="done",
        evidence="Original work verified.",
        native_turn="found",
        **scope(),
    )
    graph.resume(directory, evidence="Continue after recovering the completed work.")
    graph.end_turn(
        directory,
        token=started["token"],
        native_turn="found",
        lineage=scope()["lineage"],
        epoch=1,
        status="completed",
    )
    review = graph.reserve(directory, seat="review", operator=True)
    graph.delivery(directory, token=review["token"], disposition="delivered")
    graph.complete(
        directory,
        token=review["token"],
        outcome="approve",
        evidence="Operator reviewed results.",
        operator=True,
    )
    close = graph.reserve(directory, seat="engine", operator=True)
    graph.delivery(directory, token=close["token"], disposition="delivered")
    assert graph.complete(
        directory, token=close["token"], outcome="done", evidence="Release staged.", operator=True
    )["complete"]


def test_concurrent_reservation_and_revision_roundtrip(directory):
    value = plan()
    first = graph.apply(directory, value, expected_revision=None)["revision"]
    altered = copy.deepcopy(value)
    altered["slices"][1]["nodes"][0]["task"] = "Changed."
    second = graph.apply(directory, altered, expected_revision=first)["revision"]
    third = graph.apply(directory, value, expected_revision=second)["revision"]
    assert len({first, second, third}) == 3
    fence = Barrier(2)

    def reserve():
        fence.wait(timeout=5)
        return graph.reserve(directory, **scope(), boundary="simultaneous")

    with ThreadPoolExecutor(max_workers=2) as workers:
        left = workers.submit(reserve)
        right = workers.submit(reserve)
        results = [left.result(timeout=6), right.result(timeout=6)]
    assert len([row for row in results if row is not None]) == 1
    with closing(sqlite3.connect(directory / graph.DATABASE)) as db:
        assert db.execute(
            "SELECT count(*) FROM occurrences WHERE token IS NOT NULL"
        ).fetchone() == (1,)


def test_rejects_checkout_gitfile_bare_and_symlink_ancestry(directory, tmp_path):
    checkout = tmp_path / "foreign-checkout"
    bare = tmp_path / "foreign-bare"
    subprocess.run(["git", "init", "-q", checkout], check=True)
    subprocess.run(["git", "init", "-q", "--bare", bare], check=True)
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / ".git").write_text("gitdir: some-location\n", encoding="ascii")
    private = checkout / "nested"
    private.mkdir(mode=0o700)
    (private / "external").symlink_to(directory, target_is_directory=True)
    alias = tmp_path / "alias"
    alias.symlink_to(private, target_is_directory=True)
    for path in (private, bare, linked, alias / "external" / "draft.json"):
        with pytest.raises(graph.GraphError, match="outside Git"):
            graph.require_private_path(path)
    with pytest.raises(graph.GraphError, match="outside Git"):
        graph.apply(private, plan(), expected_revision=None)
    assert not (private / graph.DATABASE).exists()
    assert graph.require_private_path(directory / "draft.json").parent == directory.resolve()


def test_rejects_implicit_or_invalid_loop_edges_before_writing(directory):
    broken = plan()
    review = broken["slices"][1]["nodes"][0]
    review["on_changes"]["target"] = "finish"
    with pytest.raises(graph.GraphError, match="Loop edges"):
        graph.apply(directory, broken, expected_revision=None)
    assert not list(directory.iterdir())
    repeated = plan()
    repeated["slices"][0]["nodes"][0]["on_repeat"] = {"target": "implement", "limit": False}
    with pytest.raises(graph.GraphError, match="Loop edges"):
        graph.apply(directory, repeated, expected_revision=None)


def test_edit_paused_queued_node_preserves_operator_evidence(directory):
    initial = graph.apply(directory, plan(), expected_revision=None)
    graph.pause(directory, evidence="Clarify first task before launch.")
    edited = plan()
    edited["slices"][0]["nodes"][0]["task"] = "Measure and attach the result."
    updated = graph.apply(directory, edited, expected_revision=initial["revision"])
    assert updated["paused"]
    assert updated["current"]["node"]["task"] == "Measure and attach the result."
    assert updated["current"]["occurrence"] != initial["current"]["occurrence"]
    assert any(
        row["kind"] == "paused" and row["occurrence"] == initial["current"]["occurrence"]
        for row in updated["history"]
    )


def test_blocked_work_can_be_edited_reconciled_and_retried(directory):
    initial = graph.apply(directory, plan(), expected_revision=None)
    receipt = dispatch(directory, "first")
    edited = plan()
    edited["slices"][0]["nodes"][0]["task"] = "Run the corrected check."
    graph.apply(directory, edited, expected_revision=initial["revision"])
    assert graph.cursor(directory)["current"]["node"]["task"] == "Implement."
    blocked = finish(directory, receipt, "block", "Fixture was unavailable.")
    original = blocked["current"]["token"]
    state = graph.reconcile(
        directory, token=original, disposition="retry", evidence="Fixture restored."
    )
    assert state["paused"] and state["current"]["node"]["task"] == "Run the corrected check."
    assert state["current"]["handoff"]["operator_decision"]["disposition"] == "retry"


def test_interrupted_native_decision_holds_until_operator_checks_evidence(directory):
    graph.apply(directory, plan(), expected_revision=None)
    receipt, turn = dispatch(directory, "first")
    graph.complete(
        directory,
        token=receipt["token"],
        native_turn=turn,
        **scope(),
        outcome="done",
        evidence="Checks passed.",
    )
    interrupted = graph.end_turn(
        directory,
        token=receipt["token"],
        native_turn=turn,
        lineage=scope()["lineage"],
        epoch=1,
        status="interrupted",
    )
    assert interrupted["blocked"] == "native-turn-interrupted"
    assert graph.reserve(directory, **scope("review"), boundary="other") is None
    confirmed = graph.complete(
        directory,
        token=receipt["token"],
        operator=True,
        outcome="done",
        evidence="Operator confirmed the results after interruption.",
    )
    assert confirmed["paused"] and confirmed["current"]["seat"] == "review"
