import pytest

from .evidence import EvidenceError, evaluate, example_trace


def test_interrupted_wait_requires_a_recorded_due_check_before_any_push():
    trace = example_trace("wake", "sha256")
    attempt = next(event for event in trace["events"] if event["event"] == "wake_attempted")
    ended = next(event for event in trace["events"] if event["event"] == "turn_ended")
    trace["events"] = trace["events"][: trace["events"].index(ended) + 1]

    report = evaluate(trace)
    assert report["outcome"] == "incomplete"
    assert report["push_attempts"] == 0
    assert not report["primary_pattern_complete"]

    trace["events"].append(attempt)
    with pytest.raises(EvidenceError, match="push requires its prior idle check"):
        evaluate(trace)


def test_interruption_after_a_due_check_cannot_extend_the_original_expiry():
    trace = example_trace("wake", "sha256")
    assigned = next(event for event in trace["events"] if event["event"] == "wait_assigned")
    attempt = next(event for event in trace["events"] if event["event"] == "wake_attempted")
    trace["events"] = trace["events"][: trace["events"].index(attempt)]
    assert evaluate(trace)["push_attempts"] == 0

    trace["events"].append({**attempt, "at_ms": assigned["expires_ms"]})
    with pytest.raises(EvidenceError, match="push after WAIT expiry"):
        evaluate(trace)


@pytest.mark.parametrize("refresh_before_inspection", [True, False])
def test_manual_inspection_is_fenced_at_the_action_not_only_at_turn_start(
    refresh_before_inspection,
):
    trace = example_trace("wake", "sha256", "manual")
    inspection = next(event for event in trace["events"] if event["event"] == "job_inspected")
    changed = next(
        event
        for event in example_trace("wake", "sha256", "stale")["events"]
        if event["event"] == "generation_changed"
    )
    trace["events"] = trace["events"][: trace["events"].index(inspection) + 1]
    offset = 0 if refresh_before_inspection else 1
    trace["events"].insert(
        trace["events"].index(inspection) + offset, {**changed, "at_ms": inspection["at_ms"]}
    )

    if refresh_before_inspection:
        with pytest.raises(EvidenceError, match="superseded parent generation"):
            evaluate(trace)
    else:
        report = evaluate(trace)
        assert report["outcome"] == "manual-return"
        assert report["manual_inspection_observed"]
        assert report["job_inspection_result"] == "recovered"
