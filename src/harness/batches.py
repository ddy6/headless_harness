"""One operator grant, one exact root pair, one acknowledged handler, ordered receipts."""

import hashlib
import json
import os
import re
import stat
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import graph, lanes, mail, peer_links, store
from .lanes import digest, exact, require

TABLE = """CREATE TABLE IF NOT EXISTS service_batches(
 id TEXT PRIMARY KEY, coordinator TEXT, caretaker TEXT, grant_body TEXT, state TEXT,
 handler TEXT, receipts TEXT, revoked INTEGER DEFAULT 0)"""
SIDES = {"maintenance": "source", "coordinator": "target"}


def _private(path):
    f = Path(path)
    graph.require_private_path(f)
    info = f.lstat()
    require(
        f.resolve() == f
        and stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_uid == os.getuid()
        and not info.st_mode & 0o077
        and info.st_size <= 65536,
        "Private operator file required.",
    )
    with os.fdopen(os.open(f, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        require(os.fstat(stream.fileno())[:3] == info[:3], "Private file changed.")
        return stream.read(65537)


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _validate(g):
    exact(
        g,
        "link service url issue purpose authority gates expiry completion operations credentials ca",
        "payload",
    )
    for k in ("purpose", "authority", "gates", "completion"):
        lanes._evidence(g[k])
    require(
        g["service"] in ("gitlab", "jira")
        and re.fullmatch(r"https://127\.0\.0\.1:[1-9][0-9]{0,4}", g["url"])
        and urlsplit(g["url"]).port <= 65535,
        "Use the private HTTPS loopback fixture.",
    )
    pattern = (
        r"/api/v4/projects/[0-9]+/issues/[0-9]+"
        if g["service"] == "gitlab"
        else r"/rest/api/3/issue/[A-Z0-9]+-[0-9]+"
    )
    require(
        re.fullmatch(pattern, g["issue"])
        and type(g["expiry"]) is int
        and g["expiry"] > time.time(),
        "Review the exact unexpired issue.",
    )
    ops = g["operations"]
    require(
        ops
        in (["metadata"], ["metadata", "comments"], ["metadata", "comments", "post", "readback"]),
        "Use an ordered bounded read or comment batch.",
    )
    if "post" in ops:
        exact(g.get("payload"), "body")
    else:
        require("payload" not in g, "No write payload on a read batch.")
    require(
        isinstance(g["credentials"], dict)
        and g["credentials"]
        and g["credentials"].keys() <= SIDES.keys(),
        "Choose eligible handlers.",
    )
    for cred in g["credentials"].values():
        exact(cred, "path sha256")
        require(_sha(_private(cred["path"])) == cred["sha256"], "Check credential binding.")
    exact(g["ca"], "path sha256")
    _ca(g)


def _ca(g):
    ca = g["ca"]
    data = Path(ca["path"]).read_bytes()
    require(_sha(data) == ca["sha256"], "Fixture trust changed.")
    return data.decode("ascii")


def _public(row):
    grant = json.loads(row["grant_body"])
    return dict(
        grant=row["id"],
        state=row["state"],
        handler=row["handler"],
        revoked=bool(row["revoked"]),
        receipts=json.loads(row["receipts"]),
        scope={k: v for k, v in grant.items() if k not in ("credentials", "ca", "payload")},
        handlers=sorted(grant["credentials"]),
        payload_digest=digest(grant["payload"]) if "payload" in grant else None,
    )


def inventory(dep, lineage=None):
    if not peer_links.configured(dep):
        return []
    with peer_links._links(dep.directory.parent.parent) as db:
        if (
            db is None
            or not db.execute("SELECT 1 FROM sqlite_master WHERE name='service_batches'").fetchone()
        ):
            return []

        def describe(r):
            steps = []
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='service_signatures'").fetchone():
                steps = [
                    dict(item)
                    for item in db.execute(
                        "SELECT * FROM service_signatures WHERE batch=? ORDER BY rowid", (r["id"],)
                    )
                ]
            return dict(
                **_public(r), parties=[r["source_lineage"], r["target_lineage"]], decisions=steps
            )

        return [
            describe(r)
            for r in db.execute(
                """SELECT b.*,l.source_lineage,l.target_lineage FROM service_batches b JOIN peer_links l ON l.id=json_extract(b.grant_body,'$.link')
            WHERE (b.coordinator=? AND (? IS NULL OR l.target_lineage=?)) OR (b.caretaker=? AND (? IS NULL OR l.source_lineage=?))
            ORDER BY b.rowid DESC LIMIT 50""",
                (dep.id, lineage, lineage, dep.id, lineage, lineage),
            )
        ]


def _owners(dbs, link):
    origin = dbs[link["source_deployment"]]
    ledger = dbs[link["target_deployment"]]
    plan = lanes.load(ledger)
    require(plan and not lanes.load(origin), "A maintenance root must be outside the lane plan.")
    coord = plan["plan"]["coordinator"]
    owner = plan["owners"][coord]
    require(
        owner["lineage"] == link["target_lineage"] and owner == lanes._pin(ledger, coord),
        "The grant requires the enrolled coordinator.",
    )
    for side in ("source", "target"):
        db = dbs[link[side + "_deployment"]]
        row = mail._lookup(db, link[side + "_lineage"])
        root = mail.Root(row["id"], row["epoch"], row["native_thread"])
        require(not mail.notice_blocked(db, root), "Reconcile existing jobs and effects first.")


def operator(repo, args):
    dep, state = peer_links._source(repo)
    if args.action == "batch-grant":
        g = json.loads(_private(str(Path(args.file).absolute())))
        _validate(g)
        key = digest(g)
        with peer_links._links(state) as db:
            require(db is not None, "Grant the maintenance route first.")
            link = db.execute(
                "SELECT * FROM peer_links WHERE id=? AND target_deployment=? AND revoked IS NULL",
                (g["link"], dep.id),
            ).fetchone()
            require(link, "Review the maintenance-to-coordinator link.")
            pair = tuple(link[k] for k in peer_links._PAIR.split(", "))
        with (
            peer_links._bound_pair(state, pair) as (dbs, first, second),
            peer_links._links(state, write=True) as db,
        ):
            _owners(dbs, link)
            require(
                (first[0], second[0]) == (link["source_writer"], link["target_writer"])
                and db.execute(
                    "SELECT 1 FROM peer_links WHERE id=? AND revoked IS NULL", (g["link"],)
                ).fetchone(),
                "The link changed.",
            )
            db.execute(TABLE)
            db.execute(
                "INSERT OR IGNORE INTO service_batches VALUES(?,?,?,?, 'granted',NULL,'[]',0)",
                (key, dep.id, pair[0], store.encoded(g)),
            )
    elif args.action == "batch-revoke":
        with peer_links._links(state, write=True) as db:
            require(
                db
                and db.execute(
                    "UPDATE service_batches SET revoked=1 WHERE id=? AND coordinator=?",
                    (args.grant, dep.id),
                ).rowcount,
                "Unknown grant.",
            )
    rows = inventory(dep)
    return {"batches": rows, "message": store.encoded(rows)}


def _transport():
    # http.client can provide HTTPException even on a build without TLS.
    # Resolve the client and create its context before spending an attempt.
    try:
        from http.client import HTTPException, HTTPSConnection
        from ssl import PROTOCOL_TLS_CLIENT, SSLContext

        if not callable(HTTPSConnection):
            raise ImportError
        context = SSLContext(PROTOCOL_TLS_CLIENT)
    except (ImportError, OSError, TypeError, ValueError, NotImplementedError):
        raise store.StateConflict("HTTPS transport unavailable. No attempt reserved.") from None
    return HTTPSConnection, context, HTTPException


def _invoke(g, handler, op, client, context):
    cred = g["credentials"][handler]
    raw = _private(cred["path"])
    require(_sha(raw) == cred["sha256"], "Authentication changed.")
    headers = json.loads(raw)
    exact(headers, "PRIVATE-TOKEN" if g["service"] == "gitlab" else "Authorization")
    require(
        all(isinstance(s, str) and s and s.isascii() and s.isprintable() for s in headers.values()),
        "Authentication unavailable.",
    )
    context.load_verify_locations(cadata=_ca(g))
    conn = client("127.0.0.1", urlsplit(g["url"]).port, timeout=4, context=context)
    path = g["issue"]
    if op != "metadata":
        path += "/notes" if g["service"] == "gitlab" else "/comment"
    try:
        require(time.time() < g["expiry"], "Grant expired.")
        conn.request(
            "POST" if op == "post" else "GET",
            path,
            store.encoded(g["payload"]).encode() if op == "post" else None,
            {**headers, "Content-Type": "application/json"},
        )
        response = conn.getresponse()
        data = response.read(262145)
        require(
            len(data) <= 262144 and response.status == (201 if op == "post" else 200),
            "No successful bounded receipt.",
        )
        result = json.loads(data)
        receipt = dict(status=response.status, sha256=_sha(data), bytes=len(data))
        if op == "metadata":
            if g["service"] == "gitlab":
                require(
                    path == f"/api/v4/projects/{result['project_id']}/issues/{result['iid']}",
                    "Unexpected issue.",
                )
            else:
                require(path.endswith("/" + result["key"]), "Unexpected issue.")
            receipt["issue"] = path
        else:
            items = (
                [result]
                if op == "post"
                else (result if g["service"] == "gitlab" else result["comments"])
            )
            require(isinstance(items, list), "Invalid collection.")
            receipt["count"] = len(items)
            if "payload" in g:
                matched = [item for item in items if item["body"] == g["payload"]["body"]]
                if op == "comments":
                    require(not matched, "The marker already exists.")
                else:
                    require(len(matched) == 1, "Missing or duplicate comment.")
                    item = matched[0]
                    require(
                        item["author"]["username" if g["service"] == "gitlab" else "accountId"]
                        == handler,
                        "Foreign comment author.",
                    )
                    receipt.update(resource=str(item["id"]), author=handler)
        return receipt
    finally:
        conn.close()


def operate(repo, actor, args):
    op = args["op"]
    exact(args, "op grant role link" + (" handler" if op == "batch-ack" else ""))
    role = args["role"]
    require(role in SIDES, "Unknown batch role.")
    key = args["grant"]

    def lock():
        return peer_links.authorized(repo, actor, args["link"], side=SIDES[role], check=_owners)

    def lookup(db, link):
        row = db.execute("SELECT * FROM service_batches WHERE id=?", (key,)).fetchone()
        require(row and not row["revoked"], "Missing or revoked batch.")
        g = json.loads(row["grant_body"])
        require(
            digest(g) == key and g["link"] == link["id"] and time.time() < g["expiry"],
            "Expired or mismatched batch.",
        )
        return row, g, json.loads(row["receipts"])

    with lock() as (db, link, _):
        row, g, receipts = lookup(db, link)
        next_state, handler = row["state"], row["handler"]
        if op == "batch-request":
            require(
                role == "maintenance" and next_state == "granted",
                "Original maintenance request required.",
            )
            for other in db.execute(
                "SELECT * FROM service_batches WHERE state IN ('requested','active','unknown')"
            ):
                require(
                    other["state"] != "unknown"
                    and (
                        other["revoked"] or json.loads(other["grant_body"])["expiry"] <= time.time()
                    ),
                    "Reconcile the outstanding service batch first.",
                )
            next_state = "requested"
        elif op == "batch-ack":
            require(
                role == "coordinator"
                and next_state == "requested"
                and args["handler"] in g["credentials"],
                "Coordinator must acknowledge the exact grant and handler.",
            )
            next_state, handler = "active", args["handler"]
        else:
            action = op.removeprefix("batch-")
            require(handler == role, "This is not the acknowledged handler.")
            if next_state == "unknown":
                require(
                    action == "readback" and receipts[-1]["operation"] == "post",
                    "Unknown result. No replay.",
                )
            else:
                require(
                    next_state == "active" and g["operations"][len(receipts)] == action,
                    "This invocation is not next in scope.",
                )
            cred = g["credentials"][handler]
            require(_sha(_private(cred["path"])) == cred["sha256"], "Authentication changed.")
            _ca(g)
            client, context, http_error = _transport()
            require(time.time() < g["expiry"], "Grant expired.")
            attempt = store.new_id()
            receipts.append(
                dict(
                    operation=action,
                    id=attempt,
                    actor=actor.thread,
                    epoch=actor.epoch,
                    outcome="unknown",
                    created=time.time(),
                )
            )
            next_state = "unknown"
        if op in ("batch-request", "batch-ack"):
            db.execute(
                "CREATE TABLE IF NOT EXISTS service_signatures(batch TEXT,step TEXT,actor TEXT,epoch INTEGER,handler TEXT,created REAL,PRIMARY KEY(batch,step))"
            )
            db.execute(
                "INSERT INTO service_signatures VALUES(?,?,?,?,?,?)",
                (key, op, actor.thread, actor.epoch, handler, time.time()),
            )
        db.execute(
            "UPDATE service_batches SET state=?,handler=?,receipts=? WHERE id=?",
            (next_state, handler, store.encoded(receipts), key),
        )
        if next_state != "unknown":
            return dict(grant=key, state=next_state, handler=handler)
    # Durable reservation survives transport loss. Lock and validate both generations again.
    with lock() as (db, link, _):
        row, g, receipts = lookup(db, link)
        require(
            row["state"] == "unknown" and receipts[-1]["id"] == attempt,
            "Attempt superseded. Inspect the retained receipt.",
        )
        try:
            receipt = _invoke(g, handler, action, client, context)
        except (ValueError, KeyError, TypeError, OSError, http_error):
            raise store.UnresolvedEffect(
                "No verified service receipt. Retain this attempt and reconcile without resubmission."
            ) from None
        receipts[-1].update(outcome="confirmed", receipt=receipt)
        if action == "readback":
            if receipts[-2]["outcome"] == "unknown":
                receipts[-2]["outcome"] = "reconciled"
                receipts[-2]["readback"] = attempt
            else:
                require(
                    receipts[-2]["receipt"].get("resource") == receipt.get("resource"),
                    "Readback did not match the written resource.",
                )
        phase = "closed" if len(receipts) == len(g["operations"]) else "active"
        db.execute(
            "UPDATE service_batches SET state=?,receipts=? WHERE id=?",
            (phase, store.encoded(receipts), key),
        )
        return dict(grant=key, state=phase, handler=handler, receipts=receipts)
