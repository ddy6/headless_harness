import hashlib
import json
from pathlib import Path
from subprocess import run
from sys import executable

import pytest

from . import marker_job
from .evidence import EvidenceError, evaluate, example_trace, public_summary


def event(trace, name):
    return next(item for item in trace["events"] if item["event"] == name)


def duplicate(trace, name):
    original = event(trace, name)
    trace["events"].insert(trace["events"].index(original) + 1, dict(original))


@pytest.mark.parametrize("git_format", ["sha1", "sha256"])
@pytest.mark.parametrize(
    ("scenario", "case", "expected"),
    [
        ("peer", "happy", "in-turn-exchange"),
        ("peer", "later-turn", "later-turn-pickup"),
        ("wake", "happy", "exact-parent-return"),
        ("wake", "busy-race", "busy-race"),
        ("wake", "queue-only", "queue-only"),
        ("wake", "unknown", "unknown-return"),
        ("wake", "stale", "status-stale"),
        ("wake", "manual", "manual-return"),
    ],
)
def test_synthetic_cases_are_separate_from_witnessed_evidence(git_format, scenario, case, expected):
    trace = example_trace(scenario, git_format, case)
    result = evaluate(trace)
    assert result["outcome"] == expected
    assert result["source"] == "synthetic"
    assert result["git_revision"] == {
        "algorithm": git_format,
        "commit": trace["host"]["git_commit"],
    }
    assert result["review"] == "fixture-only"
    assert result["primary_pattern_complete"] == (case == "happy")


def test_witnessed_shape_requires_an_observer_and_evidence_reference():
    trace = example_trace("peer", "sha256")
    trace["source"] = "witnessed"
    with pytest.raises(EvidenceError, match="witness"):
        evaluate(trace)
    trace["witness"] = {"observer": "fixture-test-observer", "evidence_ref": "fixture-test-ref"}
    result = evaluate(trace)
    assert result["primary_pattern_complete"]
    assert result["review"] == "operator-review-required"
    assert result["submitted_witness"] == trace["witness"]
    assert "eligible_for_native_review" not in result
    assert result["original_turn_ids"] == {"A": "turn-A1", "B": "turn-B1"}
    assert result["request_pickup_ms"] == result["reply_pickup_ms"] == 10


@pytest.mark.parametrize(
    ("name", "field", "value", "reason"),
    [
        ("request_claimed", "root_id", "root-other", "wrong root"),
        ("request_claimed", "epoch", 2, "stale epoch"),
        ("request_claimed", "turn_id", "unobserved-turn", "outside its claimed active turn"),
        ("reply_published", "request_id", "wrong-request", "correlation mismatch"),
        ("reply_published", "writer_id", "unrelated-writer", "competing writer"),
        ("reply_claimed", "message_id", "request", "wrong message"),
    ],
)
def test_peer_rejects_identity_and_correlation_conflicts(name, field, value, reason):
    trace = example_trace("peer", "sha1")
    event(trace, name)[field] = value
    with pytest.raises(EvidenceError, match=reason):
        evaluate(trace)


def test_peer_does_not_pass_without_progress_or_with_operator_relay():
    trace = example_trace("peer", "sha1")
    progress = event(trace, "progress")
    progress["event"] = "operator_relay"
    assert evaluate(trace)["outcome"] == "relayed-or-woken"
    trace["events"].remove(progress)
    assert evaluate(trace)["outcome"] == "progress-unobserved"


@pytest.mark.parametrize("before_reply", [True, False])
def test_progress_timing_uses_event_order_within_same_timestamp(before_reply):
    trace = example_trace("peer", "sha1")
    progress = event(trace, "progress")
    reply = event(trace, "reply_published")
    trace["events"].remove(progress)
    progress["at_ms"] = reply["at_ms"]
    trace["events"].insert(trace["events"].index(reply) + int(not before_reply), progress)

    result = evaluate(trace)
    assert result["outcome"] == "in-turn-exchange"
    assert result["progress_before_reply_publication"] is before_reply


def test_progress_before_later_reply_requires_overlapping_turns():
    trace = example_trace("peer", "sha256", "later-turn")
    progress = event(trace, "progress")
    review_end = event(trace, "turn_ended")
    trace["events"].remove(progress)
    progress["at_ms"] = review_end["at_ms"]
    trace["events"].insert(trace["events"].index(review_end) + 1, progress)

    result = evaluate(trace)
    assert result["outcome"] == "later-turn-pickup"
    assert not result["progress_before_reply_publication"]


def test_peer_limits_notices_and_holds_policy_denials():
    trace = example_trace("peer", "sha1")
    notice = {
        "event": "notice_attempted",
        "seat": "A",
        "root_id": "root-A",
        "epoch": 1,
        "target_root_id": "root-B",
        "target_epoch": 1,
        "at_ms": 11,
        "message_id": "request",
    }
    receipt = {
        **notice,
        "at_ms": 12,
        "event": "notice_receipt",
        "receipt_id": "r1",
        "outcome": "unknown",
    }
    trace["events"][3:3] = [notice, receipt]
    assert evaluate(trace)["notice_attempts"] == 1
    receipt["outcome"] = "denied"
    with pytest.raises(EvidenceError, match="policy-denied"):
        evaluate(trace)
    receipt["outcome"] = "unknown"
    duplicate(trace, "notice_attempted")
    with pytest.raises(EvidenceError, match="duplicate notice attempt"):
        evaluate(trace)


def test_peer_rejects_double_claim_and_preserves_partial_observation():
    trace = example_trace("peer", "sha256")
    trace["events"] = trace["events"][:5]
    result = evaluate(trace)
    assert result["outcome"] == "incomplete"
    assert "progress_before_reply_publication" not in result
    duplicate(trace, "request_claimed")
    with pytest.raises(EvidenceError, match="duplicate request_claimed"):
        evaluate(trace)


@pytest.mark.parametrize(
    ("name", "field", "value", "reason"),
    [
        ("status_checked", "at_ms", 89999, "outside due window"),
        ("status_checked", "timeout_ms", 1, "zero-time"),
        ("status_checked", "boot_id", "rebooted", "boot identity"),
        ("wake_attempted", "child_id", "unbound-child", "wrong child"),
        ("wake_attempted", "writer_guard", False, "writer protection"),
        ("wake_attempted", "cycle_id", "another-cycle", "cycle mismatch"),
        ("job_inspected", "job_id", "other-job", "wrong job"),
        ("job_inspected", "operation_index", 2, "must be first"),
    ],
)
def test_wake_rejects_ineligible_or_mismatched_operations(name, field, value, reason):
    trace = example_trace("wake", "sha256")
    event(trace, name)[field] = value
    with pytest.raises(EvidenceError, match=reason):
        evaluate(trace)


@pytest.mark.parametrize("case", ["unknown", "busy-race", "queue-only"])
def test_wake_rejects_a_second_push_regardless_of_receipt(case):
    trace = example_trace("wake", "sha1", case)
    duplicate(trace, "wake_attempted")
    with pytest.raises(EvidenceError, match="duplicate wake_attempted"):
        evaluate(trace)


def test_wake_rejects_wrong_native_parent_and_refresh_before_push():
    trace = example_trace("wake", "sha256")
    trace["bindings"]["A"]["child_parent_id"] = "another-root"
    with pytest.raises(EvidenceError, match="another parent"):
        evaluate(trace)
    trace["bindings"]["A"]["child_parent_id"] = "root-A"
    changed = event(example_trace("wake", "sha256", "stale"), "generation_changed")
    trace["events"].insert(4, changed)
    with pytest.raises(EvidenceError, match="superseded generation"):
        evaluate(trace)


def test_wake_receipt_cannot_stand_in_for_turn_or_job_inspection():
    trace = example_trace("wake", "sha256")
    trace["events"] = trace["events"][:7]
    result = evaluate(trace)
    assert result["receipt"] == "delivered"
    assert not result["turn_started"]
    assert not result["job_inspected"]
    assert result["outcome"] == "incomplete"


@pytest.mark.parametrize(
    ("inspection_result", "expected"),
    [
        (None, "automatic-result-unverified"),
        ("unverified", "automatic-result-unverified"),
        ("failed", "automatic-inspection-failed"),
    ],
)
def test_automatic_first_inspection_requires_a_recovered_result_for_primary_success(
    inspection_result, expected
):
    trace = example_trace("wake", "sha256")
    inspection = event(trace, "job_inspected")
    if inspection_result is None:
        del inspection["result"]
    else:
        inspection["result"] = inspection_result
    audit = evaluate(trace)
    summary = public_summary(audit)
    assert summary["outcome"] == expected
    assert summary["receipt"] == "delivered"
    assert summary["turn_started"] and summary["job_inspected"]
    assert summary["job_inspection_result"] == (inspection_result or "unverified")
    assert not summary["primary_pattern_complete"]
    assert not summary["manual_inspection_observed"]


def test_default_wake_demo_records_recovery_and_wait_closure(tmp_path):
    checker = Path(__file__).with_name("evidence.py")
    generated = run(
        [executable, checker, "demo", "wake"], capture_output=True, text=True, check=True
    )
    trace = json.loads(generated.stdout)
    assert event(trace, "job_inspected")["result"] == "recovered"
    path = tmp_path / "wake.json"
    path.write_text(generated.stdout, encoding="utf-8")
    observed = run([executable, checker, "check", path], capture_output=True, text=True, check=True)
    summary = json.loads(observed.stdout)
    assert summary["outcome"] == "exact-parent-return"
    assert summary["primary_pattern_complete"]
    assert summary["job_inspection_result"] == "recovered"

    trace["events"].remove(event(trace, "wait_closed"))
    incomplete = evaluate(trace)
    assert incomplete["outcome"] == "incomplete"
    assert incomplete["job_inspection_result"] == "recovered"
    assert not incomplete["primary_pattern_complete"]


@pytest.mark.parametrize("turn_late", [False, True])
def test_timely_push_with_late_return_stays_reconcilable(turn_late):
    trace = example_trace("wake", "sha256")
    trace["source"] = "witnessed"
    trace["witness"] = {"observer": "submitted-reviewer", "evidence_ref": "private-observation"}
    expiry = event(trace, "wait_assigned")["expires_ms"]
    returned = next(entry for entry in trace["events"] if entry.get("cause") == "wake")
    if turn_late:
        returned["at_ms"] = expiry
    event(trace, "job_inspected")["at_ms"] = expiry + 1
    event(trace, "wait_closed")["at_ms"] = expiry + 2

    result = evaluate(trace)
    assert result["outcome"] == "late-return"
    assert result["turn_started_late"] is turn_late
    assert result["job_inspected_late"]
    assert result["job_inspected"]
    assert result["push_attempts"] == 1
    assert not result["primary_pattern_complete"]
    assert result["review"] == "operator-review-required"


def test_wake_rejects_push_accepted_after_human_turn_starts():
    trace = example_trace("wake", "sha1", "busy-race")
    event(trace, "wake_receipt")["outcome"] = "delivered"
    with pytest.raises(EvidenceError, match="competing writer"):
        evaluate(trace)


def test_wake_needs_owned_inspection_as_first_reentry_operation():
    trace = example_trace("wake", "sha256")
    inspection = event(trace, "job_inspected")
    trace["events"].insert(trace["events"].index(inspection), {**inspection, "event": "operation"})
    with pytest.raises(EvidenceError, match="followed another operation"):
        evaluate(trace)
    del trace["events"][-3:-1]
    with pytest.raises(EvidenceError, match="closed before owned inspection"):
        evaluate(trace)


@pytest.mark.parametrize("result", [None, "failed", "recovered"])
def test_manual_first_inspection_and_result_are_separate(result):
    trace = example_trace("wake", "sha256", "manual")
    inspection = event(trace, "job_inspected")
    if result is None:
        del inspection["result"]
    else:
        inspection["result"] = result
    audit = evaluate(trace)
    assert audit["outcome"] == "manual-return"
    assert audit["manual_inspection_observed"]
    assert audit["job_inspected"]
    assert audit["job_inspection_result"] == (result or "unverified")
    assert not audit["turn_started"]
    assert not audit["primary_pattern_complete"]


def test_manual_inspection_requires_known_operator_cause_for_qualification():
    trace = example_trace("wake", "sha256", "manual")
    operator_turn = next(entry for entry in trace["events"] if entry.get("cause") == "operator")
    del operator_turn["cause"]
    result = evaluate(trace)
    assert result["outcome"] == "incomplete"
    assert result["job_inspected"]
    assert not result["manual_inspection_observed"]


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("root_id", "different-root", "wrong root"),
        ("epoch", 2, "stale epoch"),
        ("writer_id", "different-writer", "competing writer"),
    ],
)
def test_manual_operator_turn_matches_original_binding(field, value, reason):
    trace = example_trace("wake", "sha256", "manual")
    operator_turn = next(entry for entry in trace["events"] if entry.get("cause") == "operator")
    operator_turn[field] = value
    with pytest.raises(EvidenceError, match=reason):
        evaluate(trace)


def test_manual_inspection_rejects_prior_operation_or_superseded_parent():
    trace = example_trace("wake", "sha256", "manual")
    inspection = event(trace, "job_inspected")
    prior = {**inspection, "event": "operation"}
    trace["events"].insert(trace["events"].index(inspection), prior)
    with pytest.raises(EvidenceError, match="followed another operation"):
        evaluate(trace)
    trace["events"].remove(prior)

    changed = event(example_trace("wake", "sha256", "stale"), "generation_changed")
    trace["events"].insert(4, changed)
    with pytest.raises(EvidenceError, match="superseded parent generation"):
        evaluate(trace)


@pytest.mark.parametrize(
    ("receipt", "expected"),
    [
        ("busy", "busy-race"),
        ("queued", "queue-only"),
        ("denied", "denied"),
        ("rejected", "rejected"),
        ("unknown", "unknown-return"),
        (None, "unknown-return"),
        ("delivered", "delivered-without-wake"),
    ],
)
def test_manual_recovery_preserves_prior_automatic_disposition(receipt, expected):
    trace = example_trace("wake", "sha256", "busy-race" if receipt == "busy" else "queue-only")
    attempt_receipt = event(trace, "wake_receipt")
    if receipt is None:
        trace["events"].remove(attempt_receipt)
    else:
        attempt_receipt["outcome"] = receipt
    manual_events = example_trace("wake", "sha256", "manual")["events"][4:]
    if receipt == "busy":
        manual_events = manual_events[1:]
        manual_events[0]["turn_id"] = "turn-A-human"
    manual_events[-2]["at_ms"] = 110001
    manual_events[-1]["at_ms"] = 110002
    trace["events"].extend(manual_events)

    audit = evaluate(trace)
    assert audit["outcome"] == expected
    assert audit["receipt_id"] == ("transport-1" if receipt else None)
    assert audit["manual_inspection_observed"]
    assert audit["job_inspected_late"]
    report = public_summary(audit)
    assert report["receipt"] == receipt
    assert report["push_attempts"] == 1
    assert report["manual_inspection_observed"]
    assert report["job_inspection_result"] == "recovered"
    assert "transport-1" not in json.dumps(report)


def test_manual_inspection_after_automatic_turn_keeps_incomplete_automatic_outcome():
    trace = example_trace("wake", "sha256")
    automatic_start = next(entry for entry in trace["events"] if entry.get("cause") == "wake")
    trace["events"] = trace["events"][: trace["events"].index(automatic_start) + 1]
    trace["events"].append({**automatic_start, "event": "turn_ended", "at_ms": 90005})
    manual_events = example_trace("wake", "sha256", "manual")["events"][4:]
    for entry in manual_events:
        entry["at_ms"] += 2
        if "turn_id" in entry:
            entry["turn_id"] = "turn-A-human"
    trace["events"].extend(manual_events)

    audit = evaluate(trace)
    assert audit["outcome"] == "wake-without-inspection"
    assert audit["turn_started"]
    assert audit["manual_inspection_observed"]
    assert audit["receipt"] == "delivered"
    assert not audit["primary_pattern_complete"]


def test_offline_cli_round_trip(tmp_path):
    checker = Path(__file__).with_name("evidence.py")
    generated = run(
        [executable, checker, "demo", "peer", "--git-format", "sha1"],
        capture_output=True,
        text=True,
        check=True,
    )
    path = tmp_path / "trace.json"
    path.write_text(generated.stdout, encoding="utf-8")
    observed = run([executable, checker, "check", path], capture_output=True, text=True, check=True)
    assert json.loads(observed.stdout)["outcome"] == "in-turn-exchange"
    path.write_text("{", encoding="utf-8")
    rejected = run(
        [executable, checker, "check", path], capture_output=True, text=True, check=False
    )
    assert rejected.returncode == 2
    assert "error" in json.loads(rejected.stdout)


def test_cli_separates_public_summary_and_private_audit(tmp_path):
    checker = Path(__file__).with_name("evidence.py")
    path = tmp_path / "local-private-input-path.json"
    trace = example_trace("peer", "sha256")
    trace["source"] = "witnessed"
    trace["witness"] = {
        "observer": "operator-private-name",
        "evidence_ref": "/private/operator-evidence.json",
    }
    trace["host"]["os"] = "arbitrary-private-host-string"
    trace["intent_id"] = "private-intent"
    raw = json.dumps(trace).encode() + b"\n"
    path.write_bytes(raw)
    public = run([executable, checker, "check", path], capture_output=True, text=True, check=True)
    summary = json.loads(public.stdout)
    for value in (
        str(path),
        trace["witness"]["observer"],
        trace["witness"]["evidence_ref"],
        trace["host"]["os"],
        trace["host"]["git_commit"],
        trace["intent_id"],
        "root-A",
        "turn-A1",
        "writer-A",
    ):
        assert value not in public.stdout
    assert summary["input_sha256"] == hashlib.sha256(raw).hexdigest()
    assert summary["git_object_format"] == "sha256"
    assert summary["primary_pattern_complete"]
    assert summary["progress_before_reply_publication"]
    assert summary["review"] == "operator-review-required"
    assert "eligible_for_native_review" not in summary

    private = run(
        [executable, checker, "check", path, "--private-audit"],
        capture_output=True,
        text=True,
        check=True,
    )
    audit = json.loads(private.stdout)
    assert audit["input_sha256"] == summary["input_sha256"]
    assert audit["submitted_witness"] == trace["witness"]
    assert audit["bindings"] == trace["bindings"]
    assert audit["host"] == trace["host"]


def test_default_cli_errors_do_not_repeat_input_values_or_paths(tmp_path):
    checker = Path(__file__).with_name("evidence.py")
    path = tmp_path / "missing-private-input-path.json"
    command = [executable, checker, "check", path]
    missing = run(command, capture_output=True, text=True, check=False)
    assert missing.returncode == 2
    assert str(path) not in missing.stdout + missing.stderr
    assert json.loads(missing.stdout)["error"] == "unreadable-input"

    trace = example_trace("peer", "sha256")
    event(trace, "progress")["event"] = "arbitrary-private-event-name"
    raw = json.dumps(trace).encode()
    path.write_bytes(raw)
    malformed = run(command, capture_output=True, text=True, check=False)
    assert malformed.returncode == 2
    assert "arbitrary-private-event-name" not in malformed.stdout + malformed.stderr
    assert json.loads(malformed.stdout)["input_sha256"] == hashlib.sha256(raw).hexdigest()


def test_marker_waits_once_and_never_overwrites(tmp_path, monkeypatch):
    delays = []
    monkeypatch.setattr(marker_job, "sleep", delays.append)
    path = tmp_path / "marker.json"
    marker_job.write_marker(path, "job-1", 90)
    with pytest.raises(FileExistsError):
        marker_job.write_marker(path, "job-2", 90)
    assert delays == [90]
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "schema": 1,
        "job_id": "job-1",
        "result": "finished",
    }
