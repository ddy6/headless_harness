"""Deployment-local visibility of a retired lineage. Callers open a verified ledger."""

import json

from . import store

# Start the visibility lookup at retirement, so old histories with no archive
# events cost one indexed seek. Both observations belong to the same SQL snapshot.
_RETIRED = """
    SELECT l.id AS lineage, l.alias, l.epoch, l.retired, g.phase, g.native_thread,
           i.phase AS intent, r.receipt, w.id AS released,
           e.seq AS retired_seq, e.detail AS retired_detail,
           v.seq AS visibility_seq, v.kind AS visibility_kind,
           (SELECT max(epoch) FROM generations WHERE lineage=l.id) AS last_epoch,
           EXISTS (SELECT 1 FROM effects WHERE lineage=l.id AND status='unknown') AS uncertain
    FROM lineages l
    LEFT JOIN generations g ON g.lineage=l.id AND g.epoch=l.epoch
    LEFT JOIN launch_intents i ON i.lineage=l.id AND i.epoch=l.epoch
    LEFT JOIN retirements r ON r.lineage=l.id
    LEFT JOIN writer_receipts w ON w.id=r.receipt AND w.lineage=l.id
        AND w.epoch=l.epoch AND w.disposition='released'
    LEFT JOIN events e ON e.seq=(
        SELECT seq FROM events WHERE lineage=l.id AND epoch=l.epoch AND kind='retired'
        ORDER BY seq DESC LIMIT 1)
    LEFT JOIN events v ON v.seq=(
        SELECT seq FROM events WHERE lineage=l.id AND epoch=l.epoch AND seq>e.seq
        AND kind IN ('root-archived','root-unarchived') ORDER BY seq DESC LIMIT 1)
    WHERE (l.retired=1 OR g.phase='retired' OR r.lineage IS NOT NULL)
"""


def _ineligible(row):
    if (
        not row["retired"]
        or row["phase"] != "retired"
        or row["epoch"] != row["last_epoch"]
        or row["intent"] != "adopted"
        or not row["native_thread"]
    ):
        return "The final bound generation and lineage retirement records disagree."
    if not row["released"]:
        return "The final generation lacks a matching released writer receipt."
    if row["uncertain"]:
        return "The lineage has an unresolved external effect."
    try:
        detail = json.loads(row["retired_detail"] or "null")
    except (ValueError, TypeError):
        detail = None
    if (
        not isinstance(detail, dict)
        or detail.get("receipt") != row["receipt"]
        or detail.get("alias") != row["alias"]
    ):
        return "The retirement journal and release receipt disagree."
    return None


def _project(row):
    reason = _ineligible(row)
    return {
        "alias": row["alias"],
        "lineage": row["lineage"],
        "epoch": row["epoch"],
        "eligible": reason is None,
        "reason": reason,
        "archived": reason is None and row["visibility_kind"] == "root-archived",
        "revision": row["visibility_seq"] or row["retired_seq"] or 0,
    }


def lookup(db, lineage):
    row = db.execute(_RETIRED + " AND l.id=?", (lineage,)).fetchone()
    if row is None:
        raise store.StateConflict("Choose an exact retired lineage ID in this deployment.")
    return _project(row)


def list_retired(db, *, archived=None):
    rows = db.execute(_RETIRED + " ORDER BY l.alias,l.id")
    return [
        item for item in map(_project, rows) if archived is None or item["archived"] == archived
    ]


def set_archived(db, lineage, *, archived, expected_epoch=None, expected_revision=None):
    """Apply a desired visibility, optionally confirming a specific preview."""
    with store.transaction(db):
        item = lookup(db, lineage)
        if not item["eligible"]:
            raise store.StateConflict(item["reason"])
        if (expected_epoch is not None and expected_epoch != item["epoch"]) or (
            expected_revision is not None and expected_revision != item["revision"]
        ):
            raise store.StateConflict("The retirement view changed. Refresh before confirming.")
        changed = item["archived"] != archived
        if changed:
            kind = "root-archived" if archived else "root-unarchived"
            store.event(db, kind, lineage, item["epoch"], {})
            item = lookup(db, lineage)
        return {**item, "changed": changed}
