"""Durable mail over explicitly paired generations in one private installation."""

import hashlib
import time

from . import mail, peer_links, store

MESSAGE_PREFIX = "peer:"
CLAIM_PREFIX = "peer-claim:"
_DISPOSITIONS = {"handled": "acked", "declined": "declined", "held": "held"}
_SCHEMA = """CREATE TABLE peer_messages (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    link_id TEXT NOT NULL REFERENCES peer_links(id),
    sender_deployment TEXT NOT NULL,
    sender_lineage TEXT NOT NULL,
    sender_epoch INTEGER NOT NULL,
    client_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    reply_to TEXT REFERENCES peer_messages(id),
    body TEXT,
    digest TEXT NOT NULL,
    size INTEGER NOT NULL CHECK(size > 0),
    created REAL NOT NULL,
    claim_id TEXT UNIQUE,
    claimed REAL,
    acked REAL,
    status TEXT NOT NULL CHECK(status IN ('pending','claimed','acked','declined','held')),
    UNIQUE (sender_deployment,sender_lineage,sender_epoch,client_id),
    CHECK((status='pending')=(claim_id IS NULL))
)"""
_METADATA = """m.id,m.link_id,m.kind,m.reply_to,m.digest,m.size,m.created,m.status,
    l.source_deployment,l.source_lineage,l.source_epoch,l.target_deployment,l.target_lineage,
    l.target_epoch,l.revoked"""
_JOIN = "FROM peer_messages m JOIN peer_links l ON l.id=m.link_id"
_TARGET = "(l.target_deployment,l.target_lineage,l.target_epoch,l.target_writer)=(?,?,?,?)"


def _exists(db):
    return (
        db is not None
        and db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='peer_messages'"
        ).fetchone()
        is not None
    )


def _summary(row):
    result = {
        "id": MESSAGE_PREFIX + row["id"],
        "link_id": row["link_id"],
        "sender": row["source_lineage"],
        "sender_deployment": row["source_deployment"],
        "sender_epoch": row["source_epoch"],
        "recipient": row["target_lineage"],
        "recipient_deployment": row["target_deployment"],
        "recipient_epoch": row["target_epoch"],
        "kind": row["kind"],
        "reply_to": MESSAGE_PREFIX + row["reply_to"] if row["reply_to"] else None,
        "digest": row["digest"],
        "size": row["size"],
        "created": row["created"],
        "status": (
            "held"
            if row["revoked"] is not None and row["status"] in {"pending", "claimed"}
            else row["status"]
        ),
    }
    if "notice_outcome" in row.keys() and row["notice_outcome"] is not None:
        result["notice_outcome"] = row["notice_outcome"]
    return result


def _reference(value, prefix, name):
    if not isinstance(value, str) or not value.startswith(prefix):
        raise ValueError(f"Use a {prefix} reference for the {name}.")
    return peer_links._uuid(value[len(prefix) :], name)


def _bindings(row, side):
    return tuple(row[f"{side}_{key}"] for key in ("deployment", "lineage", "epoch", "writer"))


def _reply(db, original, link):
    request = db.execute(f"SELECT m.status,l.* {_JOIN} WHERE m.id=?", (original,)).fetchone()
    if (
        request is None
        or request["revoked"] is not None
        or request["status"] not in {"claimed", "acked"}
        or _bindings(request, "target") != _bindings(link, "source")
        or _bindings(request, "source") != _bindings(link, "target")
    ):
        raise store.StateConflict(
            "A peer reply needs an original claimed message and its exact reverse route."
        )

    if db.execute("SELECT 1 FROM peer_messages WHERE reply_to=?", (original,)).fetchone():
        raise store.StateConflict("The original peer request already consumed its reply.")


def publish(repo, root, link_id, *, message_id, body, kind="message", reply_to=None, signal=None):
    """Commit the sender's idempotent outbox message for the paired recipient."""
    if not all(
        isinstance(value, str) and mail.TOKEN.fullmatch(value) for value in (message_id, kind)
    ):
        raise ValueError("Use a valid peer message ID and kind.")
    if not isinstance(body, str) or not body or len(body) > mail.PAYLOAD_LIMIT:
        raise ValueError("Provide nonempty peer message text within the payload limit.")
    raw = body.encode("utf-8")
    if len(raw) > mail.PAYLOAD_LIMIT:
        raise ValueError("Peer message exceeds the private payload limit.")
    digest = hashlib.sha256(raw).hexdigest()
    original = _reference(reply_to, MESSAGE_PREFIX, "message") if reply_to is not None else None
    with peer_links.authorized(repo, root, link_id, side="source") as (db, link, endpoint):
        summary = _publish(db, link, message_id, body, kind, original, digest, len(raw))
    if signal is not None and summary["status"] == "pending":
        try:
            signal(endpoint, summary["id"])
        except OSError:
            pass  # The envelope is already durable and can be found at a later boundary.
    return summary


def _publish(db, link, message_id, body, kind, original, digest, size):
    if not _exists(db):
        if db.execute("PRAGMA user_version").fetchone()[0] != 1:
            raise store.StateConflict("The installed peer mailbox needs reconciliation.")
        db.execute(_SCHEMA)
        db.execute("CREATE INDEX peer_message_inbox ON peer_messages(link_id,seq DESC)")
        db.execute("PRAGMA user_version=2")
    link_id = link["id"]
    sender = _bindings(link, "source")[:3]
    duplicate = db.execute(
        f"""SELECT {_METADATA} {_JOIN}
            WHERE (m.sender_deployment,m.sender_lineage,m.sender_epoch,m.client_id)=(?,?,?,?)""",
        (*sender, message_id),
    ).fetchone()
    if duplicate is not None:
        if (
            duplicate["link_id"],
            duplicate["kind"],
            duplicate["reply_to"],
            duplicate["digest"],
        ) != (link_id, kind, original, digest):
            raise store.StateConflict("This peer message ID already binds a different request.")
        return _summary(duplicate)
    if original is not None:
        _reply(db, original, link)
    # Revocation makes the old payload ineligible for retrieval. Keep its
    # identity and receipt and reclaim the sender's retained body budget.
    db.execute(
        """UPDATE peer_messages SET body=NULL WHERE sender_deployment=? AND body IS NOT NULL
           AND EXISTS (SELECT 1 FROM peer_links WHERE id=peer_messages.link_id
                       AND revoked IS NOT NULL)""",
        (sender[0],),
    )
    used = db.execute(
        """SELECT COALESCE(SUM(size),0) FROM peer_messages
           WHERE sender_deployment=? AND body IS NOT NULL""",
        (sender[0],),
    ).fetchone()[0]
    if used + size > mail.DEPLOYMENT_PAYLOAD_LIMIT:
        raise store.StateConflict("This deployment reached its retained peer payload budget.")
    message = store.new_id()
    db.execute(
        """INSERT INTO peer_messages(id,link_id,sender_deployment,sender_lineage,sender_epoch,
                  client_id,kind,reply_to,body,digest,size,created,status)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'pending')""",
        (message, link_id, *sender, message_id, kind, original, body, digest, size, time.time()),
    )
    return _summary(db.execute(f"SELECT {_METADATA} {_JOIN} WHERE m.id=?", (message,)).fetchone())


def _recipient(deployment, root):
    return deployment.id, root.lineage, root.epoch, store.fingerprint(root.thread)


def _lookup(repo, root, field, value):
    deployment, state = peer_links._source(repo)
    with peer_links._links(state) as db:
        if _exists(db):
            row = db.execute(
                f"SELECT m.link_id {_JOIN} WHERE {_TARGET} AND m.{field}=?",
                (*_recipient(deployment, root), value),
            ).fetchone()
            if row is not None:
                return row["link_id"]
    raise store.StateConflict("No matching peer inbox item for this generation.")


def _body(row):
    if row["body"] is None:
        raise store.StateConflict("This peer payload is no longer retained.")
    raw = row["body"].encode("utf-8")
    if len(raw) != row["size"] or hashlib.sha256(raw).hexdigest() != row["digest"]:
        raise store.StateConflict("The peer message differs from its recorded payload.")
    return row["body"]


def operate(repo, root, args):
    """Claim, read or acknowledge only in the original paired recipient generation."""
    if not isinstance(args, dict) or not all(isinstance(value, str) for value in args.values()):
        raise ValueError("Peer mailbox arguments must be text fields.")
    action = args.get("action")
    if action in {"claim", "pickup"} and set(args) == {"action", "id"}:
        field, ref = "id", _reference(args["id"], MESSAGE_PREFIX, "message")
    elif action in {"read", "ack"} and {"action", "claim_id"} <= args.keys() <= (
        {"action", "claim_id", "disposition"} if action == "ack" else {"action", "claim_id"}
    ):
        field, ref = "claim_id", _reference(args["claim_id"], CLAIM_PREFIX, "claim")
    else:
        raise ValueError("Choose a supported peer claim, pickup, read or acknowledgment.")
    if action == "ack" and args.get("disposition", "handled") not in _DISPOSITIONS:
        raise ValueError("Choose handled, declined or held.")

    link_id = _lookup(repo, root, field, ref)
    with peer_links.authorized(repo, root, link_id, side="target") as (db, _, _):
        payload = ",body,digest,size" if action in {"pickup", "read"} else ""
        row = db.execute(
            f"SELECT id,claim_id,status{payload} FROM peer_messages WHERE link_id=? AND {field}=?",
            (link_id, ref),
        ).fetchone()
        if row is None:
            raise store.StateConflict("No matching peer inbox item for this generation.")
        if action == "ack":
            disposition = _DISPOSITIONS[args.get("disposition", "handled")]
            if row["status"] == "claimed":
                db.execute(
                    "UPDATE peer_messages SET status=?,acked=?,body=NULL WHERE id=?",
                    (disposition, time.time(), row["id"]),
                )
            elif row["status"] != disposition:
                raise store.StateConflict(
                    "This peer claim already has a different terminal receipt."
                )
            return True
        if action == "read":
            if row["status"] != "claimed":
                raise store.StateConflict("This peer claim is no longer open.")
            return {"body": _body(row)}
        if row["status"] not in {"pending", "claimed"}:
            raise store.StateConflict("This peer envelope has no available claim.")
        claim = row["claim_id"]
        if row["status"] == "pending":
            claim = store.new_id()
            db.execute(
                "UPDATE peer_messages SET claim_id=?,status='claimed',claimed=? WHERE id=?",
                (claim, time.time(), row["id"]),
            )
        result = {"id": MESSAGE_PREFIX + row["id"], "claim_id": CLAIM_PREFIX + claim}
        if action == "pickup":
            result["body"] = _body(row)
        return result


def inbox(repo, root):
    """List bounded metadata for the exact currently authenticated recipient."""
    deployment, state = peer_links._source(repo)
    with store.connect(deployment.directory, deployment.id, readonly=True) as ledger:
        peer_links.verify_actor(ledger, root)
        return _inbox_metadata(state, _TARGET, _recipient(deployment, root), 100)


def operator_metadata(deployment, *, lineage=None, limit=100):
    """Inspect incoming metadata for the operator's verified deployment."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("List up to 100 peer envelopes.")
    state = deployment.directory.parent.parent
    if lineage is None:
        return _inbox_metadata(state, "l.target_deployment=?", (deployment.id,), limit)
    lineage = peer_links._uuid(lineage, "recipient lineage")
    return _inbox_metadata(
        state, "l.target_deployment=? AND l.target_lineage=?", (deployment.id, lineage), limit
    )


def _inbox_metadata(state, condition, params, limit):
    from . import peer_notice

    with peer_links._links(state) as db:
        if not _exists(db):
            return []
        columns, tables = _METADATA, _JOIN
        if peer_notice._has_attempts(db):
            columns += ",a.outcome AS notice_outcome"
            tables += " LEFT JOIN peer_notice_attempts a ON a.message=m.id"
        return [
            _summary(row)
            for row in db.execute(
                f"SELECT {columns} {tables} WHERE {condition} ORDER BY m.seq DESC LIMIT ?",
                (*params, limit),
            )
        ]
