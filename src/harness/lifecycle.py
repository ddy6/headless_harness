"""Native proof enters through the qualified adapter. Candidate preparation grants no ownership."""

import json
import secrets
from contextlib import nullcontext
from dataclasses import dataclass

from . import jobs, store, waits
from .store import pending_transitions as pending_transitions


@dataclass(frozen=True)
class WriterProof:
    parent: str
    epoch: int
    endpoint: str
    disposition: str
    children: frozenset[str]
    receipt: str
    operation: str | None = None


def generation(db, root, phase):
    row = db.execute(
        """SELECT g.*,l.alias FROM lineages l JOIN generations g ON g.lineage=l.id AND g.epoch=l.epoch
        WHERE l.id=? AND l.retired=0 AND g.epoch=? AND g.phase=? AND g.native_thread=?""",
        (root.lineage, root.epoch, phase, root.thread),
    ).fetchone()
    if not row:
        raise store.StateConflict(f"The transition requires the verified {phase} generation.")
    return row


def _proof(db, root, row, proof, disposition, operation=None):
    children = frozenset(
        r[0]
        for r in db.execute(
            "SELECT child FROM child_bindings WHERE lineage=? AND epoch=?",
            (root.lineage, root.epoch),
        )
    )
    if (
        not isinstance(proof, WriterProof)
        or (proof.parent, proof.epoch, proof.endpoint, proof.disposition, proof.children)
        != (root.thread, root.epoch, row["endpoint"], disposition, children)
        or proof.operation != operation
        or not proof.receipt
        or len(proof.receipt) > 256
    ):
        raise store.UnresolvedEffect(
            "Reconcile the exclusive writer and all bound children at the original endpoint."
        )
    inserted = db.execute(
        "INSERT INTO writer_receipts VALUES(?,?,?,?) ON CONFLICT(id) DO NOTHING",
        (proof.receipt, root.lineage, root.epoch, disposition),
    )
    if inserted.rowcount != 1:
        raise store.StateConflict("The native writer receipt was already consumed.")


def latest_handoff(db, root):
    row = db.execute(
        "SELECT id FROM handoffs WHERE lineage=? AND epoch=? ORDER BY rowid DESC LIMIT 1",
        (root.lineage, root.epoch),
    ).fetchone()
    if row is None:
        raise store.StateConflict("The parked generation needs a recorded handoff.")
    return row["id"]


def _inventory(db, root):
    return {
        "jobs": jobs.handoff_jobs(db, root.lineage, root.epoch),
        "messages": [
            dict(r)
            for r in db.execute(
                """SELECT id,sender,recipient,status FROM messages
              WHERE (sender=? OR recipient=?) AND status IN ('pending','claimed','held') ORDER BY seq""",
                (root.lineage, root.lineage),
            )
        ],
        "claims": [
            dict(r)
            for r in db.execute(
                """SELECT c.id,c.message,c.owner,c.effect FROM claims c
              JOIN messages m ON m.id=c.message WHERE (m.sender=? OR m.recipient=?) AND c.acked IS NULL""",
                (root.lineage, root.lineage),
            )
        ],
        "waits": [r for r in waits.pending(db) if r["lineage"] == root.lineage],
        "unknown_effects": [
            r[0]
            for r in db.execute(
                "SELECT id FROM effects WHERE lineage=? AND status='unknown' ORDER BY id",
                (root.lineage,),
            )
        ],
        "routes": [
            dict(r)
            for r in db.execute(
                "SELECT * FROM mail_routes WHERE scope='role' OR source=? OR target=? ORDER BY scope,source,target",
                (root.lineage, root.lineage),
            )
        ],
    }


def park(db, root, *, summary, next_decision, grants, bounds, proof):
    if not all(isinstance(v, str) and 0 < len(v.strip()) <= 4096 for v in (summary, next_decision)):
        raise ValueError("Supply the task summary and next decision in the handoff.")
    details = store.encoded(
        {"summary": summary, "next_decision": next_decision, "grants": grants, "bounds": bounds}
    )
    if len(details.encode()) > 16384:
        raise ValueError("Handoff exceeds 16 KiB.")
    with nullcontext() if db.in_transaction else store.transaction(db):
        row = generation(db, root, "active")
        _proof(db, root, row, proof, "parked")
        from . import continuity

        inventory = _inventory(db, root)
        inventory["continuity"] = continuity.inventory(db, root.lineage)
        if inventory["waits"]:
            raise store.UnresolvedEffect("Inspect the parent-pinned WAIT before parking.")
        if db.execute(
            "SELECT 1 FROM child_slots WHERE lineage=? AND epoch=? AND state='spawn-unknown'",
            (root.lineage, root.epoch),
        ).fetchone():
            raise store.UnresolvedEffect("Reconcile reserved native child spawns before parking.")
        from .family import parked

        parked(db, root)
        jobs.check_park(db, root.lineage, root.epoch)
        handoff = store.new_id()
        db.execute(
            "INSERT INTO handoffs VALUES(?,?,?,?,?,?)",
            (handoff, root.lineage, root.epoch, details, store.encoded(inventory), proof.receipt),
        )
        db.execute(
            "UPDATE generations SET phase='parked' WHERE lineage=? AND epoch=?",
            (root.lineage, root.epoch),
        )
        store.event(db, "parked", root.lineage, root.epoch, {"handoff": handoff})
        return handoff


def _unreserved(db, lineage):
    if db.execute(
        "SELECT id FROM transitions WHERE lineage=? AND phase='reserved'", (lineage,)
    ).fetchone():
        raise store.UnresolvedEffect("Reconcile the existing successor candidate.")


def resume(db, root, proof):
    with store.transaction(db):
        row = generation(db, root, "parked")
        _proof(db, root, row, proof, "reconnected", latest_handoff(db, root))
        _unreserved(db, root.lineage)
        db.execute(
            "UPDATE generations SET phase='active' WHERE lineage=? AND epoch=?",
            (root.lineage, root.epoch),
        )
        store.event(db, "resumed", root.lineage, root.epoch, {"receipt": proof.receipt})


def prepare_successor(db, root, handoff, *, spec, config_digest, worktree):
    if not spec.get("role_revision") or not config_digest or not worktree:
        raise ValueError("The candidate requires its resolved launch specification.")
    with nullcontext() if db.in_transaction else store.transaction(db):
        generation(db, root, "parked")
        _unreserved(db, root.lineage)
        parked = db.execute(
            "SELECT id FROM handoffs WHERE lineage=? AND epoch=? ORDER BY rowid DESC LIMIT 1",
            (root.lineage, root.epoch),
        ).fetchone()
        if not parked or parked[0] != handoff:
            raise store.StateConflict("The candidate needs the current parked handoff.")
        from . import continuity

        continuity.verify(db, root, handoff, spec, worktree)
        intent, nonce = store.new_id(), secrets.token_urlsafe(24)
        db.execute(
            """INSERT INTO transitions VALUES(?,?,?,?,?,?,?,?,?,'reserved',NULL)""",
            (
                intent,
                root.lineage,
                root.epoch,
                root.epoch + 1,
                handoff,
                store.fingerprint(nonce),
                store.encoded(spec),
                config_digest,
                worktree,
            ),
        )
        store.event(
            db,
            "successor-reserved",
            root.lineage,
            root.epoch,
            {"intent": intent, "handoff": handoff},
        )
        return {"intent": intent, "lineage": root.lineage, "epoch": root.epoch + 1, "nonce": nonce}


def _candidate(db, root, reservation):
    row = db.execute("SELECT * FROM transitions WHERE id=?", (reservation["intent"],)).fetchone()
    if (
        not row
        or row["phase"] != "reserved"
        or (row["lineage"], row["previous"], row["epoch"], row["nonce_hash"])
        != (root.lineage, root.epoch, reservation["epoch"], store.fingerprint(reservation["nonce"]))
        or reservation["lineage"] != root.lineage
    ):
        raise store.StateConflict(
            "The candidate reservation does not match the parked predecessor."
        )
    return row


def reserve_controller_fence(db, root, reservation, job_id):
    """Reserve once before contacting the durable controller to change its exclusive lease."""
    with store.transaction(db):
        generation(db, root, "parked")
        candidate = _candidate(db, root, reservation)
        owned = db.execute(
            "SELECT controller FROM jobs WHERE id=? AND lineage=? AND epoch=? AND state='running' AND mode='durable'",
            (job_id, root.lineage, root.epoch),
        ).fetchone()
        if not owned:
            raise store.StateConflict(
                "The requested work is not a live durable lease of this parent."
            )
        changed = db.execute(
            "INSERT INTO controller_transfers VALUES(?,?,'unknown') ON CONFLICT DO NOTHING",
            (candidate["id"], job_id),
        )
        if changed.rowcount != 1:
            raise store.UnresolvedEffect(
                "The controller fence is already reserved. Inspect the same controller."
            )
        return {
            "intent": candidate["id"],
            "job": job_id,
            "controller": owned["controller"],
            "previous_epoch": root.epoch,
            "next_epoch": candidate["epoch"],
        }


def cancel_candidate(db, root, reservation, *, absent_intent, absence_receipt):
    with store.transaction(db):
        generation(db, root, "parked")
        row = _candidate(db, root, reservation)
        if db.execute(
            "SELECT 1 FROM controller_transfers WHERE intent=? AND state='unknown'", (row["id"],)
        ).fetchone():
            raise store.UnresolvedEffect(
                "The controller may have fenced the old writer. Reconcile the original transfer."
            )
        if absent_intent != row["id"] or not absence_receipt:
            raise store.UnresolvedEffect(
                "The candidate needs verified absence before cancellation."
            )
        db.execute(
            "UPDATE transitions SET phase='cancelled',receipt=? WHERE id=?",
            (absence_receipt, row["id"]),
        )
        store.event(db, "successor-cancelled", root.lineage, root.epoch, {"intent": row["id"]})


def activate(db, root, reservation, **evidence):
    with store.transaction(db):
        activate_in_transaction(db, root, reservation, **evidence)


def activate_in_transaction(
    db,
    root,
    reservation,
    *,
    proof,
    parent,
    endpoint,
    policy,
    children,
    controller_proofs,
    adoption,
    permissions=None,
):
    if not db.in_transaction:
        raise store.StateConflict("Activation must share the admission transaction.")
    previous = generation(db, root, "parked")
    _proof(db, root, previous, proof, "released", reservation["intent"])
    candidate = _candidate(db, root, reservation)
    if not parent or parent == root.thread or not endpoint or not policy:
        raise store.StateConflict("A verified new top-level writer is required.")
    spec = json.loads(candidate["spec"])
    if adoption != {
        "intent": candidate["id"],
        "parent": parent,
        "top_level": True,
        "config_digest": candidate["config_digest"],
        "role_revision": spec["role_revision"],
        "worktree": candidate["worktree"],
    }:
        raise store.StateConflict("The actual candidate does not match its pinned launch.")
    from . import continuity, family

    continuity.verify(
        db,
        root,
        candidate["handoff"],
        spec,
        candidate["worktree"],
        children=children,
        policy=policy,
        permissions=permissions,
    )
    expected = {
        (name, i): (slot["role"], slot["model"], slot["effort"])
        for name, slot in spec["slots"].items()
        if slot["activation"] == "startup"
        for i in range(slot["count"])
    }
    actual = {(c["slot"], c["ordinal"]): (c["role"], c["model"], c["effort"]) for c in children}
    if expected != actual or len(actual) != len(children):
        raise store.StateConflict("The candidate needs verified READY for each startup slot.")
    epoch = candidate["epoch"]
    db.execute("UPDATE lineages SET epoch=? WHERE id=?", (epoch, root.lineage))
    db.execute(
        "UPDATE generations SET phase='superseded' WHERE lineage=? AND epoch=?",
        (root.lineage, root.epoch),
    )
    db.execute(
        """INSERT INTO generations(lineage,epoch,phase,config_digest,role_revision,worktree)
       VALUES(?,?,'reserved',?,?,?)""",
        (
            root.lineage,
            epoch,
            candidate["config_digest"],
            spec["role_revision"],
            candidate["worktree"],
        ),
    )
    db.execute(
        "INSERT INTO launch_intents VALUES(?,?,?,?,'attempted')",
        (candidate["id"], root.lineage, epoch, candidate["nonce_hash"]),
    )
    db.execute("INSERT INTO launch_specs VALUES(?,?,NULL)", (candidate["id"], candidate["spec"]))
    store.bind_in_transaction(
        db, reservation, parent=parent, endpoint=endpoint, policy=policy, children=children
    )
    family.carry(db, root, spec, parent)
    fenced = {
        r[0]
        for r in db.execute(
            "SELECT job FROM controller_transfers WHERE intent=? AND state='unknown'",
            (candidate["id"],),
        )
    }
    if fenced != set(controller_proofs):
        raise store.UnresolvedEffect(
            "The controller receipts must match the original reserved transfers."
        )
    jobs.transfer_jobs(db, root.lineage, root.epoch, epoch, controller_proofs)
    db.execute(
        "UPDATE controller_transfers SET state='transferred' WHERE intent=?", (candidate["id"],)
    )
    db.execute(
        "UPDATE transitions SET phase='activated',receipt=? WHERE id=?",
        (proof.receipt, candidate["id"]),
    )
    store.event(
        db,
        "successor-activated",
        root.lineage,
        epoch,
        {"previous": root.epoch, "handoff": candidate["handoff"]},
    )


def retire(db, root, *, proof, decline_messages):
    with store.transaction(db):
        row = generation(db, root, "parked")
        _proof(db, root, row, proof, "released", latest_handoff(db, root))
        _unreserved(db, root.lineage)
        state = _inventory(db, root)
        if state["waits"] or state["unknown_effects"]:
            raise store.UnresolvedEffect(
                "Resolve outstanding waits and external effects before retirement."
            )
        jobs.check_retire(db, root.lineage, root.epoch)
        pending = {r["id"] for r in state["messages"]}
        if set(decline_messages) != pending:
            raise store.StateConflict(
                "Retirement requires explicit dispositions for every outstanding envelope."
            )
        uncertain = db.execute(
            """SELECT 1 FROM delivery_attempts d JOIN messages m ON d.message=m.id
            WHERE (m.sender=? OR m.recipient=?) AND d.outcome IN ('unknown','ambiguous') LIMIT 1""",
            (root.lineage, root.lineage),
        ).fetchone()
        if uncertain or state["claims"]:
            raise store.UnresolvedEffect("Reconcile unsettled notices or claims before retirement.")
        db.executemany(
            "UPDATE messages SET status='declined' WHERE id=?", [(mid,) for mid in pending]
        )
        db.execute(
            "UPDATE generations SET phase='retired' WHERE lineage=? AND epoch=?",
            (root.lineage, root.epoch),
        )
        db.execute("UPDATE lineages SET retired=1 WHERE id=?", (root.lineage,))
        db.execute(
            "INSERT INTO retirements VALUES(?,?,strftime('%s','now'))",
            (root.lineage, proof.receipt),
        )
        store.event(
            db,
            "retired",
            root.lineage,
            root.epoch,
            {"alias": row["alias"], "receipt": proof.receipt, "declined": sorted(pending)},
        )


def history(db, alias):
    return [
        {**dict(row), "detail": json.loads(row["detail"])}
        for row in db.execute(
            """SELECT e.seq,l.alias,e.lineage,e.epoch,e.kind,e.detail
        FROM events e JOIN lineages l ON l.id=e.lineage WHERE l.alias=? OR l.id=? ORDER BY e.seq""",
            (alias, alias),
        )
    ]


def observe_model(db, root, *, model, effort, proof, catalog):
    """Record an observed same-thread setting at an existing boundary."""
    if model not in catalog or effort not in catalog[model]:
        raise ValueError("The observed model and effort require a matching host catalog.")
    with store.transaction(db):
        row = generation(db, root, "active")
        _proof(db, root, row, proof, "same-writer")
        db.execute(
            """INSERT INTO observed_settings VALUES(?,?,?,?,?) ON CONFLICT(lineage,epoch)
            DO UPDATE SET model=excluded.model,effort=excluded.effort,receipt=excluded.receipt""",
            (root.lineage, root.epoch, model, effort, proof.receipt),
        )
        store.event(
            db, "model-observed", root.lineage, root.epoch, {"model": model, "effort": effort}
        )


def apply_native(connect, repo, args, native):
    """Consume native observations for park, resume and retirement.

    The receipt methods only inspect an already witnessed writer transition. The
    adopt method may start the one new candidate after its intent is durable.
    No native adapter qualifies on the current operator-only topology.
    """
    action = args.command
    root = native.actor() if action == "handoff" else native.seat(repo, args.alias)
    if action in {"park", "handoff"}:
        handoff = native.handoff_receipt(root, args)
        with connect() as db:
            return {"handoff": park(db, root, **handoff)}
    with connect() as db:
        handoff = latest_handoff(db, root)
    if action == "resume":
        proof = native.reconnection_receipt(root, handoff)
        with connect() as db:
            resume(db, root, proof)
        return {"epoch": root.epoch}
    if action == "retire":
        evidence = native.retirement_receipt(root, handoff)
        with connect() as db:
            retire(db, root, **evidence)
        return {"retired": root.lineage}
    spec = native.successor_spec(repo, args.alias)
    with connect() as db:
        reservation = prepare_successor(db, root, handoff, **spec)
    # The candidate ID is durable before the native bootstrap. A lost result stays pending.
    evidence = native.adopt(root, reservation, handoff, connect)
    with connect() as db:
        activate(db, root, reservation, **evidence)
    return {"lineage": root.lineage, "epoch": reservation["epoch"]}
