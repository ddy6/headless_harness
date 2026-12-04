from dataclasses import replace

import pytest

from harness.dispatch import (
    MAX_BATCH,
    BoundaryState,
    ChildBinding,
    ChildState,
    DispatchStatus,
    EndpointState,
    HandlerSlot,
    HandlerStatus,
    NoticeEndpoint,
    NoticeOutcome,
    NoticeReceipt,
    NoticeReservation,
    dispatch_boundary,
    dispatch_due,
    notify_once,
    select_handler,
)

REVIEWER = HandlerSlot("reviewer", "luna")
RELAY = HandlerSlot("relay", "communicator")
CONFIGURED = (REVIEWER, RELAY)
LUNA = ChildBinding(
    "luna-1",
    "root",
    2,
    "reviewer",
    "luna",
    frozenset({"peer-mail", "wait-owner"}),
    ChildState.READY,
)
HELPER = ChildBinding(
    "relay-1", "root", 2, "relay", "communicator", frozenset({"peer-mail"}), ChildState.READY
)
STATE = BoundaryState("root", 2, CONFIGURED, (LUNA, HELPER))
IDLE = NoticeEndpoint("peer", 4, EndpointState.IDLE)


def unexpected(*args):
    pytest.fail(f"unexpected callback with {args!r}")


@pytest.mark.parametrize(
    ("active", "oldest", "pending", "parked", "due"),
    [
        (120, 0, 1, False, True),
        (119.9, 300, 1, False, True),
        (119.9, 299.9, 1, False, False),
        (240, 1000, 0, False, False),
        (120, None, 1, False, True),
        (360, 400, 1, True, False),
    ],
)
def test_due_boundaries_are_inclusive_and_skip_empty_or_parked_work(
    active, oldest, pending, parked, due
):
    assert dispatch_due(active, oldest, pending, parked=parked) is due
    if not due:
        result = dispatch_boundary(
            active, oldest, pending, parked=parked, load_state=unexpected, claim_batch=unexpected
        )
        assert result.status is DispatchStatus.NOT_DUE


def test_configured_order_beats_observation_order_and_applies_to_non_luna_roles():
    result = select_handler((RELAY, REVIEWER), (LUNA, HELPER), parent_id="root", epoch=2)
    assert result.status is HandlerStatus.SELECTED
    assert result.child is HELPER


@pytest.mark.parametrize(
    "primary",
    [
        None,
        replace(LUNA, state=ChildState.BUSY),
        replace(LUNA, state=ChildState.UNAVAILABLE),
        replace(LUNA, parent_id="former-parent"),
        replace(LUNA, epoch=1),
        replace(LUNA, role="different-role"),
        replace(LUNA, duties=frozenset({"wait-owner"})),
    ],
)
def test_fallback_requires_current_parent_epoch_expected_role_ready_and_peer_mail(primary):
    bindings = (HELPER,) if primary is None else (primary, HELPER)
    result = select_handler(CONFIGURED, bindings, parent_id="root", epoch=2)
    assert result.status is HandlerStatus.SELECTED
    assert result.child is HELPER


def test_unknown_or_ambiguous_primary_holds_and_invalid_cardinality_is_rejected():
    unknown = select_handler(
        CONFIGURED, (replace(LUNA, state=ChildState.UNKNOWN), HELPER), parent_id="root", epoch=2
    )
    assert unknown.status is HandlerStatus.HELD and unknown.reason == "unverified-child-state"
    ambiguous = select_handler(
        CONFIGURED, (LUNA, replace(LUNA, child_id="duplicate"), HELPER), parent_id="root", epoch=2
    )
    assert ambiguous.status is HandlerStatus.HELD and ambiguous.reason == "ambiguous-slot-binding"
    invalid = select_handler(
        (replace(REVIEWER, count=2), RELAY), (LUNA, HELPER), parent_id="root", epoch=2
    )
    assert invalid.status is HandlerStatus.HELD and invalid.reason == "invalid-handler-slots"


def test_wait_priority_keeps_owner_out_until_inspection_but_allows_distinct_handler():
    for awaiting_inspection in (True, False):
        result = select_handler(
            CONFIGURED,
            (LUNA, HELPER),
            parent_id="root",
            epoch=2,
            wait_owner_id=LUNA.child_id if awaiting_inspection else None,
        )
        assert result.child is (HELPER if awaiting_inspection else LUNA)


def test_existing_claim_pins_owner_even_with_preferred_slot_available():
    state = replace(STATE, claimed_owner_id=HELPER.child_id)
    result = dispatch_boundary(120, 5, 10, load_state=lambda: state, claim_batch=unexpected)
    assert result.status is DispatchStatus.ALREADY_CLAIMED
    assert result.selection.child is HELPER


@pytest.mark.parametrize("state", [ChildState.BUSY, ChildState.UNAVAILABLE, ChildState.UNKNOWN])
def test_a_claimed_handler_is_never_replaced_after_failure(state):
    result = select_handler(
        CONFIGURED,
        (replace(LUNA, state=state), HELPER),
        parent_id="root",
        epoch=2,
        claimed_owner_id=LUNA.child_id,
    )
    assert result.status is HandlerStatus.HELD
    assert result.child is None


def test_new_wait_holds_claim_without_reassigning_it():
    state = replace(STATE, wait_owner_id=LUNA.child_id, claimed_owner_id=LUNA.child_id)
    result = dispatch_boundary(120, 0, 3, load_state=lambda: state, claim_batch=unexpected)
    assert result.status is DispatchStatus.HELD
    assert result.selection.reason == "claimed-owner-unavailable"


def test_due_dispatch_claims_one_bounded_batch_after_verified_lookup():
    calls = []

    def state():
        calls.append("load")
        return STATE

    def claim(child, limit):
        calls.append((child.child_id, limit))
        return tuple(f"claim-{index}" for index in range(limit))

    result = dispatch_boundary(0, 300, 30, load_state=state, claim_batch=claim)
    assert calls == ["load", (LUNA.child_id, MAX_BATCH)]
    assert result.status is DispatchStatus.CLAIMED and len(result.claims) == 8


def test_no_adoption_or_failed_transaction_does_not_act_on_another_handler():
    assert dispatch_boundary(120, 5, 3).status is DispatchStatus.UNAVAILABLE
    assert (
        dispatch_boundary(120, 5, 3, load_state=lambda: None, claim_batch=unexpected).status
        is DispatchStatus.UNAVAILABLE
    )
    attempts = []

    def rejected_claim(child, limit):
        attempts.append((child.child_id, limit))
        return ()

    result = dispatch_boundary(120, 5, 3, load_state=lambda: STATE, claim_batch=rejected_claim)
    assert result.status is DispatchStatus.NO_CLAIM
    assert attempts == [(LUNA.child_id, 3)]


@pytest.mark.parametrize(
    ("availability", "expected"),
    [
        (EndpointState.BUSY, NoticeOutcome.BUSY),
        (EndpointState.DISCONNECTED, NoticeOutcome.DISCONNECTED),
        (EndpointState.DENIED, NoticeOutcome.DENIED),
        (EndpointState.RETURN_PENDING, NoticeOutcome.HELD),
        (EndpointState.UNKNOWN, NoticeOutcome.HELD),
    ],
)
def test_non_idle_target_never_reserves_or_sends(availability, expected):
    result = notify_once(
        "m1", replace(IDLE, state=availability), reserve=unexpected, sender=unexpected
    )
    assert result.outcome is expected and result.reservation is None


@pytest.mark.parametrize(
    "outcome",
    [
        NoticeOutcome.DELIVERED,
        NoticeOutcome.BUSY,
        NoticeOutcome.DISCONNECTED,
        NoticeOutcome.DENIED,
        NoticeOutcome.AMBIGUOUS,
    ],
)
def test_reserved_notice_sends_one_reference_only_call_and_preserves_receipt(outcome):
    calls = []
    attempt = NoticeReservation("a1", "m1", "peer", 4)

    def reserve(message_id, endpoint):
        calls.append(("reserve", message_id, endpoint.root_id, endpoint.epoch))
        return attempt if len(calls) == 1 else None

    def send(reservation):
        calls.append(("send", reservation))
        return NoticeReceipt(outcome, "receipt-1")

    result = notify_once("m1", IDLE, reserve=reserve, sender=send)
    replay = notify_once("m1", IDLE, reserve=reserve, sender=send)
    assert result.outcome is outcome
    assert result.reservation is attempt and result.receipt == NoticeReceipt(outcome, "receipt-1")
    assert replay.outcome is NoticeOutcome.NOT_RESERVED
    assert calls == [("reserve", "m1", "peer", 4), ("send", attempt), ("reserve", "m1", "peer", 4)]


@pytest.mark.parametrize(
    "reservation",
    [
        None,
        NoticeReservation("a1", "m1", "peer", 3),
        NoticeReservation("a1", "m1", "old-peer", 4),
        NoticeReservation("a1", "different-message", "peer", 4),
    ],
)
def test_absent_or_mismatched_reservation_cannot_send(reservation):
    result = notify_once(
        "m1", IDLE, reserve=lambda message, endpoint: reservation, sender=unexpected
    )
    assert result.outcome is (
        NoticeOutcome.NOT_RESERVED if reservation is None else NoticeOutcome.HELD
    )
    assert result.reservation is None


def test_missing_production_adapter_never_reserves_or_sends():
    assert notify_once("m1", IDLE, reserve=unexpected).outcome is NoticeOutcome.UNAVAILABLE
    assert notify_once("m1", IDLE, sender=unexpected).outcome is NoticeOutcome.UNAVAILABLE
    assert (
        notify_once("m1", replace(IDLE, epoch=0), reserve=unexpected, sender=unexpected).outcome
        is NoticeOutcome.HELD
    )


def test_lost_notice_ack_keeps_the_same_attempt_ambiguous():
    attempt = NoticeReservation("a1", "m1", "peer", 4)
    calls = []

    def sender(reservation):
        calls.append(reservation)
        raise TimeoutError("no transport receipt")

    result = notify_once("m1", IDLE, reserve=lambda message, endpoint: attempt, sender=sender)
    assert calls == [attempt]
    assert result.outcome is NoticeOutcome.AMBIGUOUS and result.reservation is attempt
    assert result.receipt is None
