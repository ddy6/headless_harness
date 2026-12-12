"""Select a peer-mail handler and coordinate optional injected delivery attempts."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum

MAX_BATCH = 8


def dispatch_due(
    active_seconds: float, oldest_seconds: float | None, pending_count: int, *, parked: bool = False
) -> bool:
    """Decide at an existing boundary without consulting any native actor or adapter."""
    return (
        not parked
        and pending_count > 0
        and (active_seconds >= 120 or (oldest_seconds is not None and oldest_seconds >= 300))
    )


class ChildState(StrEnum):
    READY = "ready"
    BUSY = "busy"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class HandlerSlot:
    slot: str
    role: str
    count: int = 1


@dataclass(frozen=True)
class ChildBinding:
    """An observed binding, including effective duties rather than only role defaults."""

    child_id: str
    parent_id: str
    epoch: int
    slot: str
    role: str
    duties: frozenset[str]
    state: ChildState


class HandlerStatus(StrEnum):
    SELECTED = "selected"
    ALREADY_CLAIMED = "already-claimed"
    NO_ELIGIBLE_HANDLER = "no-eligible-handler"
    HELD = "held"


@dataclass(frozen=True)
class HandlerSelection:
    status: HandlerStatus
    child: ChildBinding | None = None
    reason: str | None = None


def select_handler(
    configured: Sequence[HandlerSlot],
    bindings: Sequence[ChildBinding],
    *,
    parent_id: str,
    epoch: int,
    wait_owner_id: str | None = None,
    claimed_owner_id: str | None = None,
) -> HandlerSelection:
    """Choose the first eligible current child, preserving an existing claim owner."""
    if not parent_id or epoch < 1:
        return HandlerSelection(HandlerStatus.HELD, reason="unverified-parent")
    if len({slot.slot for slot in configured}) != len(configured) or any(
        slot.count != 1 for slot in configured
    ):
        return HandlerSelection(HandlerStatus.HELD, reason="invalid-handler-slots")

    current = [child for child in bindings if child.parent_id == parent_id and child.epoch == epoch]
    for slot in configured:
        occupants = [child for child in current if child.slot == slot.slot]
        if claimed_owner_id is not None and all(
            child.child_id != claimed_owner_id for child in occupants
        ):
            continue
        if len(occupants) > 1:
            return HandlerSelection(HandlerStatus.HELD, reason="ambiguous-slot-binding")
        if not occupants:
            continue
        child = occupants[0]
        if (
            child.role != slot.role
            or "peer-mail" not in child.duties
            or child.child_id == wait_owner_id
        ):
            continue
        if (
            not child.child_id
            or not isinstance(child.state, ChildState)
            or child.state is ChildState.UNKNOWN
        ):
            return HandlerSelection(HandlerStatus.HELD, reason="unverified-child-state")
        if child.state is ChildState.READY:
            status = (
                HandlerStatus.SELECTED
                if claimed_owner_id is None
                else HandlerStatus.ALREADY_CLAIMED
            )
            return HandlerSelection(status, child)
    if claimed_owner_id is not None:
        return HandlerSelection(HandlerStatus.HELD, reason="claimed-owner-unavailable")
    return HandlerSelection(HandlerStatus.NO_ELIGIBLE_HANDLER)


@dataclass(frozen=True)
class BoundaryState:
    """Verified state from the caller. A WAIT owner stays set through parent inspection."""

    parent_id: str
    epoch: int
    configured: tuple[HandlerSlot, ...]
    bindings: tuple[ChildBinding, ...]
    wait_owner_id: str | None = None
    claimed_owner_id: str | None = None


class DispatchStatus(StrEnum):
    NOT_DUE = "not-due"
    UNAVAILABLE = "unavailable"
    NO_ELIGIBLE_HANDLER = "no-eligible-handler"
    HELD = "held"
    ALREADY_CLAIMED = "already-claimed"
    NO_CLAIM = "no-claim"
    CLAIMED = "claimed"


@dataclass(frozen=True)
class DispatchResult:
    status: DispatchStatus
    selection: HandlerSelection | None = None
    claims: tuple[object, ...] = ()


def dispatch_boundary(
    active_seconds: float,
    oldest_seconds: float | None,
    pending_count: int,
    *,
    parked: bool = False,
    load_state: Callable[[], BoundaryState | None] | None = None,
    claim_batch: Callable[[ChildBinding, int], Sequence[object]] | None = None,
) -> DispatchResult:
    """Try one batch. The supplied claim checks ownership and WAIT again in its transaction."""
    if not dispatch_due(active_seconds, oldest_seconds, pending_count, parked=parked):
        return DispatchResult(DispatchStatus.NOT_DUE)
    if load_state is None or claim_batch is None:
        return DispatchResult(DispatchStatus.UNAVAILABLE)
    state = load_state()
    if state is None:
        return DispatchResult(DispatchStatus.UNAVAILABLE)
    selected = select_handler(
        state.configured,
        state.bindings,
        parent_id=state.parent_id,
        epoch=state.epoch,
        wait_owner_id=state.wait_owner_id,
        claimed_owner_id=state.claimed_owner_id,
    )
    if selected.status is not HandlerStatus.SELECTED:
        return DispatchResult(DispatchStatus(selected.status.value), selected)

    assert selected.child is not None
    limit = min(pending_count, MAX_BATCH)
    claims = tuple(claim_batch(selected.child, limit))
    if len(claims) > limit:
        raise ValueError("Claim adapter exceeded the dispatch batch limit")
    status = DispatchStatus.CLAIMED if claims else DispatchStatus.NO_CLAIM
    return DispatchResult(status, selected, claims)


class EndpointState(StrEnum):
    IDLE = "idle"
    BUSY = "busy"
    DISCONNECTED = "disconnected"
    DENIED = "denied"
    RETURN_PENDING = "return-pending"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class NoticeEndpoint:
    root_id: str
    epoch: int
    state: EndpointState
    active_turn_id: str | None = None


@dataclass(frozen=True)
class NoticeReservation:
    """Reference-only arguments for an attempt committed by the mailbox."""

    attempt_id: str
    message_id: str
    target_root_id: str
    target_epoch: int
    active_turn_id: str | None = None


class NoticeOutcome(StrEnum):
    DELIVERED = "delivered"
    REJECTED = "rejected"
    BUSY = "busy"
    DISCONNECTED = "disconnected"
    DENIED = "denied"
    AMBIGUOUS = "ambiguous"
    HELD = "held"
    NOT_RESERVED = "not-reserved"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class NoticeReceipt:
    outcome: NoticeOutcome
    receipt_id: str | None = None


@dataclass(frozen=True)
class NoticeResult:
    outcome: NoticeOutcome
    reservation: NoticeReservation | None = None
    receipt: NoticeReceipt | None = None


class PeerInputRefused(Exception):
    """The bound host explicitly confirmed that it did not submit this input."""


@dataclass(frozen=True)
class PeerChannel:
    """A destination and RPC connection resolved by the authenticated native adapter."""

    endpoint: NoticeEndpoint
    request: Callable[[str, dict], dict]

    def send(self, attempt: NoticeReservation) -> NoticeReceipt:
        """Submit an inbox reference. A native receipt only acknowledges input."""
        params = {
            "threadId": attempt.target_root_id,
            "clientUserMessageId": attempt.attempt_id,
            "input": [
                {
                    "type": "text",
                    "text": f"Peer mail {attempt.message_id} is in your Harness inbox. "
                    "Choose when to review it alongside your current work.",
                }
            ],
        }
        if attempt.active_turn_id is not None:
            params["expectedTurnId"] = attempt.active_turn_id
            result = self.request("turn/steer", params)
            turn = result.get("turnId")
            if turn != attempt.active_turn_id:
                return NoticeReceipt(NoticeOutcome.AMBIGUOUS)
        else:
            # If the operator has since started work, the same peer reference may
            # join that turn. This path cannot serve a WAIT or attest a new turn.
            result = self.request("turn/start", params)
            received = result.get("turn", {})
            if received.get("status") not in (None, "inProgress", "completed") or received.get(
                "error"
            ):
                return NoticeReceipt(NoticeOutcome.AMBIGUOUS)
            turn = received.get("id")
        if not isinstance(turn, str) or not turn or len(turn) > 256:
            return NoticeReceipt(NoticeOutcome.AMBIGUOUS)
        return NoticeReceipt(NoticeOutcome.DELIVERED, turn)


_NO_SEND = {
    EndpointState.BUSY: NoticeOutcome.BUSY,
    EndpointState.DISCONNECTED: NoticeOutcome.DISCONNECTED,
    EndpointState.DENIED: NoticeOutcome.DENIED,
    EndpointState.RETURN_PENDING: NoticeOutcome.HELD,
}
_ADAPTER_OUTCOMES = {
    NoticeOutcome.DELIVERED,
    NoticeOutcome.REJECTED,
    NoticeOutcome.BUSY,
    NoticeOutcome.DISCONNECTED,
    NoticeOutcome.DENIED,
    NoticeOutcome.AMBIGUOUS,
}


def notify_once(
    message_id: str,
    endpoint: NoticeEndpoint,
    *,
    reserve: Callable[[str, NoticeEndpoint], NoticeReservation | None] | None = None,
    sender: Callable[[NoticeReservation], NoticeReceipt] | None = None,
    steer: Callable[[NoticeReservation], NoticeReceipt] | None = None,
) -> NoticeResult:
    """Use one injected sender only after a new authorized attempt has been committed.

    The reserve callback checks both endpoint bindings and route authority. It must
    return None for an earlier attempt and must never return a previous reservation.
    The caller records the result against that reservation. Without an injected
    certified adapter, the mailbox is the only delivery path.
    """
    if endpoint.state is EndpointState.BUSY and steer is not None:
        if not isinstance(endpoint.active_turn_id, str) or not endpoint.active_turn_id:
            return NoticeResult(NoticeOutcome.BUSY)
        sender = steer
    elif endpoint.state is not EndpointState.IDLE:
        return NoticeResult(_NO_SEND.get(endpoint.state, NoticeOutcome.HELD))
    elif endpoint.active_turn_id is not None:
        return NoticeResult(NoticeOutcome.HELD)
    if not message_id or not endpoint.root_id or endpoint.epoch < 1:
        return NoticeResult(NoticeOutcome.HELD)
    if reserve is None or sender is None:
        return NoticeResult(NoticeOutcome.UNAVAILABLE)
    reservation = reserve(message_id, endpoint)
    if reservation is None:
        return NoticeResult(NoticeOutcome.NOT_RESERVED)
    if (
        not isinstance(reservation, NoticeReservation)
        or not reservation.attempt_id
        or (
            reservation.message_id,
            reservation.target_root_id,
            reservation.target_epoch,
            reservation.active_turn_id,
        )
        != (message_id, endpoint.root_id, endpoint.epoch, endpoint.active_turn_id)
    ):
        return NoticeResult(NoticeOutcome.HELD)

    try:
        receipt = sender(reservation)
    except PeerInputRefused:
        return NoticeResult(NoticeOutcome.REJECTED, reservation)
    except Exception:
        return NoticeResult(NoticeOutcome.AMBIGUOUS, reservation)
    if not isinstance(receipt, NoticeReceipt) or receipt.outcome not in _ADAPTER_OUTCOMES:
        return NoticeResult(NoticeOutcome.AMBIGUOUS, reservation)
    if receipt.outcome == NoticeOutcome.DELIVERED and (
        not isinstance(receipt.receipt_id, str)
        or not receipt.receipt_id.strip()
        or len(receipt.receipt_id) > 256
    ):
        return NoticeResult(NoticeOutcome.AMBIGUOUS, reservation)
    return NoticeResult(receipt.outcome, reservation, receipt)
