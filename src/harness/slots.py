"""One native child reservation per declared slot ordinal and parent generation."""

import json
from contextlib import nullcontext

from . import store


def _spec(db, root):
    row = db.execute(
        """SELECT s.spec FROM generations g JOIN lineages l ON l.id=g.lineage AND l.epoch=g.epoch
      JOIN launch_intents i ON i.lineage=g.lineage AND i.epoch=g.epoch JOIN launch_specs s ON s.intent=i.id
      WHERE l.retired=0 AND g.phase='active' AND l.id=? AND g.epoch=? AND g.native_thread=?""",
        (root.lineage, root.epoch, root.thread),
    ).fetchone()
    if not row:
        raise store.StateConflict("Child capacity belongs to the current verified parent.")
    return json.loads(row["spec"])


def request(db, root, name):
    with nullcontext() if db.in_transaction else store.transaction(db):
        spec = _spec(db, root)
        slot = spec["slots"].get(name)
        if not slot or slot["activation"] != "demand":
            raise store.StateConflict("Choose a declared demand slot on the current parent.")
        occupied = {
            row[0]
            for row in db.execute(
                "SELECT ordinal FROM child_slots WHERE lineage=? AND epoch=? AND slot=? AND state!='closed'",
                (root.lineage, root.epoch, name),
            )
        }
        occupied.update(
            row[0]
            for row in db.execute(
                "SELECT ordinal FROM child_bindings WHERE lineage=? AND epoch=? AND slot=?",
                (root.lineage, root.epoch, name),
            )
        )
        if policy := spec.get("family"):
            from . import family

            prior = family.reservations(db, root.lineage, root.epoch, name)
            if (
                name != policy["slot"]
                or any(r["state"] not in {"ready", "archived", "closed"} for r in prior)
                or db.execute(
                    "SELECT 1 FROM effects WHERE lineage=? AND status='unknown'", (root.lineage,)
                ).fetchone()
                or len({r["ordinal"] for r in prior}) != len(prior)
            ):
                raise store.StateConflict("Reconcile the original family reservation first.")
            occupied.update(r["ordinal"] for r in prior)
        ordinal = next((i for i in range(slot["count"]) if i not in occupied), None)
        if ordinal is None and spec.get("family", {}).get("next_task") and occupied == {0}:
            previous = db.execute(
                """SELECT s.id FROM child_slots s JOIN slot_receipts r ON r.intent=s.id AND r.step='archived' AND s.receipt=r.id
              WHERE s.parent=? AND s.slot=? AND s.ordinal=0 AND s.state='archived'""",
                (root.thread, name),
            ).fetchone()
            if previous and len(prior) == 1:
                ordinal = 1
        if ordinal is None:
            raise store.StateConflict("All capacity in this slot is occupied or unresolved.")
        intent = store.new_id()
        db.execute(
            "INSERT INTO child_slots VALUES(?,?,?,?,?,?,'spawn-unknown',NULL,NULL)",
            (intent, root.lineage, root.epoch, root.thread, name, ordinal),
        )
        store.event(
            db,
            "child-requested",
            root.lineage,
            root.epoch,
            {"intent": intent, "slot": name, "ordinal": ordinal},
        )
        return {
            "intent": intent,
            "parent": root.thread,
            "slot": name,
            "ordinal": ordinal,
            **{k: slot[k] for k in ("role", "role_revision", "model", "effort")},
        }


def _reservation(db, root, intent):
    spec = _spec(db, root)
    row = db.execute(
        "SELECT * FROM child_slots WHERE id=? AND lineage=? AND epoch=? AND parent=?",
        (intent, root.lineage, root.epoch, root.thread),
    ).fetchone()
    if not row:
        raise store.StateConflict("A slot receipt needs the original parent and reservation.")
    return row, spec["slots"][row["slot"]]


def adopt(db, root, intent, child, *, receipt):
    with nullcontext() if db.in_transaction else store.transaction(db):
        row, slot = _reservation(db, root, intent)
        if (
            row["state"] != "spawn-unknown"
            or not receipt
            or not child.get("child")
            or child["child"] == root.thread
            or (
                child.get("parent"),
                child.get("slot"),
                child.get("ordinal"),
                child.get("role"),
                child.get("role_revision"),
                child.get("model"),
                child.get("effort"),
            )
            != (
                root.thread,
                row["slot"],
                row["ordinal"],
                slot["role"],
                slot["role_revision"],
                slot["model"],
                slot["effort"],
            )
        ):
            raise store.StateConflict(
                "Child READY must match the reserved slot, parent and effective settings."
            )
        if (
            db.execute(
                "SELECT 1 FROM generations WHERE native_thread=?", (child["child"],)
            ).fetchone()
            or db.execute("SELECT 1 FROM child_slots WHERE child=?", (child["child"],)).fetchone()
        ):
            raise store.StateConflict("The native identity has already been assigned.")
        _receipt(db, intent, "ready", receipt)
        db.execute(
            "INSERT INTO child_bindings VALUES(?,?,?,?,?,?,?,?,?)",
            (
                child["child"],
                root.thread,
                root.lineage,
                root.epoch,
                row["slot"],
                row["ordinal"],
                slot["role"],
                slot["model"],
                slot["effort"],
            ),
        )
        db.executemany(
            "INSERT INTO child_duties VALUES(?,?)",
            [(child["child"], "scoped-review")],
        )
        db.execute(
            "UPDATE child_slots SET state='ready',child=?,receipt=? WHERE id=?",
            (child["child"], receipt, intent),
        )
        store.event(
            db, "child-ready", root.lineage, root.epoch, {"intent": intent, "child": child["child"]}
        )


def close(db, root, intent, *, child, receipt, verified_absent):
    with store.transaction(db):
        row, _ = _reservation(db, root, intent)
        if (
            row["state"] in {"closed", "inherited", "archived"}
            or verified_absent is not True
            or not receipt
            or row["child"] != child
        ):
            raise store.UnresolvedEffect(
                "Native closure or absence needs verification for the named reservation."
            )
        _receipt(db, intent, "closed", receipt)
        if child:
            held = db.execute(
                "SELECT 1 FROM claims WHERE owner=? AND acked IS NULL LIMIT 1", (child,)
            ).fetchone()
            wake = db.execute(
                "SELECT 1 FROM waits WHERE phase!='closed' AND (owner=? OR transfer_target=?) LIMIT 1",
                (child, child),
            ).fetchone()
            if held or wake:
                raise store.UnresolvedEffect(
                    "Resolve this child's WAIT and claim ownership before closure."
                )
            db.execute("DELETE FROM child_duties WHERE child=?", (child,))
            db.execute("DELETE FROM child_bindings WHERE child=?", (child,))
        db.execute("UPDATE child_slots SET state='closed',receipt=? WHERE id=?", (receipt, intent))
        store.event(
            db,
            "child-closed",
            root.lineage,
            root.epoch,
            {"intent": intent, "child": child, "receipt": receipt},
        )


def _receipt(db, intent, step, receipt):
    if not isinstance(receipt, str) or not 0 < len(receipt) <= 256:
        raise ValueError("A native slot receipt needs a bounded ID.")
    if not db.execute(
        "INSERT INTO slot_receipts VALUES(?,?,?) ON CONFLICT DO NOTHING", (receipt, intent, step)
    ).rowcount:
        raise store.StateConflict("The native child receipt was already consumed.")
