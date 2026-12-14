"""Correlate native WAIT assignments, guarded returns, and owned result inspections."""

import json
import sqlite3
from dataclasses import dataclass

from . import return_clock, store

# All timed grants store a positive cutoff strictly after their nonnegative due time.
# The existing NOT NULL ledger can represent an absent cutoff with zero. Older
# clients consider that value already expired, including when rolling back.
_NO_CUTOFF = 0


@dataclass(frozen=True)
class OwnedResult:
    parent: str
    kind: str
    reference: str
    status: str


def _current(db, root):
    row = db.execute(
        """SELECT g.native_thread,s.spec FROM lineages l JOIN generations g
        ON g.lineage=l.id AND g.epoch=l.epoch JOIN launch_intents i ON i.lineage=l.id AND i.epoch=l.epoch
        LEFT JOIN launch_specs s ON s.intent=i.id WHERE l.id=? AND l.epoch=? AND l.retired=0
        AND g.phase='active' AND g.native_thread=?""",
        (root.lineage, root.epoch, root.thread),
    ).fetchone()
    if row is None:
        raise store.StateConflict("The WAIT requires the current verified native parent.")
    return json.loads(row["spec"] or "{}")


def _child(db, root, child):
    return db.execute(
        """SELECT * FROM child_bindings WHERE child=? AND parent=? AND lineage=? AND epoch=?""",
        (child, root.thread, root.lineage, root.epoch),
    ).fetchone()


def _has_duty(db, child, duty):
    return bool(
        db.execute("SELECT 1 FROM child_duties WHERE child=? AND duty=?", (child, duty)).fetchone()
    )


def prepare(
    db,
    root,
    child,
    result,
    *,
    clock,
    boot,
    deadline,
    expires=None,
    cycle_id=None,
    continuation=None,
    delivery=None,
):
    """Prepare one native assignment. A missing cutoff leaves eligibility tied to cycle state."""
    if (
        result.parent != root.thread
        or result.status != "running"
        or result.kind not in ("session", "job")
    ):
        raise store.StateConflict("Only this parent's running result can receive a WAIT.")
    if not all(isinstance(v, str) and 0 < len(v) <= 256 for v in (clock, boot, result.reference)):
        raise ValueError("WAIT requires bounded clock, boot and result references.")
    if type(deadline) is not int or not 0 <= deadline < 2**63:
        raise ValueError("The WAIT requires a nonnegative monotonic due time.")
    if expires is not None and (type(expires) is not int or not deadline < expires < 2**63):
        raise ValueError("The original deadline must precede expiry.")
    with store.transaction(db):
        spec = _current(db, root)
        pending_notice = db.execute(
            """SELECT d.id FROM messages m JOIN delivery_attempts d ON d.message=m.id
               WHERE m.recipient=? AND d.parent=? AND d.epoch=?
               AND d.outcome IN ('unknown','ambiguous') LIMIT 1""",
            (root.lineage, root.thread, root.epoch),
        ).fetchone()
        if pending_notice:
            raise store.UnresolvedEffect(
                f"Peer notice {pending_notice['id']} has no settled delivery result for this parent."
            )
        binding = _child(db, root, child)
        reviewer = spec.get("slots", {}).get("reviewer", {})
        if (
            not binding
            or not _has_duty(db, child, "wait-owner")
            or binding["slot"] != "reviewer"
            or not all(binding[k] == reviewer.get(k) for k in ("role", "model", "effort"))
        ):
            raise store.StateConflict("Assign this WAIT to the verified default reviewer.")
        cycle_id = cycle_id or store.new_id()
        try:
            db.execute(
                """INSERT INTO waits(id,lineage,epoch,parent,original_child,owner,job_kind,job,
                clock,boot,deadline,expires,phase,transfer_allowed)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'assignment-unknown',?)""",
                (
                    cycle_id,
                    root.lineage,
                    root.epoch,
                    root.thread,
                    child,
                    child,
                    result.kind,
                    result.reference,
                    clock,
                    boot,
                    deadline,
                    _NO_CUTOFF if expires is None else expires,
                    int(spec.get("sibling_wait_transfer") is True),
                ),
            )
        except sqlite3.IntegrityError as error:
            raise store.StateConflict(
                "This cycle or parent already has a reserved WAIT."
            ) from error
        if delivery is not None:
            if (
                spec.get("wait_policy") not in ("auto", "open")
                or delivery["mode"] not in ("open", "native")
                or spec["wait_policy"] == "open"
                and delivery["mode"] != "open"
                or result.kind != "session"
                or expires is None
            ):
                raise store.StateConflict("Missing managed timer enrollment.")
            db.execute(
                "UPDATE waits SET transfer_allowed=0,check_result=? WHERE id=?",
                (store.encoded(delivery), cycle_id),
            )
        if continuation is not None:
            from . import lanes

            lanes.continuation(db, root, cycle=cycle_id, **continuation)
        store.event(db, "wait-prepared", root.lineage, root.epoch, {"cycle": cycle_id})
        return packet(db, cycle_id)


def packet(db, cycle):
    row = db.execute("SELECT * FROM waits WHERE id=?", (cycle,)).fetchone()
    if row is None:
        raise store.StateConflict("Unknown WAIT cycle.")
    return _decode_wait(row)


def _decode_wait(row):
    result = dict(row)
    if result["expires"] == _NO_CUTOFF:
        result["expires"] = None
    return result


def _bound(db, root, cycle):
    _current(db, root)
    row = packet(db, cycle)
    if (row["lineage"], row["epoch"], row["parent"]) != (root.lineage, root.epoch, root.thread):
        raise store.StateConflict("The cycle belongs to a different parent generation.")
    return row


def assigned(db, root, cycle, child, receipt):
    if not isinstance(receipt, str) or not 0 < len(receipt) <= 256:
        raise ValueError("A direct native assignment requires a bounded receipt.")
    with store.transaction(db):
        row = _bound(db, root, cycle)
        if (
            row["phase"] not in {"assignment-unknown", "withdrawn", "closed"}
            or row["assignment"] is not None
            or row["check_result"] is not None
            or row["original_child"] != child
            or row["owner"] != child
        ):
            raise store.StateConflict("The original WAIT assignment has already been consumed.")
        phase = "armed" if row["phase"] == "assignment-unknown" else row["phase"]
        db.execute("UPDATE waits SET phase=?,assignment=? WHERE id=?", (phase, receipt, cycle))
        store.event(db, "wait-assigned", root.lineage, root.epoch, {"cycle": cycle})


def open_for(db, root):
    row = db.execute(
        "SELECT * FROM waits WHERE lineage=? AND epoch=? AND parent=? AND phase!='closed'",
        (root.lineage, root.epoch, root.thread),
    ).fetchone()
    return _decode_wait(row) if row else None


def mail_owner(db, root):
    row = open_for(db, root)
    return row["owner"] if row else None


def _due(row, child, clock, boot, now):
    return (
        type(now) is int
        and (row["owner"], row["clock"], row["boot"]) == (child, clock, boot)
        and row["deadline"] <= now
        and (row["expires"] is None or now < row["expires"])
    )


def begin_check(db, root, cycle, child, *, clock, boot, now):
    with store.transaction(db):
        row = _bound(db, root, cycle)
        if (
            row["turn"]
            or row["phase"] != "armed"
            or row["check_result"] is not None
            or row["checked"]
            or not _due(row, child, clock, boot, now)
        ):
            return False
        db.execute("UPDATE waits SET phase='checking',checked=1 WHERE id=?", (cycle,))
        store.event(db, "wait-check-reserved", root.lineage, root.epoch, {"cycle": cycle})
        return True


def record_check(db, root, cycle, child, observation):
    with store.transaction(db):
        row = _bound(db, root, cycle)
        if row["owner"] != child or not row["checked"] or row["check_result"] is not None:
            raise store.StateConflict("No fresh owner-matched check reservation.")
        if not isinstance(observation, return_clock.ParentCheck) or (
            observation.parent_id,
            observation.lineage,
            observation.epoch,
        ) != (root.thread, root.lineage, root.epoch):
            raise store.StateConflict("The due check observed a different parent.")
        db.execute(
            "UPDATE waits SET check_result=? WHERE id=?",
            (
                store.encoded({"state": observation.state.value, "endpoint": observation.endpoint}),
                cycle,
            ),
        )


def reserve_push(db, root, cycle, child, *, clock, boot, now):
    with store.transaction(db):
        row = _bound(db, root, cycle)
        if (
            row["turn"]
            or row["phase"] != "checking"
            or row["pushed"]
            or not _due(row, child, clock, boot, now)
        ):
            return False
        observation = json.loads(row["check_result"] or "{}")
        endpoint = db.execute(
            "SELECT endpoint FROM generations WHERE lineage=? AND epoch=?",
            (root.lineage, root.epoch),
        ).fetchone()[0]
        if observation.get("state") != "idle" or observation.get("endpoint") != endpoint:
            return False
        db.execute("UPDATE waits SET phase='push-unknown',pushed=1 WHERE id=?", (cycle,))
        store.event(db, "wait-push-reserved", root.lineage, root.epoch, {"cycle": cycle})
        return True


def finish(db, root, cycle, child, disposition):
    """Append the outcome even if original-parent inspection wins the receipt race."""
    disposition = return_clock.ReturnDisposition(disposition)
    if disposition in {
        return_clock.ReturnDisposition.CHECK_HELD,
        return_clock.ReturnDisposition.PUSH_HELD,
        return_clock.ReturnDisposition.CLOSED,
        return_clock.ReturnDisposition.STATE_UNKNOWN,
    }:
        raise store.StateConflict("This observation cannot settle a reserved return.")
    with store.transaction(db):
        row = _bound(db, root, cycle)
        if row["owner"] != child:
            raise store.StateConflict("Only the original check owner can report its outcome.")
        if disposition.value.startswith("push-") and not row["pushed"]:
            raise store.StateConflict("No push reservation for this receipt.")
        if row["disposition"] is not None:
            if row["disposition"] == disposition:
                return
            raise store.StateConflict("The WAIT already has a different outcome.")
        if row["phase"] not in {"armed", "checking", "push-unknown", "withdrawn", "closed"}:
            raise store.StateConflict("Reconcile the outstanding assignment or transfer.")
        db.execute(
            """UPDATE waits SET disposition=?,phase=CASE WHEN phase IN ('closed','withdrawn') THEN phase
                   ELSE 'awaiting-inspection' END WHERE id=?""",
            (disposition, cycle),
        )
        store.event(
            db,
            "wait-return-disposition",
            root.lineage,
            root.epoch,
            {"cycle": cycle, "outcome": disposition},
        )


def offer_transfer(db, root, cycle, child, target):
    with store.transaction(db):
        row = _bound(db, root, cycle)
        if (
            row["turn"]
            or not row["transfer_allowed"]
            or row["pushed"]
            or not (
                (
                    row["phase"] == "armed"
                    and not row["checked"]
                    and not _current(db, root).get("family")
                )
                or (
                    row["phase"] == "awaiting-inspection"
                    and row["checked"]
                    and row["expires"] is not None
                    and row["owner"] == row["original_child"]
                    and row["disposition"] == "parent-busy"
                    and json.loads(row["check_result"] or "{}").get("state") == "busy"
                    and _current(db, root).get("family", {}).get("transfer")
                )
            )
            or row["owner"] != child
            or row["transfer_target"]
            or target == child
        ):
            raise store.StateConflict("This WAIT has no available sibling transfer.")
        spec = _current(db, root)
        binding = _child(db, root, target)
        if spec.get("family"):
            _family_target(db, root, row, target, spec)
        if (
            not binding
            or not (
                _has_duty(db, target, "peer-mail")
                or (
                    spec.get("family", {}).get("transfer")
                    and binding["slot"] == "copilot"
                    and binding["ordinal"] == 0
                )
            )
            or binding["slot"] not in spec.get("peer_mail_handlers", [])
        ):
            raise store.StateConflict("The transfer requires a verified sibling communicator.")
        db.execute(
            "UPDATE waits SET phase='transfer-unknown',transfer_target=? WHERE id=?",
            (target, cycle),
        )
        store.event(
            db,
            "wait-transfer-offered",
            root.lineage,
            root.epoch,
            {
                "cycle": cycle,
                "source": child,
                "target": target,
                "check": row["check_result"],
                "disposition": row["disposition"],
            },
        )


def _family_target(db, root, row, target, spec):
    sibling = _child(db, root, target)
    reviewer = _child(db, root, row["original_child"])
    observed = json.loads(row["check_result"] or "{}")
    endpoint = db.execute(
        "SELECT endpoint FROM generations WHERE lineage=? AND epoch=?", (root.lineage, root.epoch)
    ).fetchone()[0]
    if not (
        spec["family"].get("transfer")
        and row["transfer_allowed"]
        and row["expires"] is not None
        and row["owner"] == row["original_child"]
        and row["checked"]
        and row["disposition"] == "parent-busy"
        and endpoint
        and observed == {"state": "busy", "endpoint": endpoint}
        and sibling
        and sibling["slot"] in spec.get("peer_mail_handlers", [])
        and (
            sibling["slot"] == "copilot"
            or sibling["slot"] == "relay"
            and "copilot" not in spec["slots"]
            and _has_duty(db, target, "peer-mail")
        )
        and all(
            actor
            and actor["slot"] == slot
            and actor["ordinal"] == 0
            and all(actor[k] == spec["slots"][slot][k] for k in ("role", "model", "effort"))
            for actor, slot in ((sibling, sibling["slot"]), (reviewer, "reviewer"))
        )
    ):
        raise store.StateConflict("Verify the original family and busy writer before transfer.")


def accept_transfer(db, root, cycle, target, *, clock, boot, now, receipt=None):
    with store.transaction(db):
        row = _bound(db, root, cycle)
        spec = _current(db, root)
        if spec.get("family"):
            _family_target(db, root, row, target, spec)
            if not (
                isinstance(receipt, dict)
                and set(receipt) == {"offer", "offer_turn", "item", "ack", "ack_turn"}
                and all(isinstance(v, str) and 0 < len(v) <= 256 for v in receipt.values())
                and len(set(receipt.values())) == 5
            ):
                raise store.StateConflict(
                    "Require the exact offer, interaction and acknowledgment."
                )
        if (
            row["phase"] not in {"transfer-unknown", "withdrawn", "closed"}
            or (row["phase"] == "transfer-unknown" and row["turn"])
            or row["pushed"]
            or (
                _current(db, root).get("family")
                and (
                    not receipt
                    or row["phase"] != "transfer-unknown"
                    or type(now) is not int
                    or now < row["deadline"]
                )
            )
            or row["owner"] == target
            or row["transfer_target"] != target
            or (clock, boot) != (row["clock"], row["boot"])
            or (row["expires"] is not None and now >= row["expires"])
            or not _child(db, root, target)
        ):
            raise store.StateConflict(
                "The sibling transfer requires its original live acknowledgment."
            )
        phase = "armed" if row["phase"] == "transfer-unknown" else row["phase"]
        if phase == "armed":
            db.execute(
                "UPDATE waits SET checked=0,check_result=NULL,disposition=NULL WHERE id=?", (cycle,)
            )
        db.execute("UPDATE waits SET phase=?,owner=? WHERE id=?", (phase, target, cycle))
        store.event(
            db,
            "wait-transfer-accepted",
            root.lineage,
            root.epoch,
            {"cycle": cycle, "receipt": receipt, "owner": target},
        )


def _timer(row):
    return bool(
        row["check_result"] and json.loads(row["check_result"]).get("mode") in ("native", "open")
    )


def withdraw(db, root, cycle):
    """End automated eligibility. Preserve the original job and any send already reserved."""
    with store.transaction(db):
        row = _bound(db, root, cycle)
        if _timer(row) and row["phase"] == "final-pending":
            raise store.StateConflict("A final may already have been sent. Do not reroute.")
        if row["phase"] not in {"withdrawn", "closed"}:
            db.execute("UPDATE waits SET phase='withdrawn' WHERE id=?", (cycle,))
            store.event(db, "wait-withdrawn", root.lineage, root.epoch, {"cycle": cycle})
        return packet(db, cycle)


def record_turn(db, root, cycle, turn):
    if not isinstance(turn, str) or not 0 < len(turn) <= 256:
        raise ValueError("Missing return turn receipt.")
    with store.transaction(db):
        row = _bound(db, root, cycle)
        if _timer(row):
            raise store.StateConflict("Only a verified reviewer final can return this cycle.")
        if row["turn"] == turn:
            return
        if row["phase"] == "closed" or row["turn"]:
            raise store.StateConflict("The WAIT already has its return turn.")
        db.execute("UPDATE waits SET turn=? WHERE id=?", (turn, cycle))
        store.event(db, "wait-turn-observed", root.lineage, root.epoch, {"cycle": cycle})


def inspected(db, root, cycle, result, *, turn, first_action):
    """The native adapter attests the turn's first operation and its original result receipt."""
    with store.transaction(db):
        row = _bound(db, root, cycle)
        if (
            _timer(row)
            or first_action is not True
            or (result.parent, result.kind, result.reference, turn)
            != (root.thread, row["job_kind"], row["job"], row["turn"])
            or not turn
        ):
            raise store.StateConflict("Inspect the original owned result first in the return turn.")
        _close_inspection(db, root, row, result, turn)


def reported(db, root, cycle, result, *, turn, witness=None):
    """Close from the authenticated parent's report on its acknowledged dispatch turn."""
    with store.transaction(db):
        row = _bound(db, root, cycle)
        receipt = json.loads(row["push_receipt"] or "{}")
        if (
            _timer(row)
            or not turn
            or (result.parent, result.kind, result.reference, turn)
            != (root.thread, row["job_kind"], row["job"], row["turn"])
            or row["phase"] not in ("push-unknown", "awaiting-inspection", "closed")
            or row["pushed"] != 1
            or not isinstance(receipt, dict)
            or receipt.get("state") != "delivered"
            or receipt.get("native_turn") != turn
        ):
            raise store.StateConflict("Report the original handle in its confirmed return turn.")
        if _current(db, root).get("family") and not witness:
            raise store.StateConflict("Require an original first poll receipt.")
        return _close_inspection(db, root, row, result, turn, parent_report=True, witness=witness)


def _close_inspection(db, root, row, result, turn, *, parent_report=False, witness=None):
    if result.status not in ("running", "completed", "failed", "cancelled"):
        raise store.UnresolvedEffect("The owned inspection result is unresolved.")
    detail = {
        "kind": result.kind,
        "reference": result.reference,
        "status": result.status,
        "turn": turn,
    }
    event = {"cycle": row["id"], "status": result.status}
    if parent_report:
        detail["source"] = event["source"] = "parent-reported"
    if witness:
        detail.update(witness)
        event.update(witness)
    stamp = store.encoded(detail)
    if row["phase"] == "closed":
        if row["inspection"] != stamp:
            raise store.StateConflict("The WAIT already has a different inspection receipt.")
    else:
        db.execute("UPDATE waits SET phase='closed',inspection=? WHERE id=?", (stamp, row["id"]))
        store.event(
            db,
            "wait-inspection-reported" if parent_report else "wait-inspected",
            root.lineage,
            root.epoch,
            event,
        )
    return {**event, "phase": "closed"}


pending = store.pending_returns


def run_cycle(
    connect, root, cycle, child, *, read_clock, sleep, check_parent=None, send_guarded=None
):
    """The caller supplies certified host capabilities. External calls run outside the ledger lock."""
    with connect() as db:
        row = _bound(db, root, cycle)
        if row["owner"] != child or row["phase"] != "armed":
            raise store.StateConflict("Reconcile the original WAIT before another return.")
        clock_cycle = return_clock.ReturnCycle(
            cycle,
            root.lineage,
            root.epoch,
            root.thread,
            child,
            row["job"],
            row["clock"],
            row["boot"],
            row["deadline"],
            row["expires"],
            row["job_kind"],
        )

    def is_open(original):
        with connect() as db:
            state = _bound(db, root, cycle)
            return (
                state["owner"] == child
                and not state["turn"]
                and state["phase"] in {"armed", "checking", "push-unknown"}
            )

    def reserve(operation):
        def once(original):
            with connect() as db:
                stamp = read_clock()
                return operation(
                    db,
                    root,
                    cycle,
                    child,
                    clock=stamp.clock_source,
                    boot=stamp.boot_id,
                    now=stamp.monotonic_ns,
                )

        return once

    def check(original, *, timeout_ms):
        result = check_parent(original, timeout_ms=timeout_ms)
        if not isinstance(result, return_clock.ParentCheck) or (
            result.parent_id,
            result.lineage,
            result.epoch,
        ) != (root.thread, root.lineage, root.epoch):
            return result
        with connect() as db:
            if result.state is return_clock.ParentState.IDLE:
                endpoint = db.execute(
                    "SELECT endpoint FROM generations WHERE lineage=? AND epoch=?",
                    (root.lineage, root.epoch),
                ).fetchone()[0]
                if result.endpoint != endpoint:
                    result = return_clock.ParentCheck(
                        result.parent_id,
                        result.lineage,
                        result.epoch,
                        return_clock.ParentState.STALE,
                        result.endpoint,
                    )
            record_check(db, root, cycle, child, result)
        return result

    def settle(original, outcome):
        with connect() as db:
            finish(db, root, cycle, child, outcome.value)

    def send(original, observed):
        receipt = send_guarded(original, observed)
        if return_clock.valid_receipt(receipt):
            with connect() as db, store.transaction(db):
                row = packet(db, cycle)
                if row["pushed"] != 1 or row["push_receipt"] is not None:
                    raise store.StateConflict("The push receipt requires its reserved attempt.")
                detail = {"state": receipt.state.value, "id": receipt.receipt_id}
                if receipt.native_turn is not None:
                    detail["native_turn"] = receipt.native_turn
                stamp = store.encoded(detail)
                if len(stamp.encode()) > 2048:
                    raise ValueError("Oversized push receipt.")
                db.execute("UPDATE waits SET push_receipt=? WHERE id=?", (stamp, cycle))
                # A manual inspection may have already recorded its own turn. Preserve
                # that evidence alongside the subsequently acknowledged dispatch.
                if receipt.native_turn and row["turn"] is None and row["phase"] != "closed":
                    db.execute("UPDATE waits SET turn=? WHERE id=?", (receipt.native_turn, cycle))
                    store.event(
                        db, "wait-turn-observed", root.lineage, root.epoch, {"cycle": cycle}
                    )
        return receipt

    return return_clock.run_return(
        clock_cycle,
        read_clock=read_clock,
        sleep=sleep,
        begin_check=reserve(begin_check),
        check_parent=check if check_parent else None,
        wait_for_manual=True,
        reserve_push=reserve(reserve_push),
        send_guarded=send if send_guarded else None,
        finish=settle,
        is_open=is_open,
    )
