from dataclasses import dataclass, field, replace

import pytest

from harness.return_clock import (
    DEFAULT_REVIEW_MARGIN_NS,
    SECOND_NS,
    ClockReading,
    ParentCheck,
    ParentState,
    PushReceipt,
    PushState,
    ReturnCycle,
    ReturnDisposition,
    frozen_review_budget_ns,
    run_return,
)

CYCLE = ReturnCycle(
    "cycle-1",
    "lineage-1",
    1,
    "parent-1",
    "child-1",
    "owned-handle",
    "mono",
    "boot-1",
    150 * SECOND_NS,
    180 * SECOND_NS,
)
IDLE = ParentCheck(
    CYCLE.parent_id, CYCLE.lineage, CYCLE.epoch, ParentState.IDLE, "fixture-endpoint"
)


@dataclass
class FakeClock:
    current_ns: int
    boot: str = CYCLE.boot_id
    source: str = CYCLE.clock_source
    sleeps: list[float] = field(default_factory=list)

    def read(self):
        return ClockReading(self.source, self.boot, self.current_ns)

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.current_ns += round(seconds * SECOND_NS)


@dataclass
class FixtureLedger:
    check_reserved: bool = False
    push_reserved: bool = False
    closed: bool = False
    calls: list = field(default_factory=list)

    def begin_check(self, cycle):
        self.calls.append(("begin-check", cycle))
        if self.closed or self.check_reserved:
            return False
        self.check_reserved = True
        return True

    def reserve_push(self, cycle):
        self.calls.append(("reserve-push", cycle))
        if self.closed or self.push_reserved:
            return False
        assert self.check_reserved
        self.push_reserved = True
        return True

    def finish(self, cycle, disposition):
        self.calls.append(("finish", cycle, disposition))

    def status(self, cycle, *, timeout_ms):
        assert self.check_reserved
        self.calls.append(("status", cycle, timeout_ms))
        return IDLE

    def send(self, cycle, observation):
        assert self.push_reserved
        self.calls.append(("send", cycle, observation))
        return PushReceipt(PushState.DELIVERED, "fixture-receipt")


def invoke(clock, ledger, **overrides):
    callbacks = dict(
        read_clock=clock.read,
        sleep=clock.sleep,
        begin_check=ledger.begin_check,
        check_parent=ledger.status,
        reserve_push=ledger.reserve_push,
        send_guarded=ledger.send,
        finish=ledger.finish,
    )
    return run_return(CYCLE, **{**callbacks, **overrides})


def unexpected(*args, **kwargs):
    pytest.fail(f"unexpected callback with {args!r}, {kwargs!r}")


def test_absent_production_adapter_is_manual_with_no_clock_or_external_work():
    result = run_return(
        CYCLE, read_clock=unexpected, sleep=unexpected, is_open=unexpected, finish=unexpected
    )
    assert result.disposition is ReturnDisposition.MANUAL_RETURN
    assert not result.check_reserved and not result.check_attempted
    assert not result.push_reserved and not result.push_attempted
    assert result.observation is result.receipt is result.recorded is None


def test_sleep_is_bounded_and_early_interruption_preserves_the_original_deadline():
    clock, ledger = FakeClock(0), FixtureLedger()

    def early_sleep(seconds):
        if not clock.sleeps:
            clock.sleeps.append(seconds)
            clock.current_ns += 5 * SECOND_NS
            raise InterruptedError
        clock.sleep(seconds)

    def at_due(cycle, *, timeout_ms):
        assert clock.current_ns == cycle.deadline_ns
        return ledger.status(cycle, timeout_ms=timeout_ms)

    result = invoke(clock, ledger, sleep=early_sleep, check_parent=at_due)
    assert clock.sleeps == [60, 60, 60, 25]
    assert ledger.calls == [
        ("begin-check", CYCLE),
        ("status", CYCLE, 0),
        ("reserve-push", CYCLE),
        ("send", CYCLE, IDLE),
        ("finish", CYCLE, ReturnDisposition.PUSH_DELIVERED),
    ]
    assert result.disposition is ReturnDisposition.PUSH_DELIVERED and result.recorded
    assert result.check_reserved and result.check_attempted and result.observation is IDLE
    assert result.push_reserved and result.push_attempted
    assert result.receipt == PushReceipt(PushState.DELIVERED, "fixture-receipt")


def test_already_due_does_not_sleep_and_guardless_status_remains_manual():
    clock, ledger = FakeClock(CYCLE.deadline_ns + 1), FixtureLedger()
    result = invoke(clock, ledger, sleep=unexpected, send_guarded=None, reserve_push=unexpected)
    assert result.disposition is ReturnDisposition.MANUAL_RETURN
    assert result.check_attempted and result.observation is IDLE
    assert not result.push_reserved and not result.push_attempted
    assert ledger.calls == [
        ("begin-check", CYCLE),
        ("status", CYCLE, 0),
        ("finish", CYCLE, ReturnDisposition.MANUAL_RETURN),
    ]


def test_sleep_overrun_expires_without_consuming_the_due_check():
    clock, ledger = FakeClock(CYCLE.deadline_ns - SECOND_NS), FixtureLedger()

    def overrun(seconds):
        assert seconds == 1
        clock.current_ns = CYCLE.expires_ns

    result = invoke(clock, ledger, sleep=overrun)
    assert result.disposition is ReturnDisposition.EXPIRED
    assert not result.check_attempted and not result.push_attempted
    assert ledger.calls == [("finish", CYCLE, ReturnDisposition.EXPIRED)]


@pytest.mark.parametrize("change", ["boot", "source", "regress"])
def test_interrupted_clock_identity_or_regression_cannot_extend_wait(change):
    clock, ledger = FakeClock(1), FixtureLedger()

    def changed_sleep(seconds):
        if change == "boot":
            clock.boot = "rebooted"
        elif change == "source":
            clock.source = "other-clock"
        else:
            clock.current_ns = 0
        raise InterruptedError

    result = invoke(clock, ledger, sleep=changed_sleep)
    assert result.disposition is ReturnDisposition.CLOCK_CHANGED
    assert not result.check_reserved and not result.push_attempted
    assert ledger.calls == [("finish", CYCLE, ReturnDisposition.CLOCK_CHANGED)]


def test_closed_cycle_at_sleep_boundary_ends_without_overwriting_parent_disposition():
    clock, ledger = FakeClock(0), FixtureLedger()
    boundaries = []

    def is_open(cycle):
        assert cycle is CYCLE
        boundaries.append(clock.current_ns)
        return clock.current_ns < 60 * SECOND_NS

    result = invoke(clock, ledger, is_open=is_open)
    assert clock.sleeps == [60] and boundaries == [0, 60 * SECOND_NS]
    assert result.disposition is ReturnDisposition.CLOSED and result.recorded is None
    assert not result.check_attempted and not ledger.calls


def test_frozen_review_is_bounded_to_one_callback_outside_original_margin():
    clock, ledger = (
        FakeClock(CYCLE.deadline_ns - DEFAULT_REVIEW_MARGIN_NS - 2 * SECOND_NS),
        FixtureLedger(),
    )
    budgets = []

    def review(cycle, budget_ns):
        assert cycle is CYCLE
        budgets.append(budget_ns)
        clock.current_ns += budget_ns

    result = invoke(clock, ledger, review_frozen=review)
    assert budgets == [2 * SECOND_NS]
    assert clock.sleeps == [10] and result.disposition is ReturnDisposition.PUSH_DELIVERED
    inside = FakeClock(CYCLE.deadline_ns - DEFAULT_REVIEW_MARGIN_NS)
    assert frozen_review_budget_ns(CYCLE, inside.read()) == 0
    invoke(inside, FixtureLedger(), review_frozen=unexpected)


@pytest.mark.parametrize(
    ("observation", "expected"),
    [
        (replace(IDLE, state=ParentState.BUSY), ReturnDisposition.PARENT_BUSY),
        (replace(IDLE, state=ParentState.DENIED), ReturnDisposition.CHECK_DENIED),
        (replace(IDLE, state=ParentState.UNAVAILABLE), ReturnDisposition.PARENT_UNAVAILABLE),
        (replace(IDLE, state=ParentState.UNKNOWN), ReturnDisposition.CHECK_UNKNOWN),
        (replace(IDLE, endpoint=None), ReturnDisposition.PARENT_UNAVAILABLE),
        (replace(IDLE, parent_id="successor"), ReturnDisposition.PARENT_STALE),
        (replace(IDLE, lineage="other-lineage"), ReturnDisposition.PARENT_STALE),
        (replace(IDLE, epoch=2), ReturnDisposition.PARENT_STALE),
    ],
)
def test_busy_denied_unavailable_or_mismatched_parent_has_no_push_reservation(
    observation, expected
):
    clock, ledger = FakeClock(CYCLE.deadline_ns), FixtureLedger()
    result = invoke(
        clock,
        ledger,
        check_parent=lambda cycle, *, timeout_ms: observation,
        reserve_push=unexpected,
        send_guarded=unexpected,
    )
    assert result.disposition is expected and result.observation == observation
    assert result.check_attempted and not result.push_reserved and not result.push_attempted


@pytest.mark.parametrize("stage", ["check-reserve", "check-return", "push-reserve"])
def test_expiry_between_observation_and_effect_prevents_a_late_call(stage):
    clock, ledger = FakeClock(CYCLE.deadline_ns), FixtureLedger()

    def begin(cycle):
        reserved = ledger.begin_check(cycle)
        if stage == "check-reserve":
            clock.current_ns = CYCLE.expires_ns
        return reserved

    def status(cycle, *, timeout_ms):
        observation = ledger.status(cycle, timeout_ms=timeout_ms)
        if stage == "check-return":
            clock.current_ns = CYCLE.expires_ns
        return observation

    def reserve(cycle):
        reserved = ledger.reserve_push(cycle)
        clock.current_ns = CYCLE.expires_ns
        return reserved

    result = invoke(
        clock,
        ledger,
        begin_check=begin,
        check_parent=status,
        reserve_push=reserve,
        send_guarded=unexpected,
    )
    assert result.disposition is ReturnDisposition.EXPIRED
    assert result.check_reserved and not result.push_attempted
    assert result.check_attempted is (stage != "check-reserve")
    assert result.push_reserved is (stage == "push-reserve")


def test_guard_must_reject_human_turn_started_after_idle_check():
    clock, ledger = FakeClock(CYCLE.deadline_ns), FixtureLedger()
    called = []

    def guarded(cycle, observation):
        called.append((cycle, observation))
        return PushReceipt(PushState.BUSY)

    result = invoke(clock, ledger, send_guarded=guarded)
    assert result.disposition is ReturnDisposition.PUSH_BUSY and result.push_attempted
    again = invoke(clock, ledger, check_parent=unexpected, send_guarded=unexpected)
    assert again.disposition is ReturnDisposition.CHECK_HELD and again.recorded is None
    assert called == [(CYCLE, IDLE)]


def test_declined_push_reservation_cannot_send_or_record_a_new_disposition():
    clock, ledger = FakeClock(CYCLE.deadline_ns), FixtureLedger(push_reserved=True)
    result = invoke(clock, ledger, send_guarded=unexpected)
    assert result.disposition is ReturnDisposition.PUSH_HELD
    assert result.observation == IDLE and not result.push_reserved and result.recorded is None
    assert not any(call[0] == "finish" for call in ledger.calls)


def test_parent_closure_after_push_reservation_suppresses_external_delivery():
    clock, ledger = FakeClock(CYCLE.deadline_ns), FixtureLedger()

    def reserve(cycle):
        assert ledger.reserve_push(cycle)
        ledger.closed = True
        return True

    result = invoke(
        clock,
        ledger,
        reserve_push=reserve,
        is_open=lambda cycle: not ledger.closed,
        send_guarded=unexpected,
    )
    assert result.disposition is ReturnDisposition.CLOSED
    assert result.push_reserved and not result.push_attempted
    assert result.recorded is None
    assert not any(call[0] == "finish" for call in ledger.calls)


@pytest.mark.parametrize("stage", ["check", "push"])
def test_lost_reservation_receipt_is_unresolved_and_cannot_authorize_the_external_call(stage):
    clock, ledger = FakeClock(CYCLE.deadline_ns), FixtureLedger()

    def lost_reply(cycle):
        reserve = ledger.begin_check if stage == "check" else ledger.reserve_push
        assert reserve(cycle)
        raise TimeoutError("fixture reservation acknowledgment missing")

    overrides = (
        {"begin_check": lost_reply, "check_parent": unexpected}
        if stage == "check"
        else {
            "reserve_push": lost_reply,
            "send_guarded": unexpected,
        }
    )
    result = invoke(clock, ledger, **overrides)
    expected = (
        ReturnDisposition.CHECK_UNKNOWN if stage == "check" else ReturnDisposition.PUSH_UNKNOWN
    )
    assert result.disposition is expected and result.recorded is None
    assert not result.push_attempted
    assert not any(call[0] == "finish" for call in ledger.calls)
    resumed = invoke(clock, ledger, check_parent=unexpected, send_guarded=unexpected)
    assert resumed.disposition is ReturnDisposition.CHECK_HELD


class SimulatedCrash(BaseException):
    """An interruption before a receipt can be persisted."""


@pytest.mark.parametrize("stage", ["check", "push"])
def test_crash_after_reservation_never_retries_either_external_operation(stage):
    clock, ledger = FakeClock(CYCLE.deadline_ns), FixtureLedger()

    def crash(*args, **kwargs):
        raise SimulatedCrash

    with pytest.raises(SimulatedCrash):
        invoke(clock, ledger, **{("check_parent" if stage == "check" else "send_guarded"): crash})
    assert ledger.check_reserved and ledger.push_reserved is (stage == "push")
    assert not any(call[0] == "finish" for call in ledger.calls)
    again = invoke(
        clock, ledger, check_parent=unexpected, reserve_push=unexpected, send_guarded=unexpected
    )
    assert again.disposition is ReturnDisposition.CHECK_HELD


@pytest.mark.parametrize("stage", ["check", "push"])
def test_ambiguous_external_result_is_recorded_against_the_original_attempt(stage):
    clock, ledger = FakeClock(CYCLE.deadline_ns), FixtureLedger()

    def timeout(*args, **kwargs):
        raise TimeoutError("fixture response missing")

    result = invoke(
        clock, ledger, **{("check_parent" if stage == "check" else "send_guarded"): timeout}
    )
    expected = (
        ReturnDisposition.CHECK_UNKNOWN if stage == "check" else ReturnDisposition.PUSH_UNKNOWN
    )
    assert result.disposition is expected and result.recorded
    assert result.check_attempted and result.push_attempted is (stage == "push")
    assert ledger.calls[-1] == ("finish", CYCLE, expected)


def test_receipt_record_failure_preserves_observed_delivery_and_suppresses_replays():
    clock, ledger = FakeClock(CYCLE.deadline_ns), FixtureLedger()
    records = []

    def fail_record(cycle, disposition):
        records.append((cycle, disposition))
        raise TimeoutError("durable receipt recording is unresolved")

    result = invoke(clock, ledger, finish=fail_record)
    assert result.disposition is ReturnDisposition.PUSH_DELIVERED and not result.recorded
    assert result.receipt == PushReceipt(PushState.DELIVERED, "fixture-receipt")
    assert records == [(CYCLE, ReturnDisposition.PUSH_DELIVERED)]
    again = invoke(
        clock, ledger, check_parent=unexpected, send_guarded=unexpected, finish=unexpected
    )
    assert again.disposition is ReturnDisposition.CHECK_HELD


def test_optional_review_failure_preserves_the_due_check_and_return():
    def failed_review(cycle, budget):
        raise ValueError("fixture review stopped")

    clock, ledger = FakeClock(0), FixtureLedger()
    result = invoke(clock, ledger, review_frozen=failed_review)
    assert clock.current_ns == CYCLE.deadline_ns
    assert result.disposition == ReturnDisposition.PUSH_DELIVERED


@pytest.mark.parametrize("receipt_id", [None, "", " "])
def test_delivered_without_a_reference_holds_the_original_attempt(receipt_id):
    clock, ledger = FakeClock(CYCLE.deadline_ns), FixtureLedger()
    result = invoke(
        clock, ledger, send_guarded=lambda cycle, obs: PushReceipt(PushState.DELIVERED, receipt_id)
    )
    assert result.disposition == ReturnDisposition.PUSH_UNKNOWN
    assert result.push_attempted and result.receipt is None
    assert invoke(clock, ledger).disposition == ReturnDisposition.CHECK_HELD
