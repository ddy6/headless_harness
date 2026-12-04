"""Validate redacted terminal experiment traces without contacting Codex."""

import argparse
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

Record = dict[str, Any]
RECEIPTS = {"delivered", "queued", "busy", "denied", "rejected", "unknown"}
HOST_FIELDS = (
    "os",
    "cli_build",
    "topology",
    "adapter",
    "schema_digest",
    "actor_attestation",
    "policy",
    "git_commit",
)
PEER_STEPS = {
    "request_published": "A",
    "request_claimed": "B",
    "decision": "B",
    "reply_published": "B",
    "reply_claimed": "A",
}
WAKE_EVENTS = {
    "job_running",
    "wait_assigned",
    "status_checked",
    "wake_attempted",
    "wake_receipt",
    "job_inspected",
    "wait_closed",
    "operation",
    "generation_changed",
}


class EvidenceError(ValueError):
    """The record is malformed or its observations conflict."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise EvidenceError(message)


def record(value: object, label: str) -> Record:
    if not isinstance(value, dict):
        raise EvidenceError(f"{label} must be an object")
    return value


def text(data: Record, key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise EvidenceError(f"{key} must be a nonempty string without surrounding whitespace")
    return value


def number(data: Record, key: str, minimum: int = 0) -> int:
    value = data.get(key)
    if type(value) is not int or value < minimum:
        raise EvidenceError(f"{key} must be an integer of at least {minimum}")
    return value


@dataclass(frozen=True)
class Event:
    index: int
    at_ms: int
    kind: str
    seat: str
    data: Record


class Trace:
    def __init__(self, value: object):
        data = record(value, "trace")
        require(number(data, "schema") == 1, "unsupported trace schema")
        self.scenario = text(data, "scenario")
        require(self.scenario in {"peer", "wake"}, "scenario must be peer or wake")
        self.source = text(data, "source")
        require(self.source in {"synthetic", "witnessed"}, "source must be synthetic or witnessed")
        self.intent = text(data, "intent_id")
        self.witness = None
        if self.source == "witnessed":
            witness = record(data.get("witness"), "witness")
            self.witness = {key: text(witness, key) for key in ("observer", "evidence_ref")}
        else:
            require("witness" not in data, "synthetic trace must omit witness")

        self.host = record(data.get("host"), "host")
        for key in HOST_FIELDS:
            text(self.host, key)
        require(
            text(self.host, "git_format") in {"sha1", "sha256"}, "unsupported Git object format"
        )

        self.bindings = record(data.get("bindings"), "bindings")
        seats = {"A", "B"} if self.scenario == "peer" else {"A"}
        require(
            set(self.bindings) == seats, f"{self.scenario} requires bindings for {sorted(seats)}"
        )
        for seat, value in self.bindings.items():
            binding = record(value, f"binding {seat}")
            number(binding, "epoch", 1)
            for key in ("root_id", "lineage_id", "writer_id"):
                text(binding, key)
        for key in ("root_id", "lineage_id", "writer_id"):
            require(
                len({binding[key] for binding in self.bindings.values()}) == len(seats),
                f"seat bindings must have distinct {key} values",
            )
        if self.scenario == "wake":
            parent = self.bindings["A"]
            require(
                text(parent, "child_id") != parent["root_id"],
                "WAIT child must be distinct from parent",
            )
            require(
                text(parent, "child_parent_id") == parent["root_id"],
                "WAIT child belongs to another parent",
            )

        self.events = self._parse_events(data.get("events"))

    def _parse_events(self, value: object) -> list[Event]:
        if not isinstance(value, list):
            raise EvidenceError("events must be an array")
        events: list[Event] = []
        for index, entry in enumerate(value):
            data = record(entry, f"event {index}")
            event = Event(
                index, number(data, "at_ms"), text(data, "event"), text(data, "seat"), data
            )
            binding = self.bindings.get(event.seat)
            if binding is None:
                raise EvidenceError(f"event {index} has an unknown seat")
            require(
                text(data, "root_id") == binding["root_id"], f"event {index} has the wrong root"
            )
            require(
                number(data, "epoch", 1) == binding["epoch"], f"event {index} has a stale epoch"
            )
            if "writer_id" in data:
                require(
                    text(data, "writer_id") == binding["writer_id"],
                    f"event {index} has a competing writer",
                )
            require(not events or events[-1].at_ms <= event.at_ms, "event time moved backward")
            events.append(event)
        return events

    def named(self, kind: str) -> list[Event]:
        return [event for event in self.events if event.kind == kind]

    def single(self, kind: str) -> Event | None:
        matches = self.named(kind)
        require(len(matches) <= 1, f"duplicate {kind}")
        return matches[0] if matches else None

    def active_turns(self, work_events: set[str], other_events: set[str]) -> dict[int, str | None]:
        """Return the recorded turn for each seat just before that event."""
        active: dict[str, str] = {}
        started: set[str] = set()
        before = {}
        for event in self.events:
            current = active.get(event.seat)
            before[event.index] = current
            if event.kind == "turn_started":
                turn = text(event.data, "turn_id")
                text(event.data, "writer_id")
                require(current is None and turn not in started, "overlapping or reused turn ID")
                active[event.seat] = turn
                started.add(turn)
            elif event.kind == "turn_ended" or event.kind in work_events:
                require(
                    current == text(event.data, "turn_id"),
                    f"{event.kind} is outside its claimed active turn",
                )
                if event.kind == "turn_ended":
                    del active[event.seat]
            else:
                require(event.kind in other_events, f"unrecognized event {event.kind}")
        return before


def validate_notices(trace: Trace, publications: dict[str, Event]) -> dict[str, Record]:
    attempts: dict[str, Record] = {}
    for event in trace.events:
        if event.kind not in {"notice_attempted", "notice_receipt"}:
            continue
        message = text(event.data, "message_id")
        published = publications.get(message)
        if published is None:
            raise EvidenceError("notice refers to an unpublished message")
        require(published.index < event.index, "notice preceded publication")
        require(published.seat == event.seat, "notice actor differs from publisher")
        target = trace.bindings[published.data["recipient"]]
        require(
            text(event.data, "target_root_id") == target["root_id"], "notice targets wrong root"
        )
        require(
            number(event.data, "target_epoch", 1) == target["epoch"], "notice targets stale epoch"
        )
        if event.kind == "notice_attempted":
            require(message not in attempts, "duplicate notice attempt")
            attempts[message] = {"receipt_id": None, "outcome": None}
        else:
            require(
                message in attempts and attempts[message]["receipt_id"] is None,
                "orphan or duplicate notice receipt",
            )
            outcome = text(event.data, "outcome")
            require(outcome in RECEIPTS, "unsupported notice receipt")
            attempts[message] = {"receipt_id": text(event.data, "receipt_id"), "outcome": outcome}
            if outcome == "denied":
                claims = trace.named("request_claimed") + trace.named("reply_claimed")
                require(
                    not any(claim.data["message_id"] == message for claim in claims),
                    "policy-denied mail was claimed",
                )
    return attempts


def evaluate_peer(trace: Trace) -> Record:
    before = trace.active_turns(
        set(PEER_STEPS) | {"progress"}, {"notice_attempted", "notice_receipt", "operator_relay"}
    )
    steps = {kind: trace.single(kind) for kind in PEER_STEPS}
    present = [event for event in steps.values() if event is not None]
    require(
        list(steps)[: len(present)] == [event.kind for event in present],
        "peer milestones are missing",
    )
    require(
        [event.index for event in present] == sorted(event.index for event in present),
        "peer milestones are out of order",
    )

    publications = {}
    request_id = None
    reply_id = None
    for event in present:
        require(event.seat == PEER_STEPS[event.kind], f"wrong seat for {event.kind}")
        if event.kind == "request_published":
            request_id = text(event.data, "message_id")
            require(text(event.data, "recipient") == "B", "request targets wrong seat")
            publications[request_id] = event
        elif event.kind == "reply_published":
            reply_id = text(event.data, "message_id")
            require(reply_id != request_id, "reply must have its own message ID")
            require(text(event.data, "request_id") == request_id, "reply correlation mismatch")
            require(text(event.data, "recipient") == "A", "reply targets wrong seat")
            publications[reply_id] = event
        else:
            expected = reply_id if event.kind == "reply_claimed" else request_id
            require(text(event.data, "message_id") == expected, f"wrong message for {event.kind}")

    attempts = validate_notices(trace, publications)
    notices = {"notice_attempts": len(attempts), "notice_receipts": attempts}
    reply_claim = steps["reply_claimed"]
    if reply_claim is None:
        return {"outcome": "incomplete", **notices}

    request = publications[request_id]
    reply = publications[reply_id]
    request_claim = steps["request_claimed"]
    require(request_claim is not None, "missing request claim")
    starts = trace.named("turn_started")
    start_a = next(event for event in starts if event.seat == "A")
    start_b = next(event for event in starts if event.seat == "B")
    original = {event.seat: event.data["turn_id"] for event in (start_a, start_b)}
    progress = [
        event
        for event in trace.named("progress")
        if event.seat == "A"
        and request.index < event.index < reply_claim.index
        and before[event.index] == original["A"]
    ]
    reply_turn_start = next(
        event.index for event in starts if event.data["turn_id"] == before[reply.index]
    )
    same_turns = all(before[event.index] == original[event.seat] for event in present)
    both_busy = max(start_a.index, start_b.index) < request.index and not any(
        event.kind == "turn_ended" and event.index < request.index for event in trace.events
    )
    uninterrupted = not any(request.index < event.index < reply_claim.index for event in starts)
    if trace.named("operator_relay") or any(event.data.get("cause") == "wake" for event in starts):
        outcome = "relayed-or-woken"
    elif not same_turns or not uninterrupted or not both_busy:
        outcome = "later-turn-pickup"
    elif not progress:
        outcome = "progress-unobserved"
    else:
        outcome = "in-turn-exchange"
    return {
        "outcome": outcome,
        **notices,
        "request_id": request_id,
        "reply_id": reply_id,
        "original_turn_ids": original,
        "request_pickup_ms": request_claim.at_ms - request.at_ms,
        "reply_pickup_ms": reply_claim.at_ms - reply.at_ms,
        "progress_before_reply_publication": any(
            reply_turn_start < event.index < reply.index for event in progress
        ),
    }


def evaluate_wake(trace: Trace) -> Record:
    work = {"job_running", "wait_assigned", "job_inspected", "operation"}
    before = trace.active_turns(work, WAKE_EVENTS - work)
    running = trace.single("job_running")
    assigned = trace.single("wait_assigned")
    checked = trace.single("status_checked")
    attempted = trace.single("wake_attempted")
    receipt = trace.single("wake_receipt")
    inspected = trace.single("job_inspected")
    closed = trace.single("wait_closed")
    changed = trace.single("generation_changed")
    if assigned is None:
        require(
            not any((checked, attempted, receipt, inspected, closed)), "return event without WAIT"
        )
        return {"outcome": "incomplete", "push_attempts": 0}

    job = text(assigned.data, "job_id")
    cycle = text(assigned.data, "cycle_id")
    child = text(assigned.data, "child_id")
    deadline = number(assigned.data, "deadline_ms")
    expiry = number(assigned.data, "expires_ms")
    clock = text(assigned.data, "clock")
    boot = text(assigned.data, "boot_id")
    require(
        child == trace.bindings["A"]["child_id"], "WAIT assigned outside the recorded child binding"
    )
    require(number(assigned.data, "allowance") == 1, "WAIT allowance must be one")
    require(assigned.at_ms <= deadline < expiry, "invalid WAIT deadline or expiry")
    require(
        running is not None
        and running.index < assigned.index
        and running.data.get("job_id") == job,
        "WAIT must own the previously running job",
    )
    require(
        before[running.index] == before[assigned.index], "WAIT must be assigned in the owning turn"
    )

    ends = [
        event
        for event in trace.named("turn_ended")
        if event.data["turn_id"] == before[assigned.index]
    ]
    parent_end = ends[0] if ends else None
    require(
        not any(
            event.kind == "operation"
            and assigned.index < event.index
            and before[event.index] == before[assigned.index]
            for event in trace.events
        ),
        "owning turn performed another operation after WAIT assignment",
    )
    for event in (checked, attempted, receipt, inspected, closed):
        if event is None:
            continue
        require(
            parent_end is not None and parent_end.index < event.index, "return before parent ended"
        )
        require(text(event.data, "cycle_id") == cycle, "WAIT cycle mismatch")
    for event in (checked, attempted, receipt):
        if event is not None:
            require(text(event.data, "child_id") == child, "return by wrong child")

    if changed is not None:
        require(assigned.index < changed.index, "generation change preceded WAIT assignment")
        require(
            number(changed.data, "new_epoch", 1) > assigned.data["epoch"], "invalid successor epoch"
        )
        require(
            text(changed.data, "new_root_id") != assigned.data["root_id"], "successor root reused"
        )
    if checked is not None:
        require(deadline <= checked.at_ms < expiry, "status check outside due window")
        require(text(checked.data, "clock") == clock, "status check used a different clock")
        require(
            text(checked.data, "boot_id") == boot, "status check used a different boot identity"
        )
        require(number(checked.data, "timeout_ms") == 0, "status check must be zero-time")
        status = text(checked.data, "outcome")
        require(status in {"idle", "busy", "stale", "unknown"}, "unsupported status outcome")
        require(
            status != "idle" or before[checked.index] is None, "idle check contradicts active turn"
        )
    else:
        status = None
    if attempted is not None:
        require(
            checked is not None and status == "idle" and checked.index < attempted.index,
            "push requires its prior idle check",
        )
        require(attempted.at_ms < expiry, "push after WAIT expiry")
        require(changed is None or changed.index > attempted.index, "push to superseded generation")
        require(
            attempted.data.get("writer_guard") is True, "push needs host-side writer protection"
        )
    if receipt is not None:
        require(
            attempted is not None and attempted.index < receipt.index,
            "receipt without a prior push",
        )
        receipt_outcome = text(receipt.data, "outcome")
        require(receipt_outcome in RECEIPTS, "unsupported wake receipt")
        text(receipt.data, "receipt_id")
        if before[attempted.index] is not None:
            require(
                receipt_outcome in {"busy", "denied", "rejected", "unknown"},
                "push accepted over a competing writer",
            )
    else:
        receipt_outcome = None

    starts = trace.named("turn_started")
    returns = [event for event in starts if event.data.get("cause") == "wake"]
    require(len(returns) <= 1, "multiple wake-started turns")
    returned = returns[0] if returns else None
    if returned is not None:
        require(
            attempted is not None and attempted.index < returned.index, "turn started before push"
        )
        require(text(returned.data, "cycle_id") == cycle, "wake-started turn has the wrong cycle")
        require(
            changed is None or returned.index < changed.index,
            "wake reached a superseded generation",
        )
        require(
            before[attempted.index] is None, "wake started after competing turn acquired the writer"
        )
        require(
            receipt_outcome not in {"busy", "denied", "rejected"}, "turn contradicts wake receipt"
        )
    automatic_inspection = False
    manual_inspection = False
    inspection_result = None
    if inspected is not None:
        require(text(inspected.data, "job_id") == job, "inspection addressed the wrong job")
        require(
            changed is None or inspected.index < changed.index,
            "inspection used a superseded parent generation",
        )
        require(number(inspected.data, "operation_index", 1) == 1, "job inspection must be first")
        require(
            not any(
                event.kind == "operation"
                and event.index < inspected.index
                and before[event.index] == before[inspected.index]
                for event in trace.events
            ),
            "job inspection followed another operation in its turn",
        )
        inspection_turn = next(
            event for event in starts if event.data["turn_id"] == before[inspected.index]
        )
        automatic_inspection = inspection_turn is returned
        manual_inspection = inspection_turn.data.get("cause") == "operator"
        require(
            returned is None or automatic_inspection or manual_inspection,
            "inspection was in the wrong turn",
        )
        inspection_result = (
            text(inspected.data, "result") if "result" in inspected.data else "unverified"
        )
        require(
            inspection_result in {"recovered", "failed", "unverified"},
            "unsupported job inspection result",
        )
    if closed is not None:
        require(
            inspected is not None and inspected.index < closed.index,
            "WAIT closed before owned inspection",
        )

    turn_started_late = returned is not None and returned.at_ms >= expiry
    job_inspected_late = inspected is not None and inspected.at_ms >= expiry
    delivered_inspection = automatic_inspection and receipt_outcome == "delivered"
    if turn_started_late or (automatic_inspection and job_inspected_late):
        outcome = "late-return"
    elif delivered_inspection and inspection_result != "recovered":
        outcome = (
            "automatic-inspection-failed"
            if inspection_result == "failed"
            else "automatic-result-unverified"
        )
    elif delivered_inspection and closed is not None:
        competing = any(parent_end.index < event.index < returned.index for event in starts)
        require(not competing, "automatic return had an intervening parent turn")
        outcome = "exact-parent-return"
    elif receipt_outcome in {"busy", "queued", "denied", "rejected"}:
        outcome = {"busy": "busy-race", "queued": "queue-only"}.get(
            receipt_outcome, receipt_outcome
        )
    elif attempted is not None and receipt_outcome in {None, "unknown"}:
        outcome = "unknown-return"
    elif manual_inspection:
        if attempted is None:
            outcome = "manual-return"
        else:
            outcome = "delivered-without-wake" if returned is None else "wake-without-inspection"
    elif status in {"busy", "stale", "unknown"}:
        outcome = f"status-{status}"
    else:
        outcome = "incomplete"
    return {
        "outcome": outcome,
        "push_attempts": int(attempted is not None),
        "cycle_id": cycle,
        "job_id": job,
        "receipt": receipt_outcome,
        "receipt_id": receipt.data["receipt_id"] if receipt is not None else None,
        "turn_started": returned is not None,
        "job_inspected": inspected is not None,
        "manual_inspection_observed": manual_inspection,
        "job_inspection_result": inspection_result,
        "turn_started_late": turn_started_late,
        "job_inspected_late": job_inspected_late,
    }


def evaluate(value: object) -> Record:
    trace = Trace(value)
    result = evaluate_peer(trace) if trace.scenario == "peer" else evaluate_wake(trace)
    primary = result["outcome"] in {"in-turn-exchange", "exact-parent-return"}
    return {
        "schema": 1,
        "source": trace.source,
        "scenario": trace.scenario,
        "intent_id": trace.intent,
        "bindings": trace.bindings,
        "host": trace.host,
        "submitted_witness": trace.witness,
        "git_revision": {
            "algorithm": trace.host["git_format"],
            "commit": trace.host["git_commit"],
        },
        "primary_pattern_complete": primary,
        "review": "operator-review-required" if trace.source == "witnessed" else "fixture-only",
        **result,
    }


def public_summary(audit: Record) -> Record:
    """Select validated labels and aggregate values for redacted export."""
    fields = (
        "schema",
        "source",
        "scenario",
        "outcome",
        "primary_pattern_complete",
        "review",
        "notice_attempts",
        "request_pickup_ms",
        "reply_pickup_ms",
        "progress_before_reply_publication",
        "push_attempts",
        "receipt",
        "turn_started",
        "job_inspected",
        "manual_inspection_observed",
        "job_inspection_result",
        "turn_started_late",
        "job_inspected_late",
    )
    return {
        **{key: audit[key] for key in fields if key in audit},
        "git_object_format": audit["git_revision"]["algorithm"],
    }


def check_file(path: Path, *, private_audit: bool) -> tuple[Record, int]:
    report = {"schema": 1}
    try:
        raw = path.read_bytes()
    except OSError as error:
        report["error"] = "unreadable-input"
        if private_audit:
            report["detail"] = str(error)
        return report, 2
    report["input_sha256"] = hashlib.sha256(raw).hexdigest()
    try:
        audit = evaluate(json.loads(raw))
    except ValueError as error:
        report["error"] = "invalid-trace"
        if private_audit:
            report["detail"] = str(error)
        return report, 2
    report.update(audit if private_audit else public_summary(audit))
    return report, 0


def read_fixture_record(path: Path) -> Record:
    data = record(json.loads(path.read_bytes()), "input")
    require(number(data, "schema") == 1, "unsupported input schema")
    return data


def manual_result(receipt_path: Path, fixture: Path) -> tuple[Record, int]:
    """Correlate an operator's report with the original marker fixture on disk."""
    report = {
        "schema": 1,
        "scenario": "manual-result",
        "first_inspection_verified": False,
        "primary_pattern_complete": False,
    }
    try:
        receipt = read_fixture_record(receipt_path)
        anchor = read_fixture_record(fixture / "anchor.json")
        marker = read_fixture_record(fixture / "result.json")
        assignment = record(receipt.get("assignment"), "assignment")
        returned = record(receipt.get("return_report"), "return_report")
        job = text(assignment, "job")
        matches = {
            "cycle_matches_anchor": text(assignment, "cycle") == text(anchor, "cycle"),
            "job_matches": job == text(anchor, "job") == text(marker, "job_id")
            and job == text(returned, "job"),
            "reported_parent_matches": text(assignment, "parent") == text(returned, "parent"),
            "reported_handle_matches": text(assignment, "handle") == text(returned, "handle"),
            "reported_exit_zero": number(returned, "exit_code") == 0,
            "marker_finished": text(marker, "result") == "finished",
        }
    except OSError:
        return {**report, "error": "unreadable-input"}, 2
    except ValueError:
        return {**report, "error": "invalid-input"}, 2
    matched = all(matches.values())
    outcome = "matching-manual-result" if matched else "manual-result-mismatch"
    return {**report, **matches, "outcome": outcome}, 0 if matched else 2


PEER_CASES = {"happy", "later-turn"}
WAKE_CASES = {"happy", "busy-race", "queue-only", "unknown", "stale", "manual"}


def example_trace(scenario: str, git_format: str, case: str = "happy") -> Record:
    cases = PEER_CASES if scenario == "peer" else WAKE_CASES
    require(case in cases, f"unsupported {scenario} case {case}")
    seats = ("A", "B") if scenario == "peer" else ("A",)
    bindings = {
        seat: {
            "root_id": f"root-{seat}",
            "lineage_id": f"lineage-{seat}",
            "epoch": 1,
            "writer_id": f"writer-{seat}",
        }
        for seat in seats
    }
    events = []

    def append(event: str, at_ms: int, seat: str = "A", **fields: Any) -> None:
        binding = bindings[seat]
        events.append(
            {
                "event": event,
                "at_ms": at_ms,
                "seat": seat,
                "root_id": binding["root_id"],
                "epoch": binding["epoch"],
                **fields,
            }
        )

    append("turn_started", 0, turn_id="turn-A1", writer_id="writer-A")
    if scenario == "peer":
        append("turn_started", 5, "B", turn_id="turn-B1", writer_id="writer-B")
        append("request_published", 10, turn_id="turn-A1", message_id="request", recipient="B")
        append("progress", 15, turn_id="turn-A1")
        b_turn = "turn-B1"
        if case == "later-turn":
            append("turn_ended", 16, "B", turn_id=b_turn)
            b_turn = "turn-B2"
            append("turn_started", 17, "B", turn_id=b_turn, writer_id="writer-B")
        append("request_claimed", 20, "B", turn_id=b_turn, message_id="request")
        append("decision", 25, "B", turn_id=b_turn, message_id="request")
        append(
            "reply_published",
            30,
            "B",
            turn_id=b_turn,
            message_id="reply",
            request_id="request",
            recipient="A",
        )
        append("reply_claimed", 40, turn_id="turn-A1", message_id="reply")
    else:
        bindings["A"].update(child_id="child-A", child_parent_id="root-A")
        cycle = {"cycle_id": "cycle-1", "child_id": "child-A"}
        clock = {"clock": "fixture-monotonic", "boot_id": "fixture-boot"}
        append("job_running", 0, turn_id="turn-A1", job_id="marker-1")
        append(
            "wait_assigned",
            1,
            turn_id="turn-A1",
            job_id="marker-1",
            deadline_ms=90000,
            expires_ms=110000,
            allowance=1,
            **cycle,
            **clock,
        )
        append("turn_ended", 2, turn_id="turn-A1")
        if case == "stale":
            append("generation_changed", 89999, new_epoch=2, new_root_id="root-A-successor")
        if case != "manual":
            append(
                "status_checked",
                90000,
                outcome="stale" if case == "stale" else "idle",
                timeout_ms=0,
                **cycle,
                **clock,
            )
        if case == "busy-race":
            append(
                "turn_started",
                90001,
                turn_id="turn-A-human",
                writer_id="writer-A",
                cause="operator",
            )
        if case not in {"stale", "manual"}:
            append("wake_attempted", 90002, writer_guard=True, **cycle)
        if case not in {"unknown", "stale", "manual"}:
            outcome = {"busy-race": "busy", "queue-only": "queued"}.get(case, "delivered")
            append("wake_receipt", 90003, receipt_id="transport-1", outcome=outcome, **cycle)
        if case in {"happy", "manual"}:
            append(
                "turn_started",
                90004,
                turn_id="turn-A2",
                writer_id="writer-A",
                cause="wake" if case == "happy" else "operator",
                cycle_id="cycle-1",
            )
            append(
                "job_inspected",
                90005,
                turn_id="turn-A2",
                cycle_id="cycle-1",
                job_id="marker-1",
                operation_index=1,
                result="recovered",
            )
            append("wait_closed", 90006, cycle_id="cycle-1")

    return {
        "schema": 1,
        "scenario": scenario,
        "source": "synthetic",
        "intent_id": f"fixture-{scenario}-{case}",
        "host": {
            "os": "synthetic",
            "cli_build": "synthetic",
            "topology": "synthetic",
            "adapter": "synthetic",
            "schema_digest": "synthetic",
            "actor_attestation": "synthetic",
            "policy": "synthetic",
            "git_format": git_format,
            "git_commit": "a" * (64 if git_format == "sha256" else 40),
        },
        "bindings": bindings,
        "events": events,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    demo = commands.add_parser("demo", help="emit a deterministic synthetic trace")
    demo.add_argument("scenario", choices=("peer", "wake"))
    demo.add_argument("--git-format", choices=("sha1", "sha256"), default="sha256")
    demo.add_argument("--case", choices=sorted(PEER_CASES | WAKE_CASES), default="happy")
    check = commands.add_parser("check", help="validate and classify one JSON trace")
    check.add_argument("file", type=Path)
    check.add_argument(
        "--private-audit", action="store_true", help="include private identifiers and references"
    )
    manual = commands.add_parser("manual-result", help="check a reported return against a marker")
    manual.add_argument("receipt", type=Path, help="private assignment and return report")
    manual.add_argument(
        "fixture", type=Path, help="original directory with anchor.json and result.json"
    )

    args = parser.parse_args()
    if args.command == "manual-result":
        result, status = manual_result(args.receipt, args.fixture)
        print(json.dumps(result, indent=2))
        return status
    if args.command == "check":
        result, status = check_file(args.file, private_audit=args.private_audit)
        print(json.dumps(result, indent=2))
        return status
    try:
        result = example_trace(args.scenario, args.git_format, args.case)
    except EvidenceError as error:
        print(json.dumps({"error": str(error)}))
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
