from dataclasses import replace

import pytest

from harness import dispatch, mail, return_clock, store, waits
from harness.config import compile_config, preset_files

CLOCK = {"clock": "monotonic_ns", "boot": "boot-1", "now": 150}
RESULT = waits.OwnedResult("engine", "session", "fixture-handle", "running")


def prepare(db, root, *, assigned=True):
    packet = waits.prepare(
        db,
        root,
        root.thread + "-reviewer",
        replace(RESULT, parent=root.thread),
        clock=CLOCK["clock"],
        boot=CLOCK["boot"],
        deadline=100,
        expires=200,
    )
    if assigned:
        waits.assigned(db, root, packet["id"], packet["owner"], "native-assignment")
    return packet["id"]


def test_one_assignment_and_recover_unknown_at_original_handle(active):
    db, _, root, peer = active
    cycle = prepare(db, root, assigned=False)
    with pytest.raises(store.StateConflict):
        prepare(db, root)
    with pytest.raises(store.StateConflict):
        waits.assigned(db, peer, cycle, "engine-reviewer", "misdirected")
    assert not waits.begin_check(db, root, cycle, "engine-reviewer", **CLOCK)
    assert waits.pending(db)[0]["phase"] == "assignment-unknown"
    waits.record_turn(db, root, cycle, "manual")
    for changed, first in (
        (replace(RESULT, parent="review"), True),
        (replace(RESULT, reference="other"), True),
        (RESULT, False),
    ):
        with pytest.raises(store.StateConflict):
            waits.inspected(db, root, cycle, changed, turn="manual", first_action=first)
    waits.inspected(
        db, root, cycle, replace(RESULT, status="completed"), turn="manual", first_action=True
    )
    assert not waits.pending(db)
    assert waits.packet(db, cycle)["pushed"] == 0
    assert prepare(db, root) != cycle


@pytest.mark.parametrize(
    "phase,receipt,accepted",
    [
        ("awaiting-inspection", None, False),
        ("awaiting-inspection", {"state": "delivered", "id": "opaque"}, False),
        ("awaiting-inspection", {"state": "unknown", "native_turn": "return"}, False),
        ("withdrawn", {"state": "delivered", "native_turn": "return"}, False),
        ("push-unknown", {"state": "delivered", "id": "return", "native_turn": "return"}, True),
    ],
)
def test_report_requires_matching_dispatch_receipt_even_if_a_turn_is_recorded(
    active, phase, receipt, accepted
):
    db, _, root, peer = active
    cycle = prepare(db, root)
    db.execute(
        "UPDATE waits SET turn='return',phase=?,checked=1,pushed=1,push_receipt=? WHERE id=?",
        (phase, store.encoded(receipt) if receipt else None, cycle),
    )
    with pytest.raises(store.StateConflict):
        waits.reported(db, peer, cycle, RESULT, turn="return")
    if accepted:
        waits.reported(db, root, cycle, RESULT, turn="return")
        waits.finish(db, root, cycle, "engine-reviewer", "push-delivered")
        assert waits.open_for(db, root) is None
    else:
        with pytest.raises(store.StateConflict):
            waits.reported(db, root, cycle, RESULT, turn="return")
        assert waits.open_for(db, root)["inspection"] is None


def test_parent_turn_between_check_and_reservation_fences_return(active):
    db, _, root, _ = active
    cycle = prepare(db, root)
    child = "engine-reviewer"
    assert not waits.begin_check(db, root, cycle, child, **{**CLOCK, "now": 99})
    assert waits.begin_check(db, root, cycle, child, **CLOCK)
    assert not waits.begin_check(db, root, cycle, child, **CLOCK)
    waits.record_turn(db, root, cycle, "operator")
    assert not waits.reserve_push(db, root, cycle, child, **CLOCK)
    waits.finish(db, root, cycle, child, "parent-busy")
    assert waits.packet(db, cycle)["phase"] == "awaiting-inspection"
    waits.inspected(db, root, cycle, RESULT, turn="operator", first_action=True)


def test_reserved_push_is_consumed_even_without_receipt(active):
    db, _, root, _ = active
    cycle = prepare(db, root)
    assert waits.begin_check(db, root, cycle, "engine-reviewer", **CLOCK)
    waits.record_check(
        db,
        root,
        cycle,
        "engine-reviewer",
        return_clock.ParentCheck(
            root.thread, root.lineage, root.epoch, return_clock.ParentState.IDLE, "fixture"
        ),
    )
    assert not waits.reserve_push(db, root, cycle, "engine-reviewer", **{**CLOCK, "boot": "new"})
    assert waits.reserve_push(db, root, cycle, "engine-reviewer", **CLOCK)
    assert not waits.reserve_push(db, root, cycle, "engine-reviewer", **CLOCK)
    with pytest.raises(store.StateConflict):
        waits.offer_transfer(db, root, cycle, "engine-reviewer", "engine-relay")
    waits.record_turn(db, root, cycle, "return")
    waits.inspected(db, root, cycle, RESULT, turn="return", first_action=True)
    waits.finish(db, root, cycle, "engine-reviewer", "push-unknown")
    assert waits.packet(db, cycle)["phase"] == "closed"
    assert waits.packet(db, cycle)["checked"] == waits.packet(db, cycle)["pushed"] == 1


@pytest.mark.parametrize("active_turn", ["human-turn", None])
def test_peer_notice_reservation_respects_outstanding_parent_wait(bound_team, active_turn):
    directory, root, peer = bound_team
    with store.connect(directory, "team") as db:
        cycle = prepare(db, root)
        envelope = mail.publish(db, directory, peer, to="engine", kind="question", body={})
    state = dispatch.EndpointState.BUSY if active_turn else dispatch.EndpointState.IDLE
    endpoint = dispatch.NoticeEndpoint(root.thread, root.epoch, state, active_turn)
    channel = dispatch.PeerChannel(
        endpoint, lambda *_: pytest.fail("open WAIT received mail input")
    )
    result = mail.notify_published(
        lambda: store.connect(directory, "team"), peer, envelope, lambda _: channel
    )
    assert result.outcome is dispatch.NoticeOutcome.NOT_RESERVED
    with store.connect(directory, "team", readonly=True) as db:
        assert db.execute("SELECT COUNT(*) FROM delivery_attempts").fetchone()[0] == 0
        assert waits.packet(db, cycle)["pushed"] == 0
        assert mail.inbox(db, "engine")[0]["status"] == "pending"


@pytest.mark.parametrize("outcome", ["delivered", "rejected", "ambiguous"])
def test_in_flight_peer_notice_fences_wait_until_delivery_settles(bound_team, outcome):
    directory, root, peer = bound_team
    with store.connect(directory, "team") as db:
        envelope = mail.publish(db, directory, peer, to="engine", kind="question", body={})
    endpoint = dispatch.NoticeEndpoint(root.thread, root.epoch, dispatch.EndpointState.BUSY, "turn")
    refused = []

    def rpc(method, params):
        # Pause between the committed notice reservation and the host's acceptance.
        with store.connect(directory, "team") as competing:
            with pytest.raises(store.UnresolvedEffect, match="settled delivery"):
                prepare(competing, root)
            assert waits.open_for(competing, root) is None
            refused.append(root.thread)
        if outcome == "rejected":
            raise dispatch.PeerInputRefused()
        return {"turnId": "turn" if outcome == "delivered" else "mismatched"}

    notice = mail.notify_published(
        lambda: store.connect(directory, "team"),
        peer,
        envelope,
        lambda _: dispatch.PeerChannel(endpoint, rpc),
    )
    assert refused == [root.thread]
    assert notice.outcome.value == outcome
    with store.connect(directory, "team") as db:
        if outcome != "ambiguous":
            assert prepare(db, root)
        else:
            with pytest.raises(store.UnresolvedEffect):
                prepare(db, root)
        assert mail.inbox(db, "engine")[0]["status"] == "pending"


@pytest.mark.parametrize("seat", ["engine", "review"])
def test_mail_respects_real_wait_until_original_inspection(active, seat):
    db, directory, engine, review = active
    root, peer = (engine, review) if seat == "engine" else (review, engine)
    cycle = prepare(db, root)
    mail.publish(db, directory, peer, to=seat, kind="work", body={})
    observed = [
        dispatch.ChildBinding(
            r["child"],
            root.thread,
            root.epoch,
            r["slot"],
            r["role"],
            frozenset({"peer-mail"}),
            dispatch.ChildState.READY,
        )
        for r in db.execute("SELECT * FROM child_bindings WHERE parent=?", (root.thread,))
    ]

    def take():
        return mail.boundary(db, root, 180, observe=lambda: observed)

    waits.finish(db, root, cycle, seat + "-reviewer", "manual-return")
    result = take()
    if seat == "review":
        assert result.claims[0]["owner"] == "review-relay"
    else:
        assert result.status == "no-eligible-handler"
    waits.record_turn(db, root, cycle, "manual")
    waits.inspected(db, root, cycle, replace(RESULT, parent=seat), turn="manual", first_action=True)
    if seat == "engine":
        assert take().claims[0]["owner"] == "engine-reviewer"


@pytest.mark.parametrize("withdrawn", [False, True])
def test_opt_in_sibling_transfer_requires_exact_acknowledgment(active, withdrawn):
    db, _, _, review = active
    files = preset_files("small-team")
    files["team.toml"] = files["team.toml"].replace(
        "[roles.integrator]", "[roles.integrator]\nsibling_wait_transfer = true"
    )
    role = compile_config(files)["roots"]["review"]
    db.execute(
        "UPDATE launch_specs SET spec=? WHERE intent=(SELECT id FROM launch_intents WHERE lineage=?)",
        (store.encoded(role), review.lineage),
    )
    cycle = prepare(db, review)
    waits.offer_transfer(db, review, cycle, "review-reviewer", "review-relay")
    row = waits.packet(db, cycle)
    assert row["phase"] == "transfer-unknown" and row["owner"] == "review-reviewer"
    assert not waits.begin_check(db, review, cycle, "review-reviewer", **CLOCK)
    with pytest.raises(store.StateConflict):
        waits.accept_transfer(db, review, cycle, "engine-reviewer", **CLOCK)
    if withdrawn:
        waits.withdraw(db, review, cycle)
    waits.accept_transfer(db, review, cycle, "review-relay", **CLOCK)
    row = waits.packet(db, cycle)
    assert (row["deadline"], row["expires"], row["owner"], row["pushed"]) == (
        100,
        200,
        "review-relay",
        0,
    )
    assert not waits.begin_check(db, review, cycle, "review-reviewer", **CLOCK)
    assert row["phase"] == ("withdrawn" if withdrawn else "armed")
    assert waits.begin_check(db, review, cycle, "review-relay", **CLOCK) is not withdrawn


@pytest.mark.parametrize("mode", ["manual", "guard-busy", "delivered", "lost", "wrong-endpoint"])
def test_persisted_return_bridge_releases_writer_lock_at_native_boundaries(bound_team, mode):
    directory, root, _ = bound_team

    def connect():
        return store.connect(directory, "team")

    with connect() as db:
        cycle = prepare(db, root)
    calls = []

    def check(original, *, timeout_ms):
        with connect() as db:
            assert waits.packet(db, cycle)["checked"] == 1
        calls.append("check")
        assert timeout_ms == 0
        return return_clock.ParentCheck(
            root.thread,
            root.lineage,
            1,
            return_clock.ParentState.IDLE,
            "other" if mode == "wrong-endpoint" else "fixture",
        )

    def guarded(original, observed):
        with connect() as db:
            assert waits.packet(db, cycle)["pushed"] == 1
        calls.append("send")
        if mode == "lost":
            raise OSError("fixture receipt was lost")
        return return_clock.PushReceipt(
            return_clock.PushState.BUSY
            if mode == "guard-busy"
            else return_clock.PushState.DELIVERED,
            "fixture-receipt",
        )

    def nosleep(seconds):
        pytest.fail("cycle already due")

    result = waits.run_cycle(
        connect,
        root,
        cycle,
        "engine-reviewer",
        read_clock=lambda: return_clock.ClockReading("monotonic_ns", "boot-1", 150),
        sleep=nosleep,
        check_parent=None if mode == "manual" else check,
        send_guarded=guarded,
    )
    expected = {
        "manual": "manual-return",
        "guard-busy": "push-busy",
        "lost": "push-unknown",
        "delivered": "push-delivered",
        "wrong-endpoint": "parent-stale",
    }
    assert result.disposition == expected[mode]
    with connect() as db:
        row = waits.packet(db, cycle)
        assert row["checked"] == calls.count("check") and row["pushed"] == calls.count("send")
        assert row["pushed"] == int(mode in {"lost", "guard-busy", "delivered"})
        assert (row["push_receipt"] is not None) == (mode in {"guard-busy", "delivered"})
        assert waits.mail_owner(db, root) == "engine-reviewer"
        waits.record_turn(db, root, cycle, "return-turn")
        waits.inspected(
            db,
            root,
            cycle,
            replace(RESULT, status="completed"),
            turn="return-turn",
            first_action=True,
        )
        assert waits.mail_owner(db, root) is None
    with pytest.raises(store.StateConflict):
        waits.run_cycle(connect, root, cycle, "engine-reviewer", read_clock=None, sleep=None)


def test_missing_effective_wait_duty_holds_assignment(active):
    db, _, root, _ = active
    db.execute("DELETE FROM child_duties WHERE child=? AND duty='wait-owner'", ("engine-reviewer",))
    with pytest.raises(store.StateConflict):
        prepare(db, root)
    assert waits.pending(db) == []


def test_manual_fallback_anchors_original_future_deadline_without_native_check(bound_team):
    directory, root, _ = bound_team

    def connect():
        return store.connect(directory, "team")

    with connect() as db:
        packet = waits.prepare(
            db,
            root,
            "engine-reviewer",
            RESULT,
            clock="monotonic_ns",
            boot="fixture",
            deadline=90 * 10**9,
            expires=120 * 10**9,
        )
        cycle = packet["id"]
        waits.assigned(db, root, cycle, "engine-reviewer", "assignment")
    now = 0
    sleeps = []

    def sleep(seconds):
        nonlocal now
        with connect() as db:
            assert waits.packet(db, cycle)["phase"] == "armed"
        sleeps.append(seconds)
        now += int(seconds * 10**9)

    result = waits.run_cycle(
        connect,
        root,
        cycle,
        "engine-reviewer",
        sleep=sleep,
        read_clock=lambda: return_clock.ClockReading("monotonic_ns", "fixture", now),
    )
    assert sleeps == [60, 30]
    assert result.disposition == "manual-return" and result.recorded and not result.check_attempted
    with connect() as db:
        assert waits.packet(db, cycle)["phase"] == "awaiting-inspection"


def test_state_scoped_grant_survives_elapsed_time_only_for_its_original_owner(bound_team):
    directory, root, _ = bound_team
    child = "engine-reviewer"
    with store.connect(directory, "team") as db:
        packet = waits.prepare(
            db, root, child, RESULT, clock="monotonic_ns", boot="boot-1", deadline=10
        )
        assert packet["expires"] is None
        cycle = packet["id"]
        waits.assigned(db, root, cycle, child, "native-assignment")

    def connect():
        return store.connect(directory, "team")

    now = 10**17
    observation = return_clock.ParentCheck(
        root.thread, root.lineage, root.epoch, return_clock.ParentState.IDLE, "fixture"
    )
    calls = []

    def send(original, parent):
        assert original.expires_ns is None and original.job_id == RESULT.reference
        calls.append(original.cycle_id)
        return return_clock.PushReceipt(return_clock.PushState.DELIVERED, "one-receipt")

    with connect() as db:
        assert waits.open_for(db, root)["expires"] is None
        assert not waits.begin_check(db, root, cycle, child, **{**CLOCK, "now": 9})
        assert not waits.begin_check(
            db, root, cycle, child, **{**CLOCK, "now": now, "boot": "next"}
        )
    result = waits.run_cycle(
        connect,
        root,
        cycle,
        child,
        read_clock=lambda: return_clock.ClockReading("monotonic_ns", "boot-1", now),
        sleep=lambda seconds: pytest.fail("already due"),
        check_parent=lambda original, *, timeout_ms: observation,
        send_guarded=send,
    )
    assert result.disposition == return_clock.ReturnDisposition.PUSH_DELIVERED
    assert calls == [cycle]
    with connect() as db:
        assert not waits.reserve_push(db, root, cycle, child, **{**CLOCK, "now": now})
        assert waits.packet(db, cycle)["pushed"] == 1


@pytest.mark.parametrize("already_reserved", [False, True])
def test_withdraw_leaves_ownership_and_any_inflight_attempt_visible(active, already_reserved):
    db, _, root, peer = active
    child = "engine-reviewer"
    cycle = prepare(db, root)
    assert waits.begin_check(db, root, cycle, child, **CLOCK)
    waits.record_check(
        db,
        root,
        cycle,
        child,
        return_clock.ParentCheck(
            root.thread, root.lineage, root.epoch, return_clock.ParentState.IDLE, "fixture"
        ),
    )
    if already_reserved:
        assert waits.reserve_push(db, root, cycle, child, **CLOCK)
    with pytest.raises(store.StateConflict):
        waits.withdraw(db, peer, cycle)
    row = waits.withdraw(db, root, cycle)
    assert row["phase"] == "withdrawn" and row["pushed"] == int(already_reserved)
    assert waits.withdraw(db, root, cycle) == row
    assert not waits.reserve_push(db, root, cycle, child, **CLOCK)
    if already_reserved:
        waits.finish(db, root, cycle, child, "push-unknown")
        assert waits.packet(db, cycle)["phase"] == "withdrawn"
    assert waits.open_for(db, root)["job"] == RESULT.reference
    waits.record_turn(db, root, cycle, "manual")
    waits.inspected(
        db, root, cycle, replace(RESULT, status="completed"), turn="manual", first_action=True
    )
    assert waits.withdraw(db, root, cycle)["phase"] == "closed"


@pytest.mark.parametrize("inspected", [False, True])
def test_late_assignment_receipt_reconciles_without_rearming(active, inspected):
    db, _, root, _ = active
    cycle = prepare(db, root, assigned=False)
    waits.withdraw(db, root, cycle)
    if inspected:
        waits.record_turn(db, root, cycle, "manual")
        waits.inspected(db, root, cycle, RESULT, turn="manual", first_action=True)
    with pytest.raises(store.StateConflict):
        waits.assigned(db, root, cycle, "wrong-reviewer", "native-receipt")
    waits.assigned(db, root, cycle, "engine-reviewer", "native-receipt")
    row = waits.packet(db, cycle)
    assert row["assignment"] == "native-receipt"
    assert row["phase"] == ("closed" if inspected else "withdrawn")
    assert not waits.begin_check(db, root, cycle, "engine-reviewer", **CLOCK)
