"""Private peer mail. The native adapter supplies verified actors at a work boundary."""

import hashlib
import json
import math
import os
import re
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import dispatch, store, waits

INLINE_LIMIT = 4096
PAYLOAD_LIMIT = 256 * 1024
DEPLOYMENT_PAYLOAD_LIMIT = 64 * 1024 * 1024
TOKEN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}\Z")


@dataclass(frozen=True)
class Root:
    lineage: str
    epoch: int
    thread: str


class MailWindow:
    """One local operation, bounded by the earliest applicable envelope expiry."""

    def __init__(self, now=None):
        self.fixed = now
        self.last = time.time() if now is None else now
        self.expires = None

    def check(self, floor=None):
        now = time.time() if self.fixed is None else self.fixed
        if not math.isfinite(now) or now < self.last or (floor is not None and now < floor):
            raise store.StateConflict("Local mail clock moved backwards.")
        if self.expires is not None and now >= self.expires:
            raise store.StateConflict("Local mail expired during the operation.")
        self.last = now
        return now

    def limit(self, expires, floor=None):
        if expires is not None:
            if self.expires is None or expires < self.expires:
                self.expires = expires
            self.check(floor)

    @contextmanager
    def release(self):
        yield
        if self.expires is not None:
            self.check()

    @contextmanager
    def transaction(self, db, *, inside=False):
        # Roll back on a late write. If commit itself stalls, keep the durable
        # receipt but withhold the result, including any requested body.
        with self.release(), nullcontext() if inside else store.transaction(db), self.release():
            yield


_PROJECTION = """SELECT l.id,l.alias,l.epoch,g.native_thread,g.phase,s.spec FROM lineages l
    JOIN generations g ON g.lineage=l.id AND g.epoch=l.epoch
    JOIN launch_intents i ON i.lineage=l.id AND i.epoch=l.epoch
    LEFT JOIN launch_specs s ON s.intent=i.id WHERE l.retired=0"""


def _lookup(db, value, *, alias=False, parked=False):
    field = "alias" if alias else "id"
    row = db.execute(_PROJECTION + f" AND l.{field}=?", (value,)).fetchone()
    if (
        row is None
        or not row["native_thread"]
        or row["phase"] not in (("active", "parked") if parked else ("active",))
    ):
        raise store.StateConflict("The addressed lineage has no active verified root.")
    return row


def _actor(db, root):
    row = _lookup(db, root.lineage)
    if (root.epoch, root.thread) != (row["epoch"], row["native_thread"]):
        raise store.StateConflict("The caller no longer owns this binding.")
    return row


def approve_roles(db, routes):
    with store.transaction(db):
        existing = {
            tuple(row)
            for row in db.execute("SELECT source,target FROM mail_routes WHERE scope='role'")
        }
        desired = {(source, target) for source, targets in routes.items() for target in targets}
        if existing == desired:
            return
        db.execute("DELETE FROM mail_routes WHERE scope='role'")
        db.executemany(
            "INSERT INTO mail_routes VALUES('role',?,?)",
            sorted(desired),
        )
        if existing - desired:
            for row in db.execute(
                "SELECT id,sender,recipient FROM messages WHERE status IN ('pending','claimed')"
            ).fetchall():
                try:
                    source = _lookup(db, row["sender"], parked=True)
                    target = _lookup(db, row["recipient"], parked=True)
                except store.StateConflict:
                    continue
                if not _allowed(db, source, target):
                    db.execute("UPDATE messages SET status='held' WHERE id=?", (row["id"],))


def _allowed(db, source, target):
    source_role = json.loads(source["spec"] or "{}").get("role")
    target_role = json.loads(target["spec"] or "{}").get("role")
    return source["id"] != target["id"] and bool(
        db.execute(
            """SELECT 1 FROM mail_routes WHERE (scope='lineage' AND source=? AND target=?)
        OR (scope='role' AND source=? AND target=?) LIMIT 1""",
            (source["id"], target["id"], source_role, target_role),
        ).fetchone()
    )


def inspect_route(db, source_alias, target_alias):
    """Describe a directional grant and its recorded endpoints."""
    endpoints = []
    for alias in (source_alias, target_alias):
        row = db.execute(_PROJECTION + " AND l.alias=?", (alias,)).fetchone()
        if row is None:
            raise store.StateConflict(f"No current launch generation for seat {alias}.")
        endpoints.append(row)
    source, target = endpoints

    def endpoint(row):
        spec = json.loads(row["spec"] or "{}")
        return {
            "alias": row["alias"],
            "lineage": row["id"],
            "epoch": row["epoch"],
            "provider": spec.get("provider", "codex"),
            "phase": row["phase"],
            "bound": bool(row["native_thread"]),
        }

    return {
        "source": endpoint(source),
        "target": endpoint(target),
        "route_approved": _allowed(db, source, target),
        "sender_binding_ready": bool(source["native_thread"]) and source["phase"] == "active",
        "recipient_binding_ready": bool(target["native_thread"])
        and target["phase"] in ("active", "parked"),
    }


def peers(db, alias=None):
    source = _lookup(db, alias, alias=True) if alias else None
    return [
        {
            "alias": row["alias"],
            "lineage": row["id"],
            "epoch": row["epoch"],
            "availability": row["phase"],
        }
        for row in db.execute(_PROJECTION + " ORDER BY l.alias")
        if row["native_thread"] and (source is None or _allowed(db, source, row))
    ]


def _sync_assets(assets):
    fd = os.open(assets, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _discard_attachment(db, path, original):
    # The deployment lock spans rollback and this read of committed references.
    # A previous publication may even have been missing its file before the link.
    if db.execute(
        """SELECT 1 FROM messages m WHERE m.digest=? AND m.inline IS NULL
           AND NOT EXISTS (SELECT 1 FROM message_tombstones z WHERE z.message=m.id)""",
        (path.name,),
    ).fetchone():
        return
    store.private_dir(path.parent)
    try:
        current = path.lstat()
    except FileNotFoundError:
        return
    if not os.path.samestat(original, current) or current.st_nlink != 1:
        return
    if hashlib.sha256(path.read_bytes()).hexdigest() != path.name:
        raise store.StateConflict("Attachment changed during rollback. Reconcile with its owner.")
    path.unlink()
    _sync_assets(path.parent)


def _attachment(db, directory, digest, raw):
    store.private_dir(directory)
    assets = directory / "attachments"
    assets.mkdir(mode=0o700, exist_ok=True)
    store.private_dir(assets)
    path = assets / digest
    with NamedTemporaryFile(dir=assets.parent, prefix=".payload-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        original = temporary.lstat()
        store.on_rollback(db, _discard_attachment, db, path, original)
        try:
            os.link(temporary, path)
        except FileExistsError:
            if path.is_symlink() or not path.is_file() or path.read_bytes() != raw:
                raise store.StateConflict("An attachment differs from its immutable digest.")
        _sync_assets(assets)
    finally:
        temporary.unlink(missing_ok=True)


def _message(db, message_id):
    row = db.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
    if row is None:
        raise store.StateConflict("Unknown message ID.")
    return row


def _summary(row):
    return {
        key: row[key]
        for key in (
            "id",
            "sender",
            "sender_epoch",
            "recipient",
            "recipient_epoch",
            "kind",
            "reply_to",
            "digest",
            "size",
            "created",
            "expires",
            "status",
        )
    }


def notice_blocked(db, recipient):
    return bool(
        waits.open_for(db, recipient)
        or db.execute(
            """SELECT 1 FROM jobs WHERE lineage=? AND (state IN ('running','unknown') OR needs_inspection=1)
        UNION ALL SELECT 1 FROM effects WHERE lineage=? AND status='unknown' LIMIT 1""",
            (recipient.lineage, recipient.lineage),
        ).fetchone()
    )


def publish(
    db,
    directory,
    root,
    *,
    to,
    kind,
    body,
    message_id=None,
    reply_to=None,
    expires=None,
    now=None,
    _inside=False,
    window=None,
):
    address = to
    if isinstance(to, str) and to.startswith(("generation:", "seat:")):
        to = to.split(":", 1)[1]
    window = window or MailWindow(now)
    message_id = store.new_id() if message_id is None else message_id
    if not all(isinstance(v, str) and TOKEN.fullmatch(v) for v in (message_id, kind, to)):
        raise ValueError("Invalid message ID, recipient or kind.")
    if not _inside and kind in ("lane-request", "lane-result", "delegated"):
        raise store.StateConflict("Reserved coordination message kind.")
    if expires is not None and not math.isfinite(expires):
        raise ValueError("Invalid expiry.")
    raw = store.encoded(body).encode()
    if len(raw) > PAYLOAD_LIMIT:
        raise ValueError("Message exceeds the private payload limit.")
    digest = hashlib.sha256(raw).hexdigest()
    with window.transaction(db, inside=_inside):
        source = _actor(db, root)
        request = _message(db, reply_to) if reply_to else None
        if request and request["expires"] is not None:
            if expires is None:
                expires = request["expires"]
            elif expires > request["expires"]:
                raise store.StateConflict("A reply cannot outlive its request.")
        prior = db.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
        if prior:
            identity = ("sender", "address", "kind", "digest", "reply_to", "expires")
            if tuple(prior[k] for k in identity) != (
                root.lineage,
                address,
                kind,
                digest,
                reply_to,
                expires,
            ):
                raise store.StateConflict("Message ID already binds a different request.")
            return _summary(prior)
        window.limit(expires)
        if request:
            if request["kind"] == "lane-request" and not _inside:
                raise store.StateConflict("Return lane decisions through the coordinator pass.")
            if db.execute("SELECT 1 FROM messages WHERE reply_to=?", (reply_to,)).fetchone():
                raise store.StateConflict("The original request already consumed its reply.")
            target = _lookup(db, request["sender"], parked=True)
            if to not in (target["alias"], target["id"]):
                raise store.StateConflict("Reply does not address the immutable request sender.")
            if request["recipient"] != root.lineage or request["status"] not in {
                "claimed",
                "acked",
            }:
                raise store.StateConflict("The request needs an authorized claim before reply.")
            original = db.execute("SELECT * FROM claims WHERE message=?", (reply_to,)).fetchone()
            if (original["parent"], original["epoch"]) != (root.thread, root.epoch):
                raise store.StateConflict("Reconcile the predecessor claim before replying.")
            if (
                request["status"] == "claimed"
                or request["address"].startswith(("generation:", "seat:"))
            ) and (
                original["sender_parent"],
                original["sender_epoch"],
            ) != (target["native_thread"], target["epoch"]):
                raise store.StateConflict("Reconcile the claim after the request sender refreshed.")
            if expires is not None:
                window.check(max(request["created"], original["claimed"], original["acked"] or 0))
            if not _allowed(db, target, source):
                raise store.StateConflict("The original request route is no longer approved.")
        else:
            found = db.execute("SELECT id FROM lineages WHERE id=? AND retired=0", (to,)).fetchone()
            target = _lookup(db, to, alias=not found, parked=True)
        if not _allowed(db, source, target):
            raise store.StateConflict("No approved directional route.")
        window.check()
        retained = db.execute(
            """SELECT COALESCE(SUM(m.size),0) FROM messages m WHERE NOT EXISTS
               (SELECT 1 FROM message_tombstones z WHERE z.message=m.id)"""
        ).fetchone()[0]
        if retained + len(raw) > DEPLOYMENT_PAYLOAD_LIMIT:
            raise store.StateConflict(
                "Deployment payload budget reached. Inspect retention and eligible retired mail."
            )
        inline = raw.decode() if len(raw) <= INLINE_LIMIT else None
        if inline is None:
            window.check()
            _attachment(db, directory, digest, raw)
        created = window.check()
        db.execute(
            """INSERT INTO messages(id,sender,sender_epoch,recipient,recipient_epoch,address,
            kind,reply_to,digest,size,inline,created,expires,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'pending')""",
            (
                message_id,
                root.lineage,
                root.epoch,
                target["id"],
                target["epoch"],
                address,
                kind,
                reply_to,
                digest,
                len(raw),
                inline,
                created,
                expires,
            ),
        )
        store.event(
            db,
            "mail-published",
            root.lineage,
            root.epoch,
            {
                "id": message_id,
                "address": address,
                "recipient": target["id"],
                "epoch": target["epoch"],
            },
        )
        return _summary(_message(db, message_id))


def inbox(db, alias=None, *, limit=100):
    if not 1 <= limit <= 100:
        raise ValueError("List up to 100 envelopes.")
    where = (
        "WHERE recipient IN (SELECT id FROM lineages WHERE alias=? AND retired=0)" if alias else ""
    )
    args = (alias, limit) if alias else (limit,)
    return [
        {
            **_summary(row),
            "next_action": {
                "claimed": "Return to the original claim owner.",
                "pending": "Check the recipient at its next authorized mail boundary.",
                "held": "Inspect the route, claim and recorded delivery disposition.",
            }.get(row["status"], "Retain the terminal receipt."),
        }
        for row in db.execute(f"SELECT * FROM messages {where} ORDER BY seq DESC LIMIT ?", args)
    ]


def _eligible(db, row, window):
    """Commit a durable hold for revoked policy or expiry. Parked peers can resume later."""
    if row["status"] not in {"pending", "claimed"}:
        return None
    if row["expires"] is not None and window.check(row["created"]) >= row["expires"]:
        db.execute("UPDATE messages SET status='expired' WHERE id=?", (row["id"],))
        return None
    try:
        source, target = _lookup(db, row["sender"]), _lookup(db, row["recipient"])
    except store.StateConflict:
        return None
    if row["address"].startswith(("generation:", "seat:")):
        if source["epoch"] != row["sender_epoch"]:
            return None
        if target["epoch"] != row["recipient_epoch"]:
            if (
                not row["address"].startswith("seat:")
                or (
                    row["status"] == "claimed"
                    and not db.execute(
                        "SELECT 1 FROM claims WHERE message=? AND parent=? AND epoch=?",
                        (row["id"], target["native_thread"], target["epoch"]),
                    ).fetchone()
                )
                or db.execute(
                    "SELECT 1 FROM delivery_attempts WHERE message=?", (row["id"],)
                ).fetchone()
            ):
                return None
    if not _allowed(db, source, target):
        db.execute("UPDATE messages SET status='held' WHERE id=?", (row["id"],))
        return None
    window.limit(row["expires"], row["created"])
    return source, target


def claim(db, root, message_id, *, now=None, resume_owned=False, read_from=None, window=None):
    """Claim once and optionally return the verified body in the same transaction."""
    window = window or MailWindow(now)
    with window.transaction(db):
        _actor(db, root)
        row = _message(db, message_id)
        if row["recipient"] != root.lineage:
            raise store.StateConflict("Another lineage owns this inbox.")
        if resume_owned and row["status"] == "claimed":
            saved = db.execute(
                "SELECT id FROM claims WHERE message=? AND parent=? AND epoch=? AND owner=?",
                (message_id, root.thread, root.epoch, root.thread),
            ).fetchone()
            if not saved or not _owned_claim(db, root, root.thread, saved["id"], window):
                return None
            result = {"message": message_id, "claim": saved["id"], "owner": root.thread}
        else:
            result = _claim(db, root, root.thread, row, window)
        if result is not None and read_from is not None:
            result["body"] = _read_body(read_from, row)
        return result


def _claim(db, root, owner, row, window):
    ends = _eligible(db, row, window)
    if not ends or row["status"] != "pending":
        return None
    source, _ = ends
    if row["recipient_epoch"] != root.epoch:
        store.event(
            db,
            "mail-address-claimed",
            root.lineage,
            root.epoch,
            {"message": row["id"], "original": row["recipient_epoch"]},
        )
    token = store.new_id()
    now = window.check()
    db.execute(
        "INSERT INTO claims(message,id,parent,epoch,owner,sender_parent,sender_epoch,claimed) VALUES(?,?,?,?,?,?,?,?)",
        (
            row["id"],
            token,
            root.thread,
            root.epoch,
            owner,
            source["native_thread"],
            source["epoch"],
            now,
        ),
    )
    db.execute("UPDATE messages SET status='claimed' WHERE id=?", (row["id"],))
    return {"message": row["id"], "claim": token, "owner": owner}


def _claim_owner(db, root, owner, token):
    _actor(db, root)
    claim = db.execute("SELECT * FROM claims WHERE id=?", (token,)).fetchone()
    if claim is None or (claim["parent"], claim["epoch"], claim["owner"]) != (
        root.thread,
        root.epoch,
        owner,
    ):
        raise store.StateConflict("The claim requires its original verified owner.")
    return claim


def _owned_claim(db, root, owner, token, window):
    claim = _claim_owner(db, root, owner, token)
    row = _message(db, claim["message"])
    ends = _eligible(db, row, window)
    if row["recipient"] != root.lineage or not ends:
        return None
    source, _ = ends
    if (claim["sender_parent"], claim["sender_epoch"]) != (
        source["native_thread"],
        source["epoch"],
    ):
        raise store.StateConflict("The claim sender refreshed. Reconcile the original claim.")
    if (
        owner != root.thread
        and not db.execute(
            "SELECT 1 FROM child_bindings WHERE child=? AND parent=? AND lineage=? AND epoch=?",
            (owner, root.thread, root.lineage, root.epoch),
        ).fetchone()
    ):
        raise store.StateConflict("The claimed handler is no longer bound to this parent.")
    window.limit(row["expires"], claim["claimed"])
    return row


def read_claim(db, directory, root, owner, token, *, verify_owner=None, window=None):
    window = window or MailWindow()
    with window.transaction(db):
        if verify_owner:
            verify_owner(db)
        row = _owned_claim(db, root, owner, token, window)
        if row is None:
            return None
        return _read_body(directory, row)


def _read_body(directory, row):
    if row["inline"] is None:
        assets = directory / "attachments"
        store.private_dir(assets)
        path = assets / row["digest"]
        if path.is_symlink() or not path.is_file() or path.stat().st_size != row["size"]:
            raise store.StateConflict("The claimed attachment needs reconciliation.")
        raw = path.read_bytes()
    else:
        raw = row["inline"].encode()
    if hashlib.sha256(raw).hexdigest() != row["digest"]:
        raise store.StateConflict("The claimed body differs from its digest.")
    return json.loads(raw)


def acknowledge(
    db,
    root,
    owner,
    token,
    *,
    effect=None,
    disposition="handled",
    now=None,
    verify_owner=None,
    window=None,
):
    statuses = {"handled": "acked", "declined": "declined", "held": "held"}
    if disposition not in statuses:
        raise ValueError("Choose handled, declined or held.")
    window = window or MailWindow(now)
    with window.transaction(db):
        if verify_owner:
            verify_owner(db)
        saved = _claim_owner(db, root, owner, token)
        if saved["acked"] is not None:
            row = _message(db, saved["message"])
            if row["status"] == statuses[disposition] and (
                effect is None or effect == saved["effect"]
            ):
                return True
            raise store.StateConflict("The claim already has a different terminal receipt.")

        row = _owned_claim(db, root, owner, token, window)
        if row is None:
            return False
        reserved = db.execute("SELECT effect FROM claims WHERE id=?", (token,)).fetchone()[0]
        if effect is not None and effect != reserved:
            raise store.StateConflict("The supplied effect is not reserved for this claim.")
        effect = reserved
        if effect:
            prior = db.execute("SELECT * FROM effects WHERE id=?", (effect,)).fetchone()
            if not prior or (prior["lineage"], prior["epoch"]) != (root.lineage, root.epoch):
                raise store.StateConflict("The effect belongs to a different binding.")
            if prior["status"] == "denied" and disposition == "handled":
                raise store.StateConflict(
                    "A denied effect requires a held or declined disposition."
                )
            if prior["status"] == "unknown":
                raise store.UnresolvedEffect("Resolve the original effect before acknowledging.")
        now = window.check()
        db.execute("UPDATE messages SET status=? WHERE id=?", (statuses[disposition], row["id"]))
        db.execute("UPDATE claims SET acked=?,effect=? WHERE id=?", (now, effect, token))
        return True


def attempt_notice(connect, root, message_id, endpoint, *, sender=None, steer=None, now=None):
    window = MailWindow(now)

    def reserve(mid, observed):
        with connect() as db, window.transaction(db):
            _actor(db, root)
            row = _message(db, mid)
            if row["sender"] != root.lineage:
                raise store.StateConflict("Only the publishing lineage may notify.")
            ends = _eligible(db, row, window)
            if row["status"] != "pending" or not ends:
                return None
            target = ends[1]
            if (target["native_thread"], target["epoch"]) != (observed.root_id, observed.epoch):
                return None
            recipient = Root(target["id"], target["epoch"], target["native_thread"])
            if notice_blocked(db, recipient) or root.epoch != row["sender_epoch"]:
                return None
            if row["recipient_epoch"] != recipient.epoch:
                if not row["address"].startswith("seat:"):
                    return None
                store.event(
                    db,
                    "mail-address-resolved",
                    recipient.lineage,
                    recipient.epoch,
                    {"message": mid, "original": row["recipient_epoch"]},
                )
            attempt = store.new_id()
            window.check()
            inserted = db.execute(
                """INSERT INTO delivery_attempts VALUES(?,?,?,?,?,?,'unknown',NULL)
                ON CONFLICT(message) DO NOTHING""",
                (mid, attempt, root.thread, root.epoch, observed.root_id, observed.epoch),
            )
            if inserted.rowcount:
                return dispatch.NoticeReservation(
                    attempt, mid, observed.root_id, observed.epoch, observed.active_turn_id
                )
        return None

    def checked(send):
        def submit(reservation):
            window.check()
            with window.release():
                return send(reservation)

        return submit if send is not None else None

    result = dispatch.notify_once(
        message_id, endpoint, reserve=reserve, sender=checked(sender), steer=checked(steer)
    )
    if result.reservation:
        with connect() as db, store.transaction(db):
            db.execute(
                """UPDATE delivery_attempts SET outcome=?, receipt=? WHERE id=? AND outcome='unknown'""",
                (
                    result.outcome.value,
                    result.receipt.receipt_id if result.receipt else None,
                    result.reservation.attempt_id,
                ),
            )
            if result.outcome == dispatch.NoticeOutcome.DENIED:
                db.execute(
                    "UPDATE messages SET status='held' WHERE id=? AND status IN ('pending','claimed')",
                    (message_id,),
                )
    elif endpoint.state == dispatch.EndpointState.DENIED:
        with connect() as db, store.transaction(db):
            _actor(db, root)
            row = _message(db, message_id)
            if row["sender"] == root.lineage:
                target = _lookup(db, row["recipient"])
                if (target["native_thread"], target["epoch"]) == (endpoint.root_id, endpoint.epoch):
                    db.execute(
                        "UPDATE messages SET status='held' WHERE id=? AND status IN ('pending','claimed')",
                        (message_id,),
                    )
    return result


def notify_published(connect, root, envelope, resolve):
    """After commit, resolve the enrolled recipient's channel or leave the mail pending."""
    if envelope["status"] != "pending":
        return dispatch.NoticeResult(dispatch.NoticeOutcome.NOT_RESERVED)
    try:
        channel = resolve(envelope["recipient"])
    except OSError:
        return dispatch.NoticeResult(dispatch.NoticeOutcome.UNAVAILABLE)
    if channel is None:
        return dispatch.NoticeResult(dispatch.NoticeOutcome.UNAVAILABLE)
    return attempt_notice(
        connect, root, envelope["id"], channel.endpoint, sender=channel.send, steer=channel.send
    )


def boundary(db, root, active_seconds, *, observe, wait_owner=waits.mail_owner, now=None):
    """Process one natural work boundary. Observe reads a certified child snapshot only when due."""
    window = MailWindow(now)
    now = window.last
    actor = _actor(db, root)
    pending = """SELECT m.* FROM messages m JOIN lineages l ON l.id=m.sender AND l.retired=0
        JOIN generations g ON g.lineage=l.id AND g.epoch=l.epoch AND g.phase='active'
        WHERE m.recipient=? AND m.status='pending' ORDER BY m.seq"""
    first = db.execute(
        pending + " LIMIT 1",
        (root.lineage,),
    ).fetchone()
    if first is None or not dispatch.dispatch_due(active_seconds, now - first["created"], 1):
        return dispatch.DispatchResult(dispatch.DispatchStatus.NOT_DUE)
    spec = json.loads(actor["spec"] or "{}")
    configured = tuple(
        dispatch.HandlerSlot(name, spec["slots"][name]["role"], spec["slots"][name]["count"])
        for name in spec.get("peer_mail_handlers", [])
    )
    observed = tuple(observe())

    def state():
        _actor(db, root)
        bound = {
            r["child"]: r
            for r in db.execute(
                """SELECT b.* FROM child_bindings b JOIN child_duties d ON d.child=b.child
                WHERE b.lineage=? AND b.epoch=? AND b.parent=? AND d.duty='peer-mail'""",
                (root.lineage, root.epoch, root.thread),
            )
        }
        matches = tuple(
            c
            for c in observed
            if c.child_id in bound
            and (bound[c.child_id]["slot"], bound[c.child_id]["role"]) == (c.slot, c.role)
        )
        owner = wait_owner(db, root) if wait_owner else None
        return dispatch.BoundaryState(root.thread, root.epoch, configured, matches, owner)

    def take(child, limit):
        with window.transaction(db):
            fresh = state()
            selected = dispatch.select_handler(
                fresh.configured,
                fresh.bindings,
                parent_id=root.thread,
                epoch=root.epoch,
                wait_owner_id=fresh.wait_owner_id,
            )
            if selected.child != child:
                return []
            rows = db.execute(
                pending + " LIMIT ?",
                (root.lineage, limit),
            ).fetchall()
            return [
                receipt
                for row in rows
                if (receipt := _claim(db, root, child.child_id, row, window))
            ]

    return dispatch.dispatch_boundary(
        active_seconds,
        now - first["created"],
        dispatch.MAX_BATCH,
        load_state=state,
        claim_batch=take,
    )


def reserve_claim_effect(db, root, owner, token, effect_id, kind, request):
    """Pin a single attempt to this exact claim before a non-idempotent action."""
    if not TOKEN.fullmatch(effect_id) or not TOKEN.fullmatch(kind):
        raise ValueError("Invalid claim effect identifier or kind.")
    window = MailWindow()
    with window.transaction(db):
        row = _owned_claim(db, root, owner, token, window)
        if row is None:
            return False
        old = db.execute("SELECT effect FROM claims WHERE id=?", (token,)).fetchone()[0]
        if old or db.execute("SELECT 1 FROM effects WHERE id=?", (effect_id,)).fetchone():
            raise store.UnresolvedEffect("Reconcile the reserved claim effect before continuing.")
        fingerprint = store.fingerprint(store.encoded(request))
        window.check()
        db.execute(
            "INSERT INTO effects VALUES(?,?,?,?,?,'unknown',NULL)",
            (effect_id, root.lineage, root.epoch, kind, fingerprint),
        )
        db.execute("UPDATE claims SET effect=? WHERE id=?", (effect_id, token))
        store.event(
            db, "claim-effect-reserved", root.lineage, root.epoch, {"claim": token, "id": effect_id}
        )
        return True


def grant_lineages(db, source_alias, target_alias, *, allowed):
    with store.transaction(db):
        source = _lookup(db, source_alias, alias=True, parked=True)
        target = _lookup(db, target_alias, alias=True, parked=True)
        if source["id"] == target["id"]:
            raise ValueError("A peer route needs two distinct lineages.")
        key = (source["id"], target["id"])
        if allowed:
            db.execute("INSERT INTO mail_routes VALUES('lineage',?,?) ON CONFLICT DO NOTHING", key)
        else:
            db.execute(
                "DELETE FROM mail_routes WHERE scope='lineage' AND source=? AND target=?", key
            )
            if not _allowed(db, source, target):
                db.execute(
                    "UPDATE messages SET status='held' WHERE sender=? AND recipient=? AND status IN ('pending','claimed')",
                    key,
                )
        effective = _allowed(db, source, target)
        store.event(
            db,
            "lineage-route",
            source["id"],
            source["epoch"],
            {"target": target["id"], "allowed": allowed, "effective": effective},
        )
        return {
            "source": source["id"],
            "target": target["id"],
            "named_grant": allowed,
            "effective": effective,
        }
