"""Private fixture adapters. No ambient shell, cloud profile or notification target."""

import json
import os
import re
import socket
import stat
import subprocess
import time
from pathlib import Path

from . import batches, graph, lanes, mail, store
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
    kind = g["kind"]
    fields = "seat expiry kind"
    require(type(g["expiry"]) is int and time.time() < g["expiry"], "Service scope expired.")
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
    if owner is not None:
        result.update(
            team=proof["name"],
            deployment=proof["identity"]["deployment"],
            seat=proof["identity"]["alias"],
            generation=proof["generation"],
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
            g = json.loads(batches._private(str(Path(args.file).absolute())))
            exact(g, "kind seat expiry", "profile path sha256 socket port identity known_hosts")
            seat = token(g["seat"])
            if proof is not None:
                require(seat == proof["identity"]["alias"], "Use the selected service seat.")
            pin = owner or lanes._pin(db, seat)
            body = dict(grant=g, target=_target(g), owner=pin)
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
        return _status(db, proof, owner)


def _invoke(g, args):
    if g["kind"] == "object":
        return dict(profile=g["profile"], sha256=_target(g))
    if g["kind"] == "ssh-status":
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
        client.connect(g["socket"])
        payload = {k: v for k, v in args.items() if k != "grant"}
        client.sendall(store.encoded(payload).encode() + b"\n")
        with client.makefile("rb") as stream:
            response = json.loads(stream.readline(1025))
        require(response == dict(accepted=args["id"]), "Missing service acceptance.")
        return response


def operate(db, actor, args):
    exact(args, "op id grant kind", "category text")
    key = token(args["id"])
    require(
        db.execute("SELECT 1 FROM sqlite_master WHERE name='service_grants'").fetchone(),
        "No service grant.",
    )
    row = db.execute(
        "SELECT body FROM service_grants WHERE id=? AND revoked=0", (args["grant"],)
    ).fetchone()
    require(row, "Unknown or revoked service.")
    body = json.loads(row[0])
    g = body["grant"]
    require(
        digest(body) == args["grant"]
        and g["kind"] == args["kind"]
        and body["owner"] == lanes._pin(db, g["seat"])
        and actor.epoch == body["owner"]["epoch"]
        and actor.thread == body["owner"]["thread"]
        and actor.lineage == body["owner"]["lineage"]
        and not mail.notice_blocked(db, actor),
        "Check original service owner and job state.",
    )
    category = args.get("category")
    if g["kind"] == "notify":
        text = args.get("text")
        require(
            category in ("progress", "decision", "stopped", "completion")
            and isinstance(text, str)
            and 0 < len(text) <= 400
            and text.isprintable(),
            "Choose a notification category and at most 400 printable characters.",
        )
    else:
        exact(args, "op id grant kind")
    require(_target(g) == body["target"], "Service destination changed.")
    with store.transaction(db):
        require(
            not db.execute("SELECT 1 FROM service_events WHERE id=?", (key,)).fetchone(),
            "Event already spent.",
        )
        if category == "progress":
            require(
                not db.execute(
                    "SELECT 1 FROM service_events WHERE lineage=? AND category='progress' AND created>?",
                    (actor.lineage, time.time() - 900),
                ).fetchone(),
                "Progress cooldown active.",
            )
        db.execute(
            "INSERT INTO service_events VALUES(?,?,?,?,?,?,?,?,?,'unknown',NULL)",
            (
                key,
                args["grant"],
                actor.lineage,
                actor.epoch,
                actor.thread,
                g["kind"],
                category,
                time.time(),
                digest(args),
            ),
        )
    try:
        require(_target(g) == body["target"], "Destination changed.")
        receipt = _invoke(g, args)
    except (ValueError, OSError, subprocess.SubprocessError):
        raise store.UnresolvedEffect(
            "Inspect the original service event. Never resubmit."
        ) from None
    db.execute(
        "UPDATE service_events SET state='accepted',receipt=? WHERE id=?",
        (store.encoded(receipt), key),
    )
    return dict(id=key, state="accepted", receipt=receipt)
