"""Opt-in concurrent lane ledger. The serial graph and its cursor remain separate."""

import json
import re
import time
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

from . import discovery, mail, peer_links, store, waits

DIGEST = re.compile("[a-f0-9]{64}")
Conflict = store.StateConflict


def require(ok, why):
    if not ok:
        raise Conflict(why)


def token(value):
    require(isinstance(value, str) and mail.TOKEN.fullmatch(value), "Use a bounded identifier.")
    return value


def exact(obj, keys, optional=""):
    required = set(keys.split())
    require(
        isinstance(obj, dict) and required <= obj.keys() <= required.union(optional.split()),
        "Missing or unexpected coordination fields.",
    )


def digest(obj):
    return store.fingerprint(store.encoded(obj))


def _pin(db, seat):
    actor = mail._lookup(db, seat, alias=True)
    lineage, epoch = actor["id"], actor["epoch"]
    row = db.execute(
        "SELECT * FROM generations WHERE lineage=? AND epoch=?", (lineage, epoch)
    ).fetchone()
    policy = json.loads(row["policy"] or "{}")
    require(
        policy.get("actor_mode") == "managed-root-mail" and policy.get("approval") == "on-request",
        "A lane needs a managed owner.",
    )
    path = Path(row["worktree"])
    info = path.stat()
    scope = dict(policy)
    if policy.get("profile", "").startswith("harness_worktree_"):
        from .managed_policy import RootPermissions

        expected = RootPermissions.for_generation(
            path, dict(lineage=lineage, epoch=epoch), dict(managed_workspace_write=True)
        ).binding()
        require(
            all(policy.get(k) == v for k, v in expected.items()),
            "Verify the standard managed worktree grant before enrollment.",
        )
        scope.update(profile="workspace-write", workspace_scope_sha256=digest(str(path)))
    return dict(
        lineage=lineage,
        epoch=epoch,
        thread=actor["native_thread"],
        path=str(path),
        device=info.st_dev,
        inode=info.st_ino,
        policy=digest(policy),
        scope=digest(scope),
        role=row["role_revision"],
    )


def load(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='coordination'").fetchone():
        row = db.execute("SELECT body FROM coordination WHERE id=1").fetchone()
        if row:
            return json.loads(row[0])
    return None


def save(db, s):
    db.execute("INSERT OR REPLACE INTO coordination VALUES(1,?)", (store.encoded(s),))


def review(db, repo, plan):
    require(not repo.partition, "An independent seat stays outside lane scheduling.")
    exact(plan, "schema coordinator lanes", "delegates git repeat_ten")
    require(
        type(plan.get("repeat_ten", False)) is bool, "Use a boolean ten-minute continuation choice."
    )
    coord = token(plan["coordinator"])
    lanes = plan["lanes"]
    require(
        type(plan["schema"]) is int
        and plan["schema"] == 1
        and isinstance(lanes, list)
        and 1 <= len(lanes) <= 16,
        "Use a schema 1 lane plan.",
    )
    order = []
    edges = {}
    canonical = set()
    for lane in lanes:
        exact(lane, "seat steps")
        seat = token(lane["seat"])
        require(
            seat != coord
            and seat not in order
            and isinstance(lane["steps"], list)
            and 1 <= len(lane["steps"]) <= 64,
            "Require independent owners and finite steps.",
        )
        order.append(seat)
        previous = []
        for step in lane["steps"]:
            exact(step, "id", "after canonical paths")
            if "paths" in step:
                from . import integration

                require("git" in plan, "Source scope requires a Git grant.")
                integration.scope(step["paths"])
            key = token(step["id"])
            after = step.get("after", [])
            require(
                isinstance(after, list) and key not in edges,
                "Duplicate step or invalid dependencies.",
            )
            edges[key] = previous + [token(dep) for dep in after]
            previous = [key]
            if "canonical" in step:
                canonical.add(token(step["canonical"]))
    require(
        canonical <= set(order) and all(set(v) <= edges.keys() for v in edges.values()),
        "Unknown prerequisite or canonical owner.",
    )
    try:
        list(TopologicalSorter(edges).static_order())
    except CycleError as exc:
        raise Conflict("Lane dependencies form a cycle.") from exc
    owners = {seat: _pin(db, seat) for seat in [*order, coord]}
    for seat, p in owners.items():
        target = discovery.discover(Path(p["path"]))
        require(
            target.worktree == Path(p["path"]) and target.common_dir == repo.common_dir,
            "Lane worktree changed.",
        )
        if seat != coord:
            a, b = (mail._lookup(db, k, alias=True) for k in (seat, coord))
            require(
                mail._allowed(db, a, b) and mail._allowed(db, b, a),
                "Grant both coordinator directions before enrollment.",
            )
    for pair in plan.get("delegates", []):
        require(
            isinstance(pair, list)
            and len(pair) == 2
            and all(token(x) in owners for x in pair)
            and pair[0] != pair[1],
            "Delegate only an enrolled peer route.",
        )
        require(
            mail._allowed(db, *(mail._lookup(db, x, alias=True) for x in pair)),
            "Unapproved delegated route.",
        )
    locations = None
    if "git" in plan:
        from . import integration

        # Earlier brokers must refuse this grant, including a push after a new commit.
        plan = dict(plan, git=integration.versioned(plan["git"]))
        for p in owners.values():
            policy = json.loads(
                db.execute(
                    "SELECT policy FROM generations WHERE native_thread=?", (p["thread"],)
                ).fetchone()[0]
            )
            require(
                not policy.get("development")
                and policy.get("workspace_scope_sha256")
                and policy.get("profile", "").startswith("harness_worktree_"),
                "Use only managed workspace profiles with protected Git metadata.",
            )
        locations = integration.validate(db, repo, plan["git"], owners)
    return dict(
        plan=plan,
        owners=owners,
        locations=locations,
        common=[str(repo.common_dir), repo.device, repo.inode],
    )


def configure(db, repo, plan, ticket=None):
    frame = review(db, repo, plan)
    plan = frame["plan"]
    old = load(db)
    pin = digest([frame, old])
    if ticket is None:
        return {"ticket": pin, **frame}
    require(ticket == pin, "The reviewed owners, plan or cursor changed.")
    if old:
        require(
            old["plan"] == plan and old["common"] == frame["common"],
            "Preserve the enrolled plan and its history.",
        )
        changed = {k for k, p in frame["owners"].items() if p != old["owners"][k]}
        for k in changed:
            before, after = old["owners"][k], frame["owners"][k]
            require(
                before["epoch"] < after["epoch"]
                and all(
                    before[f] == after[f]
                    for f in ("lineage", "device", "inode", "scope", "role", "path")
                ),
                "Only a verified successor may rebind.",
            )
        for k, r in old["cursors"].items():
            if k in changed or old["plan"]["coordinator"] in changed:
                require(
                    r["phase"] in ("queued", "done"),
                    "Reconcile the pinned occurrence with its original owner.",
                )
        require(old["locations"] == frame["locations"], "Integration locations changed.")
        old["owners"] = frame["owners"]
        s = old
    else:
        db.execute(
            "CREATE TABLE coordination(id INTEGER PRIMARY KEY CHECK(id=1),body TEXT NOT NULL)"
        )
        db.execute("CREATE TABLE lane_receipts(id TEXT PRIMARY KEY,request TEXT,result TEXT)")
        s = dict(
            **frame,
            rotation=0,
            accepted={},
            cursors={x["seat"]: dict(index=0, occurrence=1, phase="queued") for x in plan["lanes"]},
        )
    save(db, s)
    store.event(db, "lanes-enrolled", None, None, {"ticket": pin, "owners": s["owners"]})
    return status(db, s)


def _step(s, seat):
    r = s["cursors"][seat]
    lane = next(x for x in s["plan"]["lanes"] if x["seat"] == seat)
    if r["index"] < len(lane["steps"]):
        return lane["steps"][r["index"]]
    return None


def _row(s, seat):
    r = s["cursors"][seat]
    step = _step(s, seat) or {}
    missing = [x for x in step.get("after", []) if x not in s["accepted"]]
    return dict(
        **r, node=step.get("id"), missing=missing, canonical=step.get("canonical"), owner=seat
    )


def status(db, s=None):
    s = s or load(db)
    if not s:
        return {"enabled": False}
    order = [x["seat"] for x in s["plan"]["lanes"]]
    i = s["rotation"]
    rows = {k: _row(s, k) for k in order}
    coord = s["plan"]["coordinator"]
    stale = []
    for k, p in s["owners"].items():
        try:
            if _pin(db, k) == p:
                continue
        except (OSError, ValueError):
            pass
        stale.append(k)
    unknown = [
        r[0]
        for r in db.execute("SELECT id FROM effects WHERE status='unknown' AND kind LIKE 'lane-%'")
    ]
    return dict(
        enabled=True,
        coordinator=coord,
        owners=s["owners"],
        lanes=rows,
        rotation=order[i:] + order[:i],
        accepted=s["accepted"],
        delivery={key: _delivery(item) for key, item in s["accepted"].items()},
        merge="unverified",
        preparation=s.get("preparation", {}),
        stale=stale,
        unresolved=unknown,
        writer=coord if "git" in s["plan"] else None,
    )


def _delivery(entry):
    if "push" in entry:
        return "published"
    return "committed" if "commit" in entry else "accepted"


def include_batches(dep, coordination):
    from . import batches

    for row in batches.inventory(dep):
        if row["state"] == "closed" or row["revoked"] and row["state"] != "unknown":
            continue
        for lineage in row["parties"]:
            summary = coordination.setdefault(lineage, {"summary": "Account"})
            summary["summary"] += (
                f" · {row['scope']['service']} {row['state']} · {row['handler'] or 'await handler'} · {row['grant'][:12]}"
            )


def views(db):
    result = _lane_views(db)
    from . import services

    for event in services.history(db):
        if event["state"] == "unknown" or (
            event["kind"] == "notify" and event["state"] == "accepted"
        ):
            summary = result.setdefault(event["lineage"], {"summary": "Service events"})
            summary["summary"] += f" · {event['kind']} {event['id']} {event['state']}"

    return result


def _lane_views(db):
    report = status(db)
    if not report["enabled"]:
        return {}
    result = {}
    for name, p in report["owners"].items():
        r = report["lanes"].get(name)
        if r:
            action = f"{r['phase']} · {r['node'] or 'complete'} · occurrence {r['occurrence']}"
            if r["missing"]:
                action += " · waiting for " + ", ".join(r["missing"])
            if r.get("reason"):
                action += " · " + r["reason"]
        else:
            action = (
                "Next pass "
                + " → ".join(report["rotation"])
                + " · "
                + ", ".join(f"{k} {v['phase']}" for k, v in report["lanes"].items())
            )
        if name in report["stale"]:
            action = "Hold for owner rebind"
        for node, stage in report["delivery"].items():
            entry = report["accepted"][node]
            if name in (report["coordinator"], entry["disposition"]["owner"]):
                action += f" · {node} {stage} (merge unverified)"
        if report["unresolved"]:
            action += " · reconcile " + ", ".join(report["unresolved"])
        wait = db.execute(
            "SELECT job,owner,phase FROM waits WHERE lineage=? AND phase!='closed'", (p["lineage"],)
        ).fetchone()
        if wait:
            action += f" · first inspect {wait['job']} ({wait['phase']}, {wait['owner']})"
        result[p["lineage"]] = {
            "summary": f"{name} · {action} · coordinator {report['coordinator']} · Git broker {report['writer'] or 'off'}"
        }
    return result


def guard(db, s, actor):
    peer_links.verify_actor(db, actor)
    seat = mail._actor(db, actor)["alias"]
    require(
        s and s["owners"].get(seat) == _pin(db, seat), "Review the current lane owner's binding."
    )
    require(
        not mail.notice_blocked(db, actor),
        "Inspect the original job, WAIT or unknown effect first.",
    )
    return seat


def _send(db, dep, actor, to, body, signals, *, reply=None):
    msg = mail.publish(
        db,
        dep.directory,
        actor,
        to="generation:" + to,
        kind="lane-result" if reply else "lane-request",
        body=body,
        reply_to=reply,
        _inside=True,
    )
    signals.append(msg)
    return msg["id"]


def _pass(db, dep, s, actor, args, signals):
    exact(args, "op id decisions")
    decisions = args["decisions"]
    snapshot = status(db, s)
    require(
        isinstance(decisions, dict) and decisions.keys() <= s["cursors"].keys(),
        "Review only current lanes.",
    )
    visited = []
    for seat in snapshot["rotation"]:
        r = s["cursors"][seat]
        visited.append(seat)
        if seat not in decisions:
            continue
        d = decisions[seat]
        exact(d, "request decision evidence")
        require(
            seat not in snapshot["stale"]
            and r["phase"] in ("handoff", "blocked")
            and r["request"] == d["request"],
            "The original handoff changed.",
        )
        require(
            d["decision"] in ("accept", "revise", "human") and _evidence(d["evidence"]),
            "Supply the disposition and evidence.",
        )
        require(
            r["phase"] != "blocked" or d["decision"] != "accept",
            "A blocker cannot accept source or unlock dependencies.",
        )
        msg = mail._message(db, r["request"])
        if msg["status"] == "pending":
            require(
                mail._claim(db, actor, actor.thread, msg, mail.MailWindow()),
                "Handoff cannot be claimed.",
            )
        c = db.execute("SELECT * FROM claims WHERE message=?", (msg["id"],)).fetchone()
        require(
            c
            and c["owner"] == actor.thread
            and c["effect"] is None
            and msg["status"] in ("pending", "claimed", "acked"),
            "Reconcile the original handoff claim.",
        )
        step = _step(s, seat)
        receipt = dict(**d, owner=seat, node=step["id"], occurrence=r["occurrence"])
        previous = r.get("previous")
        if d["decision"] == "accept":
            if "git" in r:
                from . import integration

                integration.accept(db, s, seat, r["git"])
            s["accepted"][step["id"]] = {
                **r,
                "disposition": receipt,
                "owner": s["owners"][seat],
                "coordinator": actor.thread,
            }
            previous = step["id"]
            r["index"] += 1
        next_phase = "human" if d["decision"] == "human" else "queued"
        if not _step(s, seat):
            next_phase = "done"
        updated = dict(
            index=r["index"], occurrence=r["occurrence"] + 1, phase=next_phase, previous=previous
        )
        s["cursors"][seat] = updated
        receipt["next"] = _row(s, seat)["node"]
        updated["reply"] = _send(db, dep, actor, seat, receipt, signals, reply=msg["id"])
        db.execute("UPDATE messages SET status='acked' WHERE id=?", (msg["id"],))
        db.execute(
            "UPDATE claims SET acked=COALESCE(acked,?) WHERE message=?", (time.time(), msg["id"])
        )
    s["rotation"] = (s["rotation"] + 1) % len(visited)
    return {"visited": visited, "next": status(db, s)["rotation"], "decisions": decisions}


def _evidence(value):
    require(
        isinstance(value, str) and value.strip() and len(value.encode()) <= 1024,
        "Supply bounded evidence.",
    )
    return value


def advance(db, dep, s, actor, args, signals):
    seat = guard(db, s, actor)
    coord = s["plan"]["coordinator"]
    op = args["op"]
    if op == "pass":
        require(seat == coord, "Only the coordinator may return a pass.")
        return _pass(db, dep, s, actor, args, signals)
    name = token(args.get("lane"))
    require(name in s["cursors"], "Unknown lane.")
    row = _row(s, name)
    r = s["cursors"][name]
    step = _step(s, name)
    require(
        step
        and type(args.get("occurrence")) is int
        and args["occurrence"] == r["occurrence"]
        and not row["missing"],
        "Stale or dependency-held occurrence.",
    )
    fields = "op id lane occurrence"
    if op == "canonical":
        exact(args, fields + " patch evidence")
        require(
            r["phase"] == "accepted"
            and not r.get("canonical_receipt")
            and seat == step.get("canonical")
            and args["patch"] == r["patch"],
            "Canonical owner and accepted digest required.",
        )
        r["canonical_receipt"] = dict(owner=actor.thread, evidence=_evidence(args["evidence"]))
    else:
        require(seat == name, "Only the lane owner may report and accept source.")
        if op == "start":
            exact(args, fields)
            require(r["phase"] == "queued", "This step is not queued.")
            if "git" in s["plan"]:
                from . import integration

                if "paths" in step:
                    r["origin"] = integration.begin(s, name, step["paths"])
                else:
                    origin = integration.implicit_origin(s, name)
                    if origin:
                        r["origin"] = origin
            r.update(phase="working", producer=actor.thread)
        elif op == "block":
            exact(args, fields + " evidence")
            require(r["phase"] == "working", "Only report a blocker for current work.")
            # Distinct from handoff so an older coordinator cannot accept it as a patch.
            r.update(phase="blocked", blocker=_evidence(args["evidence"]))
        elif op == "finish":
            exact(args, fields + " patch evidence")
            require(
                r["phase"] == "working"
                and isinstance(args["patch"], str)
                and DIGEST.fullmatch(args["patch"]),
                "Supply the completed patch SHA-256.",
            )
            r.update(
                phase="implemented", patch=args["patch"], implementation=_evidence(args["evidence"])
            )
        elif op == "accept":
            exact(args, fields + " patch evidence", "git")
            require(
                r["phase"] == "implemented" and args["patch"] == r["patch"],
                "Accept the recorded implementation digest.",
            )
            r.update(
                phase="accepted", source=_evidence(args["evidence"]), source_owner=actor.thread
            )
            require("paths" not in step or "git" in args, "Attach the scoped Git preview.")
            if "git" in args:
                from . import integration

                r["git"] = integration.accept(db, s, name, args["git"])
                require(r["git"]["patch"] == r["patch"], "The accepted Git digest changed.")
        elif op != "handoff":
            raise ValueError("Unknown lane operation.")
        else:
            exact(args, fields)
    if op in ("handoff", "block"):
        require(
            op == "block"
            or r["phase"] == "accepted"
            and (not step.get("canonical") or r.get("canonical_receipt")),
            "The required source owners must accept first.",
        )
        require(s["owners"][coord] == _pin(db, coord), "Coordinator changed.")
        if "git" in r:
            from . import integration

            integration.accept(db, s, name, r["git"])
        r["request"] = _send(db, dep, actor, coord, dict(lane=name, node=step["id"], **r), signals)
        if op == "handoff":
            r["phase"] = "handoff"
    return _row(s, name)


def operate(repo, actor, args):
    require(
        isinstance(args, dict)
        and isinstance(args.get("op"), str)
        and len(store.encoded(args)) <= 256 * 1024,
        "Supply one bounded lane operation.",
    )
    dep, _ = peer_links._source(repo)
    if args["op"].startswith("batch-"):
        from . import batches

        return batches.operate(repo, actor, args)
    signals = []
    with store.connect(dep.directory, dep.id) as db:
        peer_links.verify_actor(db, actor)
        if args["op"] == "service":
            from . import services

            return services.operate(db, actor, args)
        s = load(db)
        if args["op"] == "status":
            require(
                s and actor.lineage in {p["lineage"] for p in s["owners"].values()},
                "Only projected lane owners.",
            )
            return status(db, s)
        require(
            s and s["common"] == [str(repo.common_dir), repo.device, repo.inode],
            "Review this deployment's lane plan first.",
        )
        if args["op"] == "git-preview":
            from . import integration

            exact(args, "op")
            return integration.snapshot(db, s, guard(db, s, actor))[0]
        if args["op"] in ("commit", "push", "fetch", "worktree-add"):
            from . import integration

            return integration.execute(db, repo, s, actor, args)
        key = token(args.get("id"))
        with store.transaction(db):
            mark = digest([actor.lineage, actor.epoch, actor.thread, args])
            prior = db.execute("SELECT * FROM lane_receipts WHERE id=?", (key,)).fetchone()
            if prior:
                require(prior["request"] == mark, "Operation ID already spent.")
                return json.loads(prior["result"])
            result = advance(db, dep, s, actor, args, signals)
            save(db, s)
            db.execute(
                "INSERT INTO lane_receipts VALUES(?,?,?)", (key, mark, store.encoded(result))
            )
            store.event(
                db, "lane-" + args["op"], actor.lineage, actor.epoch, {"id": key, "digest": mark}
            )
        from .managed import _signal

        for msg in signals:
            _signal(db, msg)
        return result


def _communicator(db, box, root, participant, to):
    from .managed_delegation import binding

    spec = box.spec
    role = spec.get("managed_startup_roles", {}).get("copilot")
    require(role and spec.get("family"), "No family communicator.")
    child = binding(root, {**spec, "managed_mail_handlers": {"copilot": role}}, participant)
    s = load(db)
    actor = peer_links.Actor(root.lineage, root.epoch, root.thread, box.endpoint)
    seat = guard(db, s, actor)
    require(
        [seat, to] in s["plan"].get("delegates", []) and s["owners"][to] == _pin(db, to),
        "No current delegated direction.",
    )
    require(
        db.execute(
            """SELECT 1 FROM child_bindings WHERE lineage=? AND epoch=? AND parent=? AND slot='copilot'
    AND ordinal=0 AND child=?""",
            (root.lineage, root.epoch, root.thread, child.child_id),
        ).fetchone(),
        "Original communicator required.",
    )
    return child


def prepare_delegate(box, root, args):
    """Prove the idle original communicator before its first native follow-up."""
    exact(args, "op to")
    to = token(args["to"])
    original = [r for r in box.startup_children if r["slot"] == "copilot"]
    require(len(original) == 1 and box.spec.get("family"), "No unique family communicator.")
    observations = box.transport.ready_participants(original)
    matches = [p for p in observations if p["child"] == original[0]["child"]]
    require(len(matches) == 1, "Verify the original idle communicator before assignment.")
    with box.connect() as db, store.transaction(db):
        child = _communicator(db, box, root, matches[0], to)
        return {"ready": True, "child": child.child_id, "to": to}


def delegated(box, root, participant, args):
    from .managed import _signal

    exact(args, "action to id body")
    to = token(args["to"])
    with box.connect() as db, store.transaction(db):
        child = _communicator(db, box, root, participant, to)
        result = mail.publish(
            db,
            box.deployment.directory,
            root,
            to="generation:" + to,
            kind="delegated",
            message_id=args["id"],
            body={"child": child.child_id, "text": args["body"]},
            _inside=True,
        )
    with box.connect() as db:
        _signal(db, result)
    return result


def refresh_guard(db, lineage):
    s = load(db)
    if s:
        for entry in s["accepted"].values():
            require(
                not (
                    "git" in entry
                    and "push" not in entry
                    and lineage
                    in (entry["owner"]["lineage"], s["owners"][s["plan"]["coordinator"]]["lineage"])
                ),
                "Reconcile the accepted Git handoff on the original owners.",
            )
        for seat, r in s["cursors"].items():
            if r["phase"] not in ("queued", "done") and lineage in (
                s["owners"][seat]["lineage"],
                s["owners"][s["plan"]["coordinator"]]["lineage"],
            ):
                raise Conflict("Finish the lane and its handoff on the original family first.")


def _running_return(row, turn):
    # A withdrawn close can also have a verified first poll. Only an acknowledged
    # dispatch and that poll on the same parent turn establish a running report.
    receipt = json.loads(row["push_receipt"] or "{}")
    poll = json.loads(row["inspection"] or "{}")
    return (
        row["phase"] == "closed"
        and row["checked"] == row["pushed"] == 1
        and row["turn"] == turn
        and (
            row["disposition"] in (None, "push-delivered")
            or row["disposition"] in ("native-final", "open-final")
            and isinstance(receipt, dict)
            and receipt.get("mode") == row["disposition"].split("-")[0]
            and receipt.get("child_turn") == receipt.get("id")
            and row["owner"] == row["original_child"]
        )
        and isinstance(receipt, dict)
        and receipt.get("state") == "delivered"
        and receipt.get("native_turn") == turn
        and isinstance(receipt.get("id"), str)
        and receipt["id"].strip()
        and isinstance(poll, dict)
        and poll.get("kind") == row["job_kind"] == "session"
        and poll.get("reference") == row["job"]
        and poll.get("turn") == turn
        and poll.get("status") == "running"
        and poll.get("source") == "native-first-poll"
        and isinstance(poll.get("call"), str)
        and DIGEST.fullmatch(poll["call"]) is not None
        and poll.get("exit_code", False) is None
    )


def continuation(db, root, lane, cycle, turn, item, delay, cutoff):
    """Called in the WAIT transaction, after a native session witness."""
    s = load(db)
    seat = mail._actor(db, root)["alias"]
    require(
        s and seat in s["owners"] and s["owners"][seat] == _pin(db, seat), "No enrolled producer."
    )
    r = s["cursors"].get(token(lane))
    coord = s["plan"]["coordinator"]
    require(
        r
        and (
            seat == lane
            and r["phase"] in ("working", "handoff", "blocked")
            or seat == coord
            and r["phase"] == "working"
        ),
        "No pending lane producer.",
    )
    producer = coord if r["phase"] in ("handoff", "blocked") else lane
    require(_pin(db, producer) == s["owners"][producer], "Producer changed.")
    writer = db.execute(
        "SELECT endpoint FROM generations WHERE native_thread=?", (s["owners"][producer]["thread"],)
    ).fetchone()
    require(
        writer and writer[0] and writer[0] != "managed-mail:disconnected", "Producer disconnected."
    )
    require(
        not db.execute(
            "SELECT 1 FROM effects WHERE lineage IN (?,?) AND status='unknown'",
            (root.lineage, s["owners"][producer]["lineage"]),
        ).fetchone(),
        "Unknown effect.",
    )
    if r["phase"] in ("handoff", "blocked"):
        msg = mail._message(db, r["request"])
        require(
            msg["status"] in ("pending", "claimed")
            and msg["kind"] == "lane-request"
            and (msg["sender"], msg["sender_epoch"]) == (root.lineage, root.epoch)
            and (msg["recipient"], msg["recipient_epoch"])
            == (s["owners"][coord]["lineage"], s["owners"][coord]["epoch"])
            and mail._eligible(db, msg, mail.MailWindow())
            and not db.execute(
                "SELECT 1 FROM messages WHERE reply_to=?", (r["request"],)
            ).fetchone(),
            "Request already consumed.",
        )
    chain = r.setdefault("cycles", {}).setdefault(seat, [])
    require(
        (len(chain) < 3 or s["plan"].get("repeat_ten") is True)
        and isinstance(item, str)
        and item
        and isinstance(turn, str)
        and turn
        and delay == (120, 300, 600)[min(len(chain), 2)]
        and cutoff is not None
        and delay < cutoff <= delay + 120,
        "Respect the original 2/5/10 minute return budget and cutoff.",
    )
    current = waits._bound(db, root, cycle)
    if chain:
        previous = chain[-1]
        last = waits._bound(db, root, previous["cycle"])
        require(
            _running_return(last, turn)
            and last["original_child"] == current["original_child"]
            and last["job_kind"] == current["job_kind"]
            and last["job"] == current["job"] == previous["handle"]
            and last["clock"] == current["clock"]
            and last["deadline"] < current["deadline"]
            and last["boot"] == current["boot"]
            and previous["producer"] == producer
            and item == previous["item"],
            "First inspect this producer's original running handle.",
        )
    chain.append(
        dict(
            cycle=cycle,
            turn=turn,
            item=item,
            producer=producer,
            handle=current["job"],
            deadline=current["deadline"],
            expires=current["expires"],
        )
    )
    save(db, s)


def dispatch(repo, args, *, proof=None):
    from . import graph

    dep, _ = peer_links._source(repo)
    if getattr(args, "team", None) is not None:
        from .named import normalize

        require(proof and proof["name"] == normalize(args.team), "Verify the service name.")
    if proof is not None:
        require(
            args.action.startswith("service-") and proof["identity"]["deployment"] == dep.id,
            "Review the selected service deployment.",
        )
    if args.action.startswith("batch-"):
        from . import batches

        return batches.operator(repo, args)
    with store.connect(
        dep.directory, dep.id, readonly=args.action in ("status", "service-status")
    ) as db:
        if args.action.startswith("service-"):
            from . import services

            return services.operator(db, args, proof=proof)
        if args.action == "status":
            result = status(db)
            return {"coordination": result, "message": store.encoded(result)}
        with store.transaction(db):
            if args.action == "release":
                s = load(db)
                require(s and args.seat in s["cursors"], "No held lane.")
                r = s["cursors"][args.seat]
                require(
                    r["phase"] == "human" and args.occurrence == r["occurrence"],
                    "Review the current human stop.",
                )
                r.update(phase="queued", decision=_evidence(args.evidence))
                save(db, s)
                store.event(db, "lane-operator-release", None, None, dict(lane=args.seat, **r))
                return {"coordination": status(db, s), "message": "Released the reviewed lane."}
            graph.require_private_path(args.file)
            require(
                not graph.cursor(dep.directory)["revision"],
                "Keep serial plans on their original graph.",
            )
            from . import refresh

            refresh.guard_first_plan(db)
            result = configure(
                db, repo, json.loads(Path(args.file).read_bytes()), getattr(args, "ticket", None)
            )
            return {"coordination": result, "message": store.encoded(result)}


def register(commands, output_flag):
    parser = commands.add_parser("lanes", help="review private coordination and integration scope")
    parser.add_argument("--team", help="select a named root for service administration only")
    sub = parser.add_subparsers(dest="action", required=True)
    for action in (
        "preview",
        "apply",
        "status",
        "release",
        "service-grant",
        "service-revoke",
        "service-status",
        "service-ack",
        "batch-grant",
        "batch-status",
        "batch-revoke",
    ):
        p = sub.add_parser(action)
        if action in ("preview", "apply", "batch-grant", "service-grant"):
            p.add_argument("file")
        if action == "apply":
            p.add_argument("ticket")
        if action == "service-ack":
            p.add_argument("event")
        if action in ("batch-revoke", "service-revoke"):
            p.add_argument("grant")
        if action == "release":
            p.add_argument("seat")
            p.add_argument("occurrence", type=int)
            p.add_argument("evidence")
        output_flag(p)
