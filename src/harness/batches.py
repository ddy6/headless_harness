"""One operator grant, one exact root pair, one acknowledged handler, ordered receipts."""

import hashlib
import json
import os
import re
import stat
import time
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import urlsplit

from . import graph, lanes, mail, peer_links, store
from .lanes import digest, exact, require

TABLE = """CREATE TABLE IF NOT EXISTS service_batches(
 id TEXT PRIMARY KEY, coordinator TEXT, caretaker TEXT, grant_body TEXT, state TEXT,
 handler TEXT, receipts TEXT, revoked INTEGER DEFAULT 0)"""
SIDES = {"maintenance": "source", "coordinator": "target"}
_dispatch_floor = ContextVar("batch_dispatch_floor", default=0)


def _object(pairs):
    value = dict(pairs)
    require(len(value) == len(pairs), "Duplicate JSON key.")
    return value


def _load(raw):
    return json.loads(raw, object_pairs_hook=_object)


def _endpoint(g):
    url = g["url"]
    if "principals" not in g:
        require(
            isinstance(url, str) and re.fullmatch(r"https://127\.0\.0\.1:[1-9][0-9]{0,4}", url),
            "Use a private loopback fixture or bind the external principals.",
        )
    else:
        identities = g["principals"]
        require(
            isinstance(identities, dict)
            and isinstance(g["credentials"], dict)
            and identities.keys() == g["credentials"].keys()
            and all(
                isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_.:@-]{1,128}", v)
                for v in identities.values()
            )
            and len(set(identities.values())) == len(identities),
            "Bind a distinct account to each eligible handler.",
        )
        label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
        require(
            isinstance(url, str)
            and len(url) <= 270
            and re.fullmatch(rf"https://(?:{label}\.)+[a-z]{{2,63}}(?::[1-9][0-9]{{0,4}})?", url),
            "Use the exact reviewed HTTPS origin without redirects or user information.",
        )
    return urlsplit(url)


def _envelope(g):
    # Older adapters must fail the grant digest check, never dispatch to a legacy URL.
    envelope = dict(
        link=g["link"],
        expiry=g["expiry"],
        version=2,
        framing="bounded-http-v1",
        service=g["service"],
        credentials=dict.fromkeys(g["credentials"]),
        payload=g,
    )
    if g["service"] == "jira" and "principals" in g and "comments" in g["operations"]:
        # Both generations check the entire envelope. Do not carry an older page
        # decision into a write, or let an older handler process this grant.
        envelope["pagination"] = "jira-single-page-v1"
    if g["service"] == "jira" and isinstance(g.get("payload", {}).get("body"), dict):
        # Keep prior comparisons out of new writes and uncertain POST recovery.
        envelope["document"] = "jira-typed-body-v1"
    return envelope


def _scope(row):
    saved = _load(row["grant_body"])
    return saved["payload"] if saved.get("version") == 2 else saved


def _clock(g, floor=0):
    now = time.time()
    require(floor <= now < g["expiry"], "Expired or reversed account clock.")
    return now


def _history(db, row, g, link):
    # Recheck the actual two owners and the ordered journal, including after a restart.
    receipts = _load(row["receipts"])
    phase = row["state"]
    require(
        phase in ("granted", "requested", "active", "unknown", "closed")
        and row["caretaker"] == link["source_deployment"]
        and row["coordinator"] == link["target_deployment"],
        "Reconcile the original batch parties.",
    )
    steps = []
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='service_signatures'").fetchone():
        steps = db.execute(
            "SELECT * FROM service_signatures WHERE batch=? ORDER BY rowid", (row["id"],)
        ).fetchall()
    count = {"granted": 0, "requested": 1}.get(phase, 2)
    handler = row["handler"]
    require(
        len(steps) == count and (handler in g["credentials"] if count == 2 else handler is None),
        "Reconcile batch signatures.",
    )
    floor = 0
    for step, action, side in zip(steps, ("batch-request", "batch-ack"), ("source", "target")):
        require(
            step["step"] == action
            and step["epoch"] == link[side + "_epoch"]
            and store.fingerprint(step["actor"]) == link[side + "_writer"]
            and step["handler"] == (None if side == "source" else handler)
            and floor <= step["created"] < g["expiry"],
            "Reconcile the original decision.",
        )
        floor = step["created"]
    require(
        isinstance(receipts, list)
        and (not receipts or count == 2)
        and [r["operation"] for r in receipts] == g["operations"][: len(receipts)]
        and len(set(r["id"] for r in receipts)) == len(receipts)
        and (phase != "unknown" or receipts and receipts[-1]["outcome"] == "unknown")
        and (phase != "active" or len(receipts) < len(g["operations"]))
        and (phase != "closed" or len(receipts) == len(g["operations"])),
        "Reconcile duplicate or out-of-order receipts.",
    )
    for n, r in enumerate(receipts):
        signer = steps[int(handler == "coordinator")]
        require(
            r["actor"] == signer["actor"]
            and r["epoch"] == signer["epoch"]
            and r["grant"] == row["id"]
            and r["handler"] == handler
            and floor <= r["created"] < g["expiry"],
            "Handler or attempt time changed.",
        )
        floor = r["created"]
        if r["outcome"] == "confirmed":
            require(
                r.get("receipt")
                and floor <= r["confirmed"] < g["expiry"]
                and r.get("proof")
                == digest([row["id"], r["id"], r["operation"], handler, r["receipt"]]),
                "Receipt unavailable.",
            )
            floor = r["confirmed"]
        elif r["outcome"] == "reconciled":
            require(
                r["operation"] == "post"
                and len(receipts) == 4
                and r["readback"] == receipts[3]["id"]
                and receipts[3]["outcome"] == "confirmed",
                "Missing reconciliation.",
            )
        else:
            require(
                phase == "unknown"
                and r["outcome"] == "unknown"
                and (n == len(receipts) - 1 or r["operation"] == "post" and len(receipts) == 4),
                "Reconcile the unresolved attempt.",
            )
    return receipts, _clock(g, floor)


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


def _document(body):
    return (
        isinstance(body, dict)
        and body.get("type") == "doc"
        and type(body.get("version")) is int
        and body["version"] == 1
        and isinstance(body.get("content"), list)
        and bool(body["content"])
    )


def _validate(g):
    exact(
        g,
        "link service url issue purpose authority gates expiry completion operations credentials ca",
        "payload principals",
    )
    for k in ("purpose", "authority", "gates", "completion"):
        lanes._evidence(g[k])
    require(
        g["service"] in ("gitlab", "jira") and (_endpoint(g).port or 443) <= 65535,
        "Review the service and HTTPS port.",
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
        body = g["payload"]["body"]
        require(
            len(store.encoded(g["payload"]).encode()) <= 65536
            and (
                (isinstance(body, str) and body.strip())
                or (g["service"] == "jira" and _document(body))
            ),
            "Review the bounded comment.",
        )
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
    if "principals" in g:
        require(
            len({c["sha256"] for c in g["credentials"].values()}) == len(g["credentials"]),
            "Use a distinct credential for each external principal.",
        )
    exact(g["ca"], "path sha256")
    _ca(g)


def _ca(g):
    ca = g["ca"]
    data = Path(ca["path"]).read_bytes()
    require(_sha(data) == ca["sha256"], "Service trust changed.")
    return data.decode("ascii")


def _public(row):
    grant = _scope(row)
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
            ORDER BY (b.state='unknown') DESC, (b.state IN ('active','requested')) DESC,
                     b.rowid DESC LIMIT 50""",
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
        g = _load(_private(str(Path(args.file).absolute())))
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
            _clock(g)
            db.execute(TABLE)
            db.execute(
                "INSERT OR IGNORE INTO service_batches VALUES(?,?,?,?, 'granted',NULL,'[]',0)",
                (key, dep.id, pair[0], store.encoded(_envelope(g))),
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


def _jira_page(result, count, *, fixture):
    # Only the legacy loopback fixture can omit pagination. JSON booleans
    # and floats can compare equal to 0 or 1 without being integer counts.
    start = result.get("startAt", 0 if fixture else None)
    total = result.get("total", count if fixture else None)
    require(
        type(start) is int and start == 0 and type(total) is int and total == count,
        "Incomplete comment collection.",
    )


def _matching_comments(items, body):
    if isinstance(body, str):
        return [item for item in items if item["body"] == body]

    # The grant encoding sorts object keys and preserves JSON scalar types.
    # A type collision is ambiguous even on the initial duplicate check or
    # alongside an exact match. Never treat it as an unrelated comment.
    expected = store.encoded(body)
    matches = []
    for item in items:
        actual = item["body"]
        require(_document(actual), "Invalid Jira document.")
        if store.encoded(actual) == expected:
            matches.append(item)
        else:
            require(actual != body, "Ambiguous Jira document types.")
    return matches


_RESPONSE_LIMIT = 256 * 1024


def _chunked_body(stream):
    # HTTPResponse.read tolerates EOF in place of the final empty trailer
    # line and discards chunk separators without checking their contents.
    # Accept only plain chunks, with bounded size lines and no trailers.
    data = bytearray()
    while True:
        line = stream.readline(19)
        require(re.fullmatch(rb"[0-9a-fA-F]{1,16}\r\n", line), "Malformed chunk size.")
        size = int(line, 16)
        require(size <= _RESPONSE_LIMIT - len(data), "Oversized service response.")
        chunk = stream.read(size)
        require(len(chunk) == size and stream.read(2) == b"\r\n", "Incomplete chunk.")
        if not size:
            return bytes(data)
        data.extend(chunk)


def _response_body(response):
    headers = response.headers
    lengths = headers.get_all("Content-Length", [])
    encodings = headers.get_all("Transfer-Encoding", [])
    require(not headers.defects and "Trailer" not in headers, "Invalid service headers.")
    if encodings:
        require(
            not lengths
            and len(encodings) == 1
            and encodings[0].lower() == "chunked"
            and response.version == 11
            and response.chunked,
            "Unsupported or ambiguous transfer encoding.",
        )
        return _chunked_body(response.fp)

    require(
        len(lengths) == 1 and re.fullmatch(r"[0-9]{1,16}", lengths[0]),
        "Expected one explicit response length.",
    )
    length = int(lengths[0])
    require(length == response.length and length <= _RESPONSE_LIMIT, "Invalid response length.")
    # A bounded read can return a valid JSON prefix on premature EOF.
    data = response.read(length)
    require(len(data) == length, "Incomplete service response.")
    return data


def _invoke(g, handler, op, client, context):
    cred = g["credentials"][handler]
    raw = _private(cred["path"])
    require(_sha(raw) == cred["sha256"], "Authentication changed.")
    headers = _load(raw)
    exact(headers, "PRIVATE-TOKEN" if g["service"] == "gitlab" else "Authorization")
    require(
        all(isinstance(s, str) and s and s.isascii() and s.isprintable() for s in headers.values()),
        "Authentication unavailable.",
    )
    context.load_verify_locations(cadata=_ca(g))
    endpoint = _endpoint(g)
    conn = client(endpoint.hostname, endpoint.port or 443, timeout=4, context=context)
    path = g["issue"]
    if op != "metadata":
        path += "/notes" if g["service"] == "gitlab" else "/comment"
    try:
        floor = _clock(g, _dispatch_floor.get())
        if "principals" in g:
            conn.connect()
            conn.auto_open = 0
            _clock(g, floor)
        conn.request(
            "POST" if op == "post" else "GET",
            path,
            store.encoded(g["payload"]).encode() if op == "post" else None,
            {**headers, "Content-Type": "application/json"},
        )
        with conn.getresponse() as response:
            require(response.status == (201 if op == "post" else 200), "No successful receipt.")
            data = _response_body(response)
        _clock(g, floor)
        result = _load(data)
        receipt = dict(
            status=response.status,
            sha256=_sha(data),
            bytes=len(data),
            origin=g["url"],
            path=path,
            principal=g.get("principals", {}).get(handler, handler),
        )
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
            if op != "post":
                if g["service"] == "jira":
                    _jira_page(result, len(items), fixture="principals" not in g)
                elif "principals" in g:
                    require(
                        not response.getheader("X-Next-Page")
                        and response.getheader("X-Total") == str(len(items)),
                        "Incomplete notes collection.",
                    )
                ids = [str(item["id"]) for item in items]
                require(len(ids) == len(set(ids)), "Duplicate comment resources.")
            receipt["count"] = len(items)
            if "payload" in g:
                matched = _matching_comments(items, g["payload"]["body"])
                if op == "comments":
                    require(not matched, "The marker already exists.")
                else:
                    require(len(matched) == 1, "Missing or duplicate comment.")
                    item = matched[0]
                    require(
                        item["author"]["username" if g["service"] == "gitlab" else "accountId"]
                        == g.get("principals", {}).get(handler, handler),
                        "Foreign comment author.",
                    )
                    resource = str(item["id"])
                    require(
                        isinstance(item["id"], (str, int))
                        and type(item["id"]) is not bool
                        and re.fullmatch("[A-Za-z0-9_-]{1,128}", resource),
                        "Invalid resource ID.",
                    )
                    receipt.update(
                        resource=resource, author=g.get("principals", {}).get(handler, handler)
                    )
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
        g = _scope(row)
        require(
            digest(g) == key
            and g["link"] == link["id"]
            and _load(row["grant_body"]) == _envelope(g),
            "Expired or mismatched batch.",
        )
        for other in db.execute(
            "SELECT * FROM service_batches WHERE id!=? AND state IN ('requested','active','unknown')",
            (key,),
        ):
            require(
                other["state"] != "unknown"
                and (other["revoked"] or _scope(other)["expiry"] <= time.time()),
                "Reconcile the outstanding service batch first.",
            )
        return row, g, *_history(db, row, g, link)

    with lock() as (db, link, _):
        row, g, receipts, floor = lookup(db, link)
        next_state, handler = row["state"], row["handler"]
        if op == "batch-request":
            require(
                role == "maintenance" and next_state == "granted",
                "Original maintenance request required.",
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
            floor = _clock(g, floor)
            attempt = store.new_id()
            floor = _clock(g, floor)
            receipts.append(
                dict(
                    operation=action,
                    id=attempt,
                    actor=actor.thread,
                    grant=key,
                    handler=handler,
                    epoch=actor.epoch,
                    outcome="unknown",
                    created=floor,
                )
            )
            next_state = "unknown"
        if op in ("batch-request", "batch-ack"):
            db.execute(
                "CREATE TABLE IF NOT EXISTS service_signatures(batch TEXT,step TEXT,actor TEXT,epoch INTEGER,handler TEXT,created REAL,PRIMARY KEY(batch,step))"
            )
            floor = _clock(g, floor)
            db.execute(
                "INSERT INTO service_signatures VALUES(?,?,?,?,?,?)",
                (key, op, actor.thread, actor.epoch, handler, floor),
            )
        db.execute(
            "UPDATE service_batches SET state=?,handler=?,receipts=? WHERE id=?",
            (next_state, handler, store.encoded(receipts), key),
        )
        _clock(g, floor)
        if next_state != "unknown":
            return dict(grant=key, state=next_state, handler=handler)
    # Durable reservation survives transport loss. Lock and validate both generations again.
    with lock() as (db, link, _):
        row, g, receipts, floor = lookup(db, link)
        require(
            row["state"] == "unknown" and receipts[-1]["id"] == attempt,
            "Attempt superseded. Inspect the retained receipt.",
        )
        token = _dispatch_floor.set(floor)
        try:
            receipt = _invoke(g, handler, action, client, context)
            confirmed = _clock(g, floor)
        except (ValueError, KeyError, TypeError, OSError, http_error):
            raise store.UnresolvedEffect(
                "No verified service receipt. Retain this attempt and reconcile without resubmission."
            ) from None
        finally:
            _dispatch_floor.reset(token)
        receipts[-1].update(
            outcome="confirmed",
            receipt=receipt,
            confirmed=confirmed,
            proof=digest([key, attempt, action, handler, receipt]),
        )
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
        _clock(g, confirmed)
        return dict(grant=key, state=phase, handler=handler, receipts=receipts)
