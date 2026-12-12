"""Give the enrolled recipient at most one native hint per durable peer envelope."""

import time

from . import dispatch, peer_links, peer_mail, store

_SCHEMA = """CREATE TABLE IF NOT EXISTS peer_notice_attempts (
    message TEXT PRIMARY KEY REFERENCES peer_messages(id),
    id TEXT NOT NULL UNIQUE,
    receiver_endpoint TEXT NOT NULL,
    expected_turn TEXT,
    created REAL NOT NULL,
    outcome TEXT NOT NULL,
    receipt TEXT
)"""
_PAGE_SIZE = 32


def _has_attempts(db):
    return (
        db is not None
        and db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='peer_notice_attempts'"
        ).fetchone()
        is not None
    )


def _eligible(db):
    predicate = f"{peer_mail._TARGET} AND l.revoked IS NULL AND m.status='pending'"
    if _has_attempts(db):
        predicate += " AND NOT EXISTS (SELECT 1 FROM peer_notice_attempts a WHERE a.message=m.id)"
    return predicate


def unsettled(deployment, root, endpoint):
    """Inspect uncertain notices for the original generation across reconnects under the caller's ledger lock."""
    state = deployment.directory.parent.parent
    with peer_links._links(state) as db:
        if not _has_attempts(db):
            return None
        row = db.execute(
            f"""SELECT a.id {peer_mail._JOIN} JOIN peer_notice_attempts a ON a.message=m.id
                WHERE {peer_mail._TARGET}
                  AND a.outcome IN ('unknown','ambiguous')
                ORDER BY m.seq LIMIT 1""",
            peer_mail._recipient(deployment, root),
        ).fetchone()
        return row["id"] if row else None


def pending(deployment, actor):
    """Yield recipient-scoped candidates from a finite, paged metadata snapshot."""
    state = deployment.directory.parent.parent
    after = 0
    upper = None
    while True:
        with (
            store.connect(deployment.directory, deployment.id, readonly=True) as ledger,
            peer_links._links(state) as db,
        ):
            peer_links.verify_actor(ledger, actor)
            if not peer_mail._exists(db):
                return
            if upper is None:
                upper = db.execute("SELECT COALESCE(MAX(seq),0) FROM peer_messages").fetchone()[0]
            rows = db.execute(
                f"""SELECT m.seq,m.id {peer_mail._JOIN} WHERE {_eligible(db)}
                    AND m.seq>? AND m.seq<=? ORDER BY m.seq LIMIT ?""",
                (*peer_mail._recipient(deployment, actor), after, upper, _PAGE_SIZE),
            ).fetchall()
        for row in rows:
            yield peer_mail.MESSAGE_PREFIX + row["id"]
        if len(rows) < _PAGE_SIZE:
            return
        after = rows[-1]["seq"]


def receive(repo, actor, external_message_id, active_turn, request, *, inbox_first=False):
    """Revalidate the original route and commit one attempt before native input."""
    if not callable(request):
        return dispatch.NoticeResult(dispatch.NoticeOutcome.UNAVAILABLE)
    try:
        message = peer_mail._reference(external_message_id, peer_mail.MESSAGE_PREFIX, "message")
    except ValueError:
        return dispatch.NoticeResult(dispatch.NoticeOutcome.NOT_RESERVED)
    deployment, state = peer_links._source(repo)
    with peer_links._links(state) as db:
        row = (
            db.execute(
                f"SELECT m.link_id {peer_mail._JOIN} WHERE {_eligible(db)} AND m.id=?",
                (*peer_mail._recipient(deployment, actor), message),
            ).fetchone()
            if peer_mail._exists(db)
            else None
        )
    if row is None:
        return dispatch.NoticeResult(dispatch.NoticeOutcome.NOT_RESERVED)
    link_id = row["link_id"]
    condition = (
        dispatch.EndpointState.BUSY if active_turn is not None else dispatch.EndpointState.IDLE
    )
    endpoint = dispatch.NoticeEndpoint(actor.thread, actor.epoch, condition, active_turn)
    channel = dispatch.PeerChannel(endpoint, request)

    def reserve(reference, observed):
        with peer_links.authorized(repo, actor, link_id, side="target", for_notice=True) as (
            db,
            _,
            target_endpoint,
        ):
            if not db.execute(
                "SELECT 1 FROM peer_messages WHERE id=? AND link_id=? AND status='pending'",
                (message, link_id),
            ).fetchone():
                return None
            db.execute(_SCHEMA)
            attempt = store.new_id()
            inserted = db.execute(
                """INSERT INTO peer_notice_attempts(message,id,receiver_endpoint,expected_turn,
                                                    created,outcome)
                   VALUES(?,?,?,?,?,'unknown') ON CONFLICT(message) DO NOTHING""",
                (
                    message,
                    attempt,
                    store.fingerprint(target_endpoint),
                    observed.active_turn_id,
                    time.time(),
                ),
            )
            if inserted.rowcount:
                return dispatch.NoticeReservation(
                    attempt, reference, observed.root_id, observed.epoch, observed.active_turn_id
                )
            return None

    try:
        result = dispatch.notify_once(
            external_message_id,
            endpoint,
            reserve=reserve,
            sender=channel.send,
            steer=None if inbox_first else channel.send,
        )
    except peer_links.ReturnPending:
        return dispatch.NoticeResult(dispatch.NoticeOutcome.HELD)
    except store.StateConflict:
        return dispatch.NoticeResult(dispatch.NoticeOutcome.NOT_RESERVED)
    if result.reservation is not None:
        # The authority was consumed at reservation. Preserve its receipt even
        # if the grant or a generation changes while native input is in flight.
        with peer_links._links(state, write=True) as db:
            db.execute(
                """UPDATE peer_notice_attempts SET outcome=?,receipt=?
                   WHERE message=? AND id=? AND outcome='unknown'""",
                (
                    result.outcome.value,
                    result.receipt.receipt_id if result.receipt else None,
                    message,
                    result.reservation.attempt_id,
                ),
            )
    return result
