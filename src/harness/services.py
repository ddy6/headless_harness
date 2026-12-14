"""Private fixture adapters. No ambient shell, cloud profile or notification target."""

import json
import math
import os
import re
import socket
import stat
import subprocess
import time
from pathlib import Path

from . import batches, graph, lanes, mail, service_scope, store
from .lanes import digest, exact, require, token


def _socket(value):
    path = Path(value)
    graph.require_private_path(path)
    st = path.lstat()
    require(
        path.resolve() == path
        and stat.S_ISSOCK(st.st_mode)
        and st.st_uid == os.getuid()
        and not st.st_mode & 0o077
        and not path.parent.stat().st_mode & 0o077,
        "Require a private operator socket.",
    )
    return [st.st_dev, st.st_ino, st.st_ctime_ns]


def _target(g):
    require(g.get("protocol") == 2, "Keep older service writers fenced.")
    g = {k: v for k, v in g.items() if k not in ("protocol", "custody")}
    kind = g["kind"]
    fields = "seat expiry kind"
    require(
        type(g["expiry"]) is int and time.time() < g["expiry"] < 2**63, "Service scope expired."
    )
    if kind == "object":
        exact(g, fields + " profile path sha256")
        token(g["profile"])
        require(batches._sha(batches._private(g["path"])) == g["sha256"], "Object scope changed.")
        return g["sha256"]
    if kind == "ssh-status":
        exact(g, fields + " port socket identity known_hosts")
        require(type(g["port"]) is int and 0 < g["port"] < 65536, "Invalid SSH destination.")
        for k in ("identity", "known_hosts"):
            p = g[k]
            require(
                re.fullmatch(r"/[A-Za-z0-9._/-]+", p)
                and Path(p).name == ("key.pub" if k == "identity" else "known_hosts"),
                "Use pinned fixture trust files.",
            )
        key = batches._private(g["identity"])
        hosts = batches._private(g["known_hosts"])
        require(
            key.startswith(b"ssh-ed25519 ")
            and hosts.startswith(f"[127.0.0.1]:{g['port']} ssh-ed25519 ".encode())
            and len(hosts.splitlines()) == 1,
            "Check fixture key and destination.",
        )
        return [_socket(g["socket"]), batches._sha(key), batches._sha(hosts)]
    exact(g, fields + " socket")
    require(kind in ("notify", "status"), "Unsupported service.")
    return _socket(g["socket"])


def history(db, owner=None):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='service_events'").fetchone():
        return []
    query = "SELECT * FROM service_events"
    params = ()
    if owner is not None:
        query += " WHERE lineage=? AND epoch=? AND actor=?"
        params = (owner["lineage"], owner["epoch"], owner["thread"])
    return [dict(r) for r in db.execute(query + " ORDER BY rowid DESC LIMIT 100", params)]


def _selected(db, proof):
    if proof is None:
        return None
    identity = proof["identity"]
    owner = lanes._pin(db, identity["alias"])
    require(
        proof["generation"] == [owner["lineage"], owner["epoch"], owner["thread"]]
        and identity["target"] == [owner["path"], owner["device"], owner["inode"]],
        "Recheck the named service owner and worktree.",
    )
    return owner


def _status(db, proof, owner):
    scopes = []
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='service_grants'").fetchone():
        for key, raw, revoked in db.execute("SELECT id,body,revoked FROM service_grants"):
            body = json.loads(raw)
            g = body["grant"]
            if owner is not None and (
                body["owner"] != owner or g["seat"] != proof["identity"]["alias"]
            ):
                continue
            scopes.append(
                dict(
                    grant=key,
                    kind=g["kind"],
                    seat=g["seat"],
                    expiry=g["expiry"],
                    revoked=bool(revoked),
                )
            )
    result = dict(scopes=scopes, events=history(db, owner))
    if owner is not None and (summary := service_scope.inventory(db, owner["lineage"])):
        result["ledger"] = summary
    if owner is not None:
        result.update(
            team=proof["name"],
            deployment=proof["identity"]["deployment"],
            seat=proof["identity"]["alias"],
            generation=proof["generation"],
            owner_pin=digest(owner),
        )
    return dict(coordination=result, message=store.encoded(result))


def operator(db, args, *, proof=None):
    # The operator holds the catalog lock through resolution and the deployment
    # lock through the native generation check and any service mutation.
    owner = _selected(db, proof)
    if args.action == "service-status":
        return _status(db, proof, owner)
    with store.transaction(db):
        db.execute(
            "CREATE TABLE IF NOT EXISTS service_grants(id TEXT PRIMARY KEY,body TEXT,revoked INTEGER DEFAULT 0)"
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS service_events(id TEXT PRIMARY KEY,scope TEXT,lineage TEXT,epoch INTEGER,actor TEXT,kind TEXT,category TEXT,created REAL,request TEXT,state TEXT,receipt TEXT)"""
        )
        if args.action == "service-grant":
            started = time.time()
            g = service_scope.private_json(str(Path(args.file).absolute()))
            exact(
                g,
                "kind seat expiry",
                "profile path sha256 socket port identity known_hosts custody",
            )
            g["protocol"] = 2
            seat = token(g["seat"])
            if proof is not None:
                require(seat == proof["identity"]["alias"], "Use the selected service seat.")
            pin = owner or lanes._pin(db, seat)
            try:
                body = dict(grant=g, target=_target(g), owner=pin)
            except (OSError, TypeError):
                raise store.StateConflict("Verify private service destination.") from None
            service_scope.validate(db, pin, g, body["target"], now=time.time())
            service_scope.allowance(db, g, digest(body))
            require(started <= time.time() < g["expiry"], "Service scope expired.")
            db.execute(
                "INSERT OR IGNORE INTO service_grants(id,body) VALUES(?,?)",
                (digest(body), store.encoded(body)),
            )
        elif owner is not None:
            key = args.grant if args.action == "service-revoke" else None
            if args.action == "service-ack":
                event = db.execute(
                    "SELECT scope FROM service_events WHERE id=? AND lineage=? AND epoch=? AND actor=?",
                    (args.event, owner["lineage"], owner["epoch"], owner["thread"]),
                ).fetchone()
                require(event, "Review this owner's notification.")
                key = event[0]
            row = db.execute("SELECT body FROM service_grants WHERE id=?", (key,)).fetchone()
            require(row, "Missing scope.")
            body = json.loads(row[0])
            require(
                digest(body) == key
                and body["owner"] == owner
                and body["grant"]["seat"] == proof["identity"]["alias"],
                "Review this owner's service scope.",
            )
        if args.action == "service-revoke":
            require(
                db.execute(
                    "UPDATE service_grants SET revoked=1 WHERE id=?", (args.grant,)
                ).rowcount,
                "Missing scope.",
            )
        elif args.action == "service-ack":
            require(
                db.execute(
                    "UPDATE service_events SET state='acknowledged' WHERE id=? AND kind='notify' AND state='accepted'",
                    (args.event,),
                ).rowcount,
                "Review service acceptance first.",
            )
        result = _status(db, proof, owner)
        if args.action == "service-grant":
            require(started <= time.time() < g["expiry"], "Service scope expired.")
        return result


def _invoke(g, args, check):
    if g["kind"] == "object":
        return dict(sha256=_target(g))
    if g["kind"] == "ssh-status":
        check()
        result = subprocess.run(
            [
                "/usr/bin/ssh",
                "-F",
                "/dev/null",
                "-T",
                "-p",
                str(g["port"]),
                "-oBatchMode=yes",
                "-oIdentitiesOnly=yes",
                "-oStrictHostKeyChecking=yes",
                "-oGlobalKnownHostsFile=/dev/null",
                "-oUserKnownHostsFile=" + g["known_hosts"],
                "-oConnectTimeout=5",
                "-oForwardAgent=no",
                "-oClearAllForwardings=yes",
                "-oUpdateHostKeys=no",
                "-oPreferredAuthentications=publickey",
                "-i",
                g["identity"],
                "fixture@127.0.0.1",
                "status",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=dict(PATH=os.defpath, SSH_AUTH_SOCK=g["socket"]),
            timeout=10,
        )
        require(
            result.returncode == 0 and result.stdout == b"fixture reachable, no allocation\n",
            "Unverified SSH response.",
        )
        return dict(reachable=True)
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(3)
        check()
        client.connect(g["socket"])
        payload = {k: v for k, v in args.items() if k not in ("grant", "alias")}
        frame = store.encoded(payload).encode() + b"\n"
        check()
        client.sendall(frame)
        with client.makefile("rb") as stream:
            from .migration import _unique

            line = stream.readline(1025)
            require(len(line) <= 1024 and line.endswith(b"\n"), "Incomplete service receipt.")
            response = json.loads(line, object_pairs_hook=_unique)
        require(response == dict(accepted=args["id"]), "Missing service acceptance.")
        return response


def operate(db, actor, args, *, require_enrollment=False):
    """Hold the deployment writer through reservation, dispatch and receipt."""
    exact(args, "op id grant kind", "category text alias")
    args = dict(args)
    key = token(args["id"])
    grant = token(args["grant"])
    require(
        args["op"] == "service"
        and db.execute("SELECT 1 FROM sqlite_master WHERE name='service_grants'").fetchone(),
        "No service grant.",
    )
    row = db.execute(
        "SELECT body FROM service_grants WHERE id=? AND revoked=0", (grant,)
    ).fetchone()
    require(row, "Unknown or revoked service.")
    body = json.loads(row[0])
    g = body["grant"]
    owner = body["owner"]
    require(not require_enrollment or "custody" in g, "Use the enrolled service ledger.")
    require(
        digest(body) == grant
        and g["kind"] == args["kind"]
        and (actor.lineage, actor.epoch, actor.thread)
        == (owner["lineage"], owner["epoch"], owner["thread"]),
        "Use the original service owner.",
    )
    if g["kind"] == "notify":
        args["category"] = service_scope.category(args.get("category"))
        text = args.get("text")
        require(
            isinstance(text, str) and text.strip() and len(text) <= 400 and text.isprintable(),
            "Use up to 400 printable characters.",
        )
    else:
        exact(args, "op id grant kind", "alias")

    last = time.time()

    def clock():
        nonlocal last
        now = time.time()
        require(
            math.isfinite(now) and last <= now < g["expiry"], "Expired service or clock reversal."
        )
        last = now
        return now

    def check():
        try:
            require(_target(g) == body["target"], "Service destination changed.")
            service_scope.validate(db, owner, g, body["target"], now=clock(), grant=grant)
        except OSError:
            raise store.StateConflict("Private service unavailable.") from None
        from .peer_links import verify_actor

        verify_actor(db, actor)
        require(
            lanes._pin(db, g["seat"]) == owner
            and not mail.notice_blocked(db, actor)
            and db.execute(
                "SELECT 1 FROM service_grants WHERE id=? AND body=? AND revoked=0", (grant, row[0])
            ).fetchone(),
            "Check original service owner, authorization and job state.",
        )
        return clock()

    with store.transaction(db):
        now = check()
        require(
            not db.execute("SELECT 1 FROM service_events WHERE id=?", (key,)).fetchone(),
            "Event already spent.",
        )
        previous = db.execute(
            "SELECT MAX(created) FROM service_events WHERE lineage=?", (actor.lineage,)
        ).fetchone()[0]
        require(previous is None or previous <= now, "Review the service clock.")
        if args.get("category") == "progress":
            require(
                not db.execute(
                    """SELECT 1 FROM service_events WHERE lineage=?
                    AND category='progress' AND created>?""",
                    (actor.lineage, now - 900),
                ).fetchone(),
                "Progress cooldown active.",
            )
        service_scope.reserve(db, owner, g, args, now)
        db.execute(
            """INSERT INTO service_events VALUES(?,?,?,?,?,?,?,?,?,'unknown',NULL)""",
            (
                key,
                grant,
                actor.lineage,
                actor.epoch,
                actor.thread,
                g["kind"],
                args.get("category"),
                now,
                digest(args),
            ),
        )
        clock()
    try:
        check()
        receipt = _invoke(g, args, check)
        expected = {"object": dict(sha256=g.get("sha256")), "ssh-status": dict(reachable=True)}.get(
            g["kind"], dict(accepted=key)
        )
        require(store.encoded(receipt) == store.encoded(expected), "Missing service acceptance.")
        with store.transaction(db):
            check()
            require(
                db.execute(
                    """UPDATE service_events SET state='accepted',receipt=?
                    WHERE id=? AND scope=? AND state='unknown' AND request=?""",
                    (store.encoded(expected), key, grant, digest(args)),
                ).rowcount
                == 1,
                "Check original attempt.",
            )
            clock()
        clock()
    except Exception:
        raise store.UnresolvedEffect(
            "Inspect the original service event. Never resubmit."
        ) from None
    return dict(id=key, state="accepted", receipt=expected)
