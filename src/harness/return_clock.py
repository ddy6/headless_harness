"""Run an anchored WAIT with injected, reservation-gated return capabilities."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Protocol

SECOND_NS = 1_000_000_000
MAX_CHUNK_NS = 60 * SECOND_NS
DEFAULT_REVIEW_MARGIN_NS = 10 * SECOND_NS


@dataclass(frozen=True)
class ReturnCycle:
    cycle_id: str
    lineage: str
    epoch: int
    parent_id: str
    child_id: str
    job_id: str
    clock_source: str
    boot_id: str
    deadline_ns: int
    expires_ns: int | None = None
    job_kind: str = "session"

    def __post_init__(self) -> None:
        identifiers = (
            self.cycle_id,
            self.lineage,
            self.parent_id,
            self.child_id,
            self.job_id,
            self.clock_source,
            self.boot_id,
        )
        if any(not isinstance(value, str) or not value.strip() for value in identifiers):
            raise ValueError("A return cycle requires its exact binding, job and clock identity")
        if type(self.epoch) is not int or self.epoch < 1 or self.parent_id == self.child_id:
            raise ValueError("A return cycle requires a valid epoch and a distinct child")
        if self.job_kind not in ("session", "job"):
            raise ValueError("A return cycle job kind must be session or job")
        if (
            type(self.deadline_ns) is not int
            or self.deadline_ns < 0
            or (
                self.expires_ns is not None
                and (type(self.expires_ns) is not int or self.expires_ns <= self.deadline_ns)
            )
        ):
            raise ValueError("A return cycle needs a valid monotonic deadline and expiry")


@dataclass(frozen=True)
class ClockReading:
    clock_source: str
    boot_id: str
    monotonic_ns: int


class ParentState(StrEnum):
    IDLE = "idle"
    BUSY = "busy"
    STALE = "stale"
    UNAVAILABLE = "unavailable"
    DENIED = "denied"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ParentCheck:
    parent_id: str
    lineage: str
    epoch: int
    state: ParentState
    endpoint: str | None = None


class CheckParent(Protocol):
    def __call__(self, cycle: ReturnCycle, *, timeout_ms: int) -> ParentCheck: ...


class PushState(StrEnum):
    DELIVERED = "delivered"
    BUSY = "busy"
    STALE = "stale"
    DENIED = "denied"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class PushReceipt:
    state: PushState
    receipt_id: str | None = None
    native_turn: str | None = None


def valid_receipt(receipt):
    if not isinstance(receipt, PushReceipt) or not isinstance(receipt.state, PushState):
        return False
    if receipt.native_turn is not None and (
        receipt.state is not PushState.DELIVERED
        or not isinstance(receipt.native_turn, str)
        or not 0 < len(receipt.native_turn.strip()) <= 256
    ):
        return False
    if receipt.state is PushState.DELIVERED:
        return isinstance(receipt.receipt_id, str) and 0 < len(receipt.receipt_id.strip()) <= 256
    return receipt.receipt_id is None or (
        isinstance(receipt.receipt_id, str) and len(receipt.receipt_id) <= 256
    )


class ReturnDisposition(StrEnum):
    MANUAL_RETURN = "manual-return"
    CLOSED = "closed"
    STATE_UNKNOWN = "state-unknown"
    CLOCK_CHANGED = "clock-changed"
    CLOCK_UNAVAILABLE = "clock-unavailable"
    EXPIRED = "expired"
    SLEEP_UNKNOWN = "sleep-unknown"
    CHECK_HELD = "check-held"
    CHECK_UNKNOWN = "check-unknown"
    CHECK_DENIED = "check-denied"
    PARENT_BUSY = "parent-busy"
    PARENT_STALE = "parent-stale"
    PARENT_UNAVAILABLE = "parent-unavailable"
    PUSH_HELD = "push-held"
    PUSH_UNKNOWN = "push-unknown"
    PUSH_DENIED = "push-denied"
    PUSH_BUSY = "push-busy"
    PUSH_STALE = "push-stale"
    PUSH_DELIVERED = "push-delivered"


@dataclass(frozen=True)
class ReturnResult:
    disposition: ReturnDisposition
    check_reserved: bool = False
    check_attempted: bool = False
    observation: ParentCheck | None = None
    push_reserved: bool = False
    push_attempted: bool = False
    receipt: PushReceipt | None = None
    recorded: bool | None = None


_CHECK_DISPOSITIONS = {
    ParentState.BUSY: ReturnDisposition.PARENT_BUSY,
    ParentState.STALE: ReturnDisposition.PARENT_STALE,
    ParentState.UNAVAILABLE: ReturnDisposition.PARENT_UNAVAILABLE,
    ParentState.DENIED: ReturnDisposition.CHECK_DENIED,
    ParentState.UNKNOWN: ReturnDisposition.CHECK_UNKNOWN,
}
_PUSH_DISPOSITIONS = {
    PushState.DELIVERED: ReturnDisposition.PUSH_DELIVERED,
    PushState.BUSY: ReturnDisposition.PUSH_BUSY,
    PushState.STALE: ReturnDisposition.PUSH_STALE,
    PushState.DENIED: ReturnDisposition.PUSH_DENIED,
    PushState.UNKNOWN: ReturnDisposition.PUSH_UNKNOWN,
}


def frozen_review_budget_ns(
    cycle: ReturnCycle, reading: ClockReading, *, margin_ns: int = DEFAULT_REVIEW_MARGIN_NS
) -> int:
    """Return time available for an already assigned review outside the margin."""
    if type(margin_ns) is not int or margin_ns < 0:
        raise ValueError("The frozen review margin must be nonnegative integer nanoseconds")
    if (reading.clock_source, reading.boot_id) != (cycle.clock_source, cycle.boot_id):
        return 0
    if type(reading.monotonic_ns) is not int or reading.monotonic_ns < 0:
        return 0
    return max(cycle.deadline_ns - reading.monotonic_ns - margin_ns, 0)


def run_return(
    cycle: ReturnCycle,
    *,
    read_clock: Callable[[], ClockReading],
    sleep: Callable[[float], None],
    begin_check: Callable[[ReturnCycle], bool] | None = None,
    check_parent: CheckParent | None = None,
    reserve_push: Callable[[ReturnCycle], bool] | None = None,
    send_guarded: Callable[[ReturnCycle, ParentCheck], PushReceipt] | None = None,
    finish: Callable[[ReturnCycle, ReturnDisposition], bool | None] | None = None,
    is_open: Callable[[ReturnCycle], bool] | None = None,
    wait_for_manual: bool = False,
    review_frozen: Callable[[ReturnCycle, int], None] | None = None,
    review_margin_ns: int = DEFAULT_REVIEW_MARGIN_NS,
) -> ReturnResult:
    """Wait on the original clock and perform at most one check and one push.

    Reservations must commit before returning True and decline existing attempts.
    The guarded sender checks the original binding and idle writer at dispatch.
    Preserve explicit grant limits. An ordinary cycle can omit a cutoff.
    A receipt can settle a consumed attempt after dispatch. The sender inherits the model.
    ``is_open`` reads the local cycle at boundaries. Its use never polls the parent.
    The already assigned review callback enforces its supplied maximum duration.
    """
    progress = ReturnResult(ReturnDisposition.MANUAL_RETURN)
    manual = begin_check is None or check_parent is None
    if finish is None or (manual and not wait_for_manual):
        return progress
    if type(review_margin_ns) is not int or review_margin_ns < 0:
        raise ValueError("The frozen review margin must be nonnegative integer nanoseconds")

    reading = None

    def sample() -> ReturnDisposition | None:
        nonlocal reading
        if is_open is not None:
            try:
                opened = is_open(cycle)
            except Exception:
                return ReturnDisposition.STATE_UNKNOWN
            if opened is False:
                return ReturnDisposition.CLOSED
            if opened is not True:
                return ReturnDisposition.STATE_UNKNOWN
        try:
            current = read_clock()
        except Exception:
            return ReturnDisposition.CLOCK_UNAVAILABLE
        if (
            not isinstance(current, ClockReading)
            or type(current.monotonic_ns) is not int
            or current.monotonic_ns < 0
        ):
            return ReturnDisposition.CLOCK_UNAVAILABLE
        if (current.clock_source, current.boot_id) != (cycle.clock_source, cycle.boot_id) or (
            reading is not None and current.monotonic_ns < reading.monotonic_ns
        ):
            return ReturnDisposition.CLOCK_CHANGED
        reading = current
        if cycle.expires_ns is not None and current.monotonic_ns >= cycle.expires_ns:
            return ReturnDisposition.EXPIRED
        return None

    def settle(disposition: ReturnDisposition, *, record: bool = True) -> ReturnResult:
        result = replace(progress, disposition=disposition)
        if not record or disposition in {ReturnDisposition.CLOSED, ReturnDisposition.STATE_UNKNOWN}:
            return result
        try:
            recorded = finish(cycle, disposition) is not False
        except Exception:
            recorded = False
        return replace(result, recorded=recorded)

    reviewed = False
    while True:
        if issue := sample():
            return settle(issue)
        assert reading is not None
        remaining = cycle.deadline_ns - reading.monotonic_ns
        if remaining <= 0:
            break
        budget = frozen_review_budget_ns(cycle, reading, margin_ns=review_margin_ns)
        if review_frozen is not None and not reviewed and budget:
            reviewed = True
            try:
                review_frozen(cycle, min(budget, MAX_CHUNK_NS))
            except Exception:
                # Review is optional. The original deadline and return obligation still apply.
                pass
            continue
        try:
            sleep(min(remaining, MAX_CHUNK_NS) / SECOND_NS)
        except InterruptedError:
            continue
        except Exception:
            return settle(ReturnDisposition.SLEEP_UNKNOWN)

    if manual:
        return settle(ReturnDisposition.MANUAL_RETURN)

    try:
        reserved = begin_check(cycle)
    except Exception:
        return settle(ReturnDisposition.CHECK_UNKNOWN, record=False)
    if reserved is False:
        return settle(ReturnDisposition.CHECK_HELD, record=False)
    if reserved is not True:
        return settle(ReturnDisposition.CHECK_UNKNOWN, record=False)
    progress = replace(progress, check_reserved=True)
    if issue := sample():
        return settle(issue)
    progress = replace(progress, check_attempted=True)
    try:
        observation = check_parent(cycle, timeout_ms=0)
    except Exception:
        return settle(ReturnDisposition.CHECK_UNKNOWN)
    if not isinstance(observation, ParentCheck) or not isinstance(observation.state, ParentState):
        return settle(ReturnDisposition.CHECK_UNKNOWN)
    progress = replace(progress, observation=observation)
    if (observation.parent_id, observation.lineage, observation.epoch) != (
        cycle.parent_id,
        cycle.lineage,
        cycle.epoch,
    ):
        return settle(ReturnDisposition.PARENT_STALE)
    if observation.state is not ParentState.IDLE:
        return settle(_CHECK_DISPOSITIONS[observation.state])
    if not isinstance(observation.endpoint, str) or not observation.endpoint.strip():
        return settle(ReturnDisposition.PARENT_UNAVAILABLE)
    if reserve_push is None or send_guarded is None:
        return settle(ReturnDisposition.MANUAL_RETURN)
    if issue := sample():
        return settle(issue)

    try:
        reserved = reserve_push(cycle)
    except Exception:
        return settle(ReturnDisposition.PUSH_UNKNOWN, record=False)
    if reserved is False:
        return settle(ReturnDisposition.PUSH_HELD, record=False)
    if reserved is not True:
        return settle(ReturnDisposition.PUSH_UNKNOWN, record=False)
    progress = replace(progress, push_reserved=True)
    if issue := sample():
        return settle(issue)
    progress = replace(progress, push_attempted=True)
    try:
        receipt = send_guarded(cycle, observation)
    except Exception:
        return settle(ReturnDisposition.PUSH_UNKNOWN)
    if not valid_receipt(receipt):
        return settle(ReturnDisposition.PUSH_UNKNOWN)
    progress = replace(progress, receipt=receipt)
    return settle(_PUSH_DISPOSITIONS[receipt.state])
