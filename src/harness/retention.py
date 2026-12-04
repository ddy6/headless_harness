"""Preserve envelope identities and receipts while compacting retired recipients' payloads."""

import hashlib
import math
import re
import time
from contextlib import nullcontext

from . import store

CANDIDATES = """SELECT m.id,m.digest,m.size,m.inline IS NULL AS attachment
  FROM messages m
  JOIN retirements r ON r.lineage=m.recipient
  JOIN lineages l ON l.id=r.lineage AND l.retired=1
  JOIN terminal_mail t ON t.message=m.id
  WHERE max(r.retired,t.finished) <= ?
    AND m.status IN ('acked','declined','expired')
    AND EXISTS (SELECT 1 FROM lineages a WHERE a.id=m.recipient AND m.address IN (a.alias,a.id))
    AND NOT EXISTS (SELECT 1 FROM lineages reused WHERE reused.alias=m.address AND reused.id!=m.recipient)
    AND NOT EXISTS (SELECT 1 FROM message_tombstones z WHERE z.message=m.id)
    AND NOT EXISTS (SELECT 1 FROM retention_pins p WHERE p.message=m.id)
    AND NOT EXISTS (SELECT 1 FROM messages reply WHERE reply.reply_to=m.id)
    AND NOT EXISTS (SELECT 1 FROM claims c LEFT JOIN effects e ON c.effect=e.id
                    WHERE c.message=m.id AND (c.acked IS NULL OR e.status='unknown'))
    AND NOT EXISTS (SELECT 1 FROM delivery_attempts d WHERE d.message=m.id AND
                    (d.outcome NOT IN ('delivered','denied') OR d.receipt IS NULL))
    AND NOT EXISTS (SELECT 1 FROM effects e
                    WHERE e.lineage IN (m.sender,m.recipient) AND e.status='unknown')
    AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.lineage IN (m.sender,m.recipient)
                    AND (j.state IN ('running','unknown') OR j.needs_inspection=1))
    AND NOT EXISTS (SELECT 1 FROM waits w WHERE w.lineage IN (m.sender,m.recipient)
                    AND w.phase!='closed')
    AND NOT EXISTS (SELECT 1 FROM generations g WHERE g.lineage IN (m.sender,m.recipient)
                    AND g.phase='parked')
    ORDER BY m.seq"""


def compact(db, directory, *, apply=False, now=None, grace_days=30):
    now = time.time() if now is None else now
    if not math.isfinite(now) or type(grace_days) is not int or grace_days < 1:
        raise ValueError("Choose a positive retention period in days and a finite clock.")
    with store.transaction(db) if apply else nullcontext():
        rows = [dict(r) for r in db.execute(CANDIDATES, (now - grace_days * 86400,))]
        if apply:
            db.executemany(
                "INSERT INTO message_tombstones VALUES(?,?,?,?)",
                [(r["id"], r["digest"], now, r["attachment"]) for r in rows],
            )
            db.executemany("UPDATE messages SET inline=NULL WHERE id=?", [(r["id"],) for r in rows])
    # The caller holds the deployment lock throughout. Revisit committed tombstones on
    # every apply so a process interruption between metadata commit and unlink is safe.
    reclaimed = 0
    if apply:
        for (digest,) in db.execute(
            """SELECT DISTINCT t.digest FROM message_tombstones t WHERE t.attachment=1
               AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.digest=t.digest AND m.inline IS NULL
               AND NOT EXISTS (SELECT 1 FROM message_tombstones z WHERE z.message=m.id))"""
        ):
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise store.StateConflict("Invalid recorded attachment digest.")
            assets = directory / "attachments"
            if not assets.exists():
                continue
            store.private_dir(assets)
            path = assets / digest
            if path.is_symlink():
                raise store.StateConflict("Unexpected attachment link during cleanup.")
            if path.exists():
                if not path.is_file():
                    raise store.StateConflict("Expected a regular attachment.")
                with path.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                        raise store.StateConflict("Attachment contents differ from the tombstone.")
                size = path.stat().st_size
                path.unlink()
                reclaimed += size
    return {
        "applied": apply,
        "grace_days": grace_days,
        "candidates": rows,
        "attachment_bytes_reclaimed": reclaimed,
    }


def set_pin(db, message, reason, *, release=False):
    if not reason.strip() or len(reason) > 256:
        raise ValueError("A retention pin requires a reason of 1 to 256 characters.")
    with store.transaction(db):
        if not db.execute("SELECT 1 FROM messages WHERE id=?", (message,)).fetchone():
            raise store.StateConflict("Unknown message ID.")
        if db.execute("SELECT 1 FROM message_tombstones WHERE message=?", (message,)).fetchone():
            raise store.StateConflict("This payload has already been compacted.")
        if release:
            db.execute("DELETE FROM retention_pins WHERE message=? AND reason=?", (message, reason))
        else:
            db.execute("INSERT OR IGNORE INTO retention_pins VALUES(?,?)", (message, reason))
        count = db.execute(
            "SELECT COUNT(*) FROM retention_pins WHERE message=?", (message,)
        ).fetchone()[0]
    return {"id": message, "remaining_pins": count}
