"""One operator decision per original writer. All progress lives in the private ledger."""

import json
import sys
import time
from pathlib import Path

from . import (
    config,
    development,
    discovery,
    domains,
    graph,
    jobs,
    lifecycle,
    mail,
    named,
    repository_access,
    store,
    terminal_settings,
)

EVENT = "named-refresh"
TERMINAL = {"ready", "cancelled"}
ACTIONS = {
    "waiting": "Finish the original turn and inspect local jobs. Continue on this same owner.",
    "asking": "Await the recorded owner turn. Inspect that turn if interrupted. Do not resend.",
    "review": "Read the original handoff and confirm or cancel this operation.",
    "confirmed": "Keep the original terminal open for park, or cancel before park commits.",
    "cancelling": "Repeat cancellation to finish releasing this operation's graph hold.",
    "parked": "Check the parked handoff and original endpoint before reservation.",
    "reserved": "Verify release of the recorded writer and its children. Do not launch separately.",
    "released": "Inspect the stopped writer and the reserved successor.",
    "starting": "Inspect the original candidate and its recorded child attempts. Do not spawn again.",
    "verifying": "Check the successor admission and the one verification turn.",
    "activated": "Verify the successor turn and finish the existing graph transfer.",
    "verified": "Finish the verified transfer with the same confirmation. No turn will be sent.",
    "ready": "Use team resume to reconnect to this successor.",
    "cancelled": "Original ownership retained.",
    "held": "Inspect the recorded actor and last receipt. Never retry an uncertain native write.",
}


def digest(value):
    return store.fingerprint(store.encoded(value))


def latest(db, lineage):
    row = db.execute(
        "SELECT detail FROM events WHERE kind=? AND lineage=? ORDER BY seq DESC LIMIT 1",
        (EVENT, lineage),
    ).fetchone()
    return json.loads(row[0]) if row else None


def save(db, op, phase, **fields):
    lineage, epoch, _ = op["proof"]["generation"]
    previous = latest(db, lineage)
    if not db.in_transaction or (
        previous != op
        and not (
            "phase" not in op
            and (not previous or previous["phase"] in TERMINAL)
            and op["prior"] == (previous and previous["operation"])
        )
    ):
        raise store.StateConflict("The refresh changed. Read this operation again.")
    updated = {**op, "phase": phase, **fields}
    store.event(db, EVENT, lineage, epoch, updated)
    return updated


def guard_reconnect(db, row):
    if row:
        op = latest(db, row["lineage"])
        if op and op["phase"] not in TERMINAL:
            raise store.UnresolvedEffect(
                f"Inspect harness team refresh {op['proof']['name']} --status before reconnect. "
                "Cancel a pending review or reconcile the original refresh receipt."
            )


def guard_first_plan(db):
    """The refresh ledger is the fence when there is no graph store to hold."""
    for row in db.execute("SELECT id FROM lineages WHERE retired=0"):
        op = latest(db, row["id"])
        if not op or op["phase"] in TERMINAL or op["graph"] is not None:
            continue
        if op.get("reservation") or _needs_park_check(op):
            raise graph.GraphConflict(
                f"Finish named refresh {op['operation']} before creating the first graph. "
                f"Inspect harness team refresh {op['proof']['name']} --status."
            )


def root_of(proof):
    return mail.Root(*proof["generation"])


def checkout_owner(target):
    branch = discovery._git(target.worktree, "symbolic-ref", "--quiet", "HEAD", allowed=(0, 1))
    return dict(
        branch=branch.stdout.decode().strip() or None,
        commit=target.commit,
        worktree=str(target.worktree),
    )


def checkout_pin(proof):
    identity = proof["identity"]
    from . import family

    target = discovery.discover(Path(identity["target"][0]))
    return digest(
        [
            family.authority(config.read_config(Path(identity["checkout"]) / ".harness")),
            domains._sources(target),
            repository_access.topology(target),
            checkout_owner(target),
        ]
    )


def capture(db, proof):
    root = root_of(proof)
    row = lifecycle.generation(db, root, "active")
    admission = store.writer_admission(db, root.lineage, root.epoch)
    spec = next(s["spec"] for s in store.seats(db) if s["lineage"] == root.lineage) or {}
    if not admission.get("refresh_v1") or (admission.get("thread"), admission.get("endpoint")) != (
        root.thread,
        row["endpoint"],
    ):
        raise store.StateConflict(
            "Reconnect the original with the current managed CLI and finish one turn before requesting a handoff."
        )
    if not spec.get("managed_startup_roles") or spec.get("fork"):
        raise store.StateConflict(
            "This launch lacks verified fixed startup roles. Keep the original family and use exact resume."
        )
    roster = [
        dict(c)
        for c in db.execute(
            "SELECT * FROM child_bindings WHERE lineage=? AND epoch=? ORDER BY slot,ordinal",
            (root.lineage, root.epoch),
        )
    ]
    slots = [
        dict(c)
        for c in db.execute(
            "SELECT * FROM child_slots WHERE lineage=? ORDER BY rowid", (root.lineage,)
        )
    ]
    settings = terminal_settings.report(db, *proof["generation"])
    grant = development.latest(db, root.lineage, root.epoch)
    access = admission.get("repository_access")
    policy = domains.desired(db)
    thread = settings.get("thread", {})
    permission = settings.get("permission", {})
    if (
        not thread
        or thread.get("attempt") != admission["attempt"]
        or settings.get("limitation", {}).get("state") == "unavailable"
        or permission
        and (permission.get("state") != "verified" or permission.get("mode") != "enrolled")
        or grant
        and any(json.loads(row["policy"]).get(k) != v for k, v in grant["to"].items())
        or policy["revision"] != admission.get("domain_revision", 0)
        or access
        and access["revision"]
        and repository_access.selected(db, access["configuration"], row["alias"])["revision"]
        != access["revision"]
    ):
        raise store.StateConflict(
            "Resolve the current permission, model, tier or policy change on the original first. A narrowed profile cannot be widened by refresh."
        )
    from .family import parked

    allowed = parked(db, root) if spec.get("family") else set()
    if len(roster) != len(spec["managed_startup_roles"]) + len(allowed) or any(
        c["epoch"] == root.epoch
        and c["state"] not in {"closed", "inherited"}
        and not (
            spec.get("family")
            and (c["state"] == "archived" or c["state"] == "ready" and c["child"] in allowed)
        )
        for c in slots
    ):
        raise store.StateConflict(
            "Verify all startup roles and close outstanding optional slots with the original parent."
        )
    resources = lifecycle._inventory(db, root)
    effects = [
        dict(r)
        for r in db.execute(
            "SELECT id,epoch,kind,status FROM effects WHERE lineage=? ORDER BY rowid",
            (root.lineage,),
        )
    ]
    return dict(
        checkout=checkout_pin(proof),
        owner=checkout_owner(discovery.discover(Path(proof["identity"]["target"][0]))),
        config=row["config_digest"],
        spec=digest(spec),
        role=spec["role"],
        endpoint=row["endpoint"],
        build=admission["build"],
        attempt=admission["attempt"],
        roster=roster,
        slots=slots,
        controllers=admission.get("refresh_controllers", []),
        profiles=admission.get("domain_profiles", {}),
        effects=effects,
        resources=resources,
        settings=thread,
        permission=permission,
        policy=json.loads(row["policy"]),
        grant=grant,
        domains=policy,
        access=access,
        wait="guarded" if spec.get("managed_wait_reviewer") else "manual",
        bounds=spec.get("slots", {}),
    )


def settled(db, proof, pin, controllers=()):
    from . import lanes

    lanes.refresh_guard(db, proof["generation"][0])
    resources = pin["resources"]
    for k in ("waits", "claims", "unknown_effects"):
        if resources[k]:
            raise store.UnresolvedEffect(f"Reconcile {k} on the original owner before refresh.")
    jobs.check_park(db, *proof["generation"][:2])
    for job in resources["jobs"]:
        if (
            job["state"] == "running"
            and job["mode"] == "durable"
            and job["controller_id"] not in controllers
        ):
            raise store.UnresolvedEffect(
                f"Job {job['id']} requires the original controller fence. Finish it there before refresh."
            )


def check_graph(pin):
    if pin and (
        pin["blocked"]
        or pin["current"]
        and (pin["current"]["phase"] != "queued" or pin["owner"][0])
    ):
        raise store.StateConflict(
            "Settle the assigned graph occurrence before replacing this owner."
        )


def boundary(dep, op, *, finish=False):
    proof = op["proof"]
    graph.refresh_boundary(
        dep.directory,
        op["graph"],
        op["operation"],
        proof["identity"]["alias"],
        *proof["generation"][:2],
        finish=finish,
    )


def pre_park_owner(db, op):
    """Prove this operation still belongs to the admitted, unparked original."""
    from .managed import DISCONNECTED

    root = root_of(op["proof"])
    row = lifecycle.generation(db, root, "active")
    admission = store.writer_admission(db, root.lineage, root.epoch)
    pin = op["pin"]
    if (
        row["endpoint"] not in (pin["endpoint"], DISCONNECTED)
        or admission.get("thread") != root.thread
        or admission.get("attempt") != pin["attempt"]
        or admission.get("endpoint") != pin["endpoint"]
        or op.get("reservation")
        or db.execute(
            """SELECT 1 FROM handoffs WHERE lineage=? AND epoch=?
            AND json_extract(summary,'$.bounds.operation')=?""",
            (root.lineage, root.epoch, op["operation"]),
        ).fetchone()
    ):
        raise store.UnresolvedEffect("Reconcile the original writer and park before cancelling.")
    lifecycle._unreserved(db, root.lineage)
    return row


def _needs_park_check(op):
    return op["phase"] in ("confirmed", "cancelling") or (
        op["phase"] == "held" and op.get("last_phase") == "confirmed" and op.get("cancellable")
    )


def cancel(db, dep, op):
    """The caller holds both the launch-name lock and the exclusive deployment lock."""
    if op["phase"] == "cancelled":
        return op
    if _needs_park_check(op):
        row = pre_park_owner(db, op)
        # Journal the direction first. A crash after the independent graph commit
        # must never allow the old confirmation to start a new park.
        if op["phase"] != "cancelling":
            with store.transaction(db):
                op = save(db, op, "cancelling", cancellable=True, blocker=None)
        graph.cancel_refresh(dep.directory, op["graph"], op["operation"], row["alias"])
    elif op["phase"] not in ("waiting", "review") and not op.get("cancellable"):
        raise store.StateConflict("Inspect the original refresh. Cancellation is unavailable.")
    with store.transaction(db):
        return save(db, op, "cancelled", cancellable=False, blocker=None)


def finish(db, dep, op):
    """Replay the graph commit using only a durably verified successor."""
    if op["phase"] != "verified":
        raise store.StateConflict("Verify the reserved successor first.")
    successor = op["successor"]
    root = mail.Root(successor["lineage"], successor["epoch"], successor["thread"])
    lifecycle.generation(db, root, "active")
    boundary(dep, op, finish=True)
    with store.transaction(db):
        return save(db, op, "ready")


def project(op, db=None):
    pin = op.get("pin", {})
    state = op["phase"]
    g = op.get("graph") or {}
    current = g.get("current") or {}
    scope = {
        k: pin.get(k)
        for k in (
            "role",
            "roster",
            "settings",
            "owner",
            "permission",
            "policy",
            "access",
            "domains",
            "wait",
            "effects",
            "slots",
            "profiles",
            "controllers",
            "attempt",
            "build",
        )
    }
    resources = pin.get("resources", {})
    scope["jobs"] = [
        {k: r[k] for k in ("id", "mode", "state", "epoch", "limits")}
        for r in resources.get("jobs", [])
    ]
    scope["messages"] = resources.get("messages", [])
    scope["routes"] = resources.get("routes", [])
    scope["bounds"] = {
        name: {k: r.get(k) for k in ("activation", "count", "role", "model", "effort")}
        for name, r in pin.get("bounds", {}).items()
    }
    scope["outstanding"] = {
        k: len(resources.get(k, [])) for k in ("waits", "messages", "claims", "unknown_effects")
    }
    value = {
        k: op[k]
        for k in (
            "operation",
            "phase",
            "owner_turn",
            "answer",
            "handoff",
            "release",
            "successor",
            "verification",
            "blocker",
            "last_phase",
            "verified_settings",
            "park_receipt",
            "cancellable",
            "confirmation",
            "review",
            "candidate",
            "intent",
        )
        if k in op
    }
    connection = pin.get("endpoint")
    if db is not None:
        row = next(
            (r for r in store.seats(db) if r["lineage"] == op["proof"]["generation"][0]), None
        )
        connection = row and row["endpoint"]
    if state == "confirmed":
        value["cancellable"] = True
    action = ACTIONS.get(state, "Review the original identity and request a handoff.")
    if state == "confirmed" and connection != pin["endpoint"]:
        action = (
            "Original disconnected before park. Cancel this operation, then resume the original."
        )
    elif state == "held" and op.get("cancellable"):
        action = "Cancel this settled request and review the original owner."
    if db is not None and _needs_park_check(op):
        try:
            pre_park_owner(db, op)
        except (store.StateConflict, store.UnresolvedEffect) as error:
            action = str(error)
            value.update(cancellable=False, blocker=action)
    return {
        **value,
        **op["proof"],
        "scope": scope,
        "connection": connection,
        "original_endpoint": pin.get("endpoint"),
        "graph": {
            "revision": g.get("revision"),
            "coordinator": g.get("coordinator"),
            "paused": g.get("paused"),
            "occurrence": current.get("occurrence"),
            "phase": current.get("phase"),
            "seat": current.get("seat"),
        },
        "action": action,
    }


def inspect(name, action="status", ticket=None, *, target=None):
    from . import managed, presence

    with named.lock():
        repo, proof = named.resolve(name)
        identity = proof["identity"]
        if target is not None and tuple(target) != (
            identity["deployment"],
            identity["worktree_key"],
            identity["alias"],
        ):
            raise store.StateConflict(
                "The selected launch name belongs to another seat or checkout."
            )
        dep = discovery.deployment_for(repo)
        generation = proof["generation"]

        def unavailable(reason):
            if action not in ("preview", "status"):
                raise store.StateConflict(reason)
            return {**proof, "phase": "unavailable", "action": reason}

        if identity["provider"] != "codex":
            return unavailable(
                "This provider has no managed replacement. Use the existing operator terminal."
            )
        if not generation or not generation[2]:
            return unavailable(
                "Launch the original family and finish its first turn before refresh."
            )
        with store.connect(dep.directory, dep.id, readonly=action in ("preview", "status")) as db:
            old = latest(db, generation[0])
            active = old and old["phase"] not in TERMINAL
            endpoint = None
            if (
                active
                or (old and action == "status")
                or (
                    old
                    and ticket
                    and ticket in (old.get("confirmation"), old.get("operation"), old["review"])
                )
            ):
                op = old
                if action not in ("preview", "status"):
                    if op["proof"] != proof:
                        if not (
                            op["phase"] in ("verified", "ready")
                            and op["proof"]["id"] == proof["id"]
                            and op["proof"]["identity"] == identity
                            and generation
                            == [op["successor"][k] for k in ("lineage", "epoch", "thread")]
                        ):
                            raise store.StateConflict(
                                "Refresh belongs to the original shortcut and generation. Inspect its receipt."
                            )
                    if (
                        action == "confirm"
                        and op.get("confirmation")
                        and ticket == op["confirmation"]
                    ):
                        if op["phase"] == "review":
                            if (
                                capture(db, proof) != op["pin"]
                                or graph.refresh_snapshot(dep.directory) != op["graph"]
                            ):
                                raise store.StateConflict(
                                    "Scope changed. Cancel and request a new owner handoff."
                                )
                            with store.transaction(db):
                                op = save(db, op, "confirmed")
                        elif op["phase"] == "verified":
                            op = finish(db, dep, op)
                        elif op["phase"] in ("cancelling", "cancelled"):
                            raise store.StateConflict("The request was cancelled.")
                    elif action == "cancel" and ticket == op["operation"]:
                        op = cancel(db, dep, op)
                    elif action != "request" or ticket != op["review"]:
                        raise store.StateConflict(
                            "Read the original refresh again before deciding."
                        )
                    endpoint = op["pin"]["endpoint"]
            else:
                try:
                    pin = capture(db, proof)
                    settled(db, proof, pin, pin["controllers"])
                    g = graph.refresh_snapshot(dep.directory)
                    check_graph(g)
                except (store.StateConflict, store.UnresolvedEffect) as error:
                    return unavailable(str(error))
                row = next(r for r in store.seats(db) if r["lineage"] == generation[0])
                if not presence.writer_connected(dep.id, row):
                    return unavailable(
                        f"Reconnect the verified original using harness team resume {name}."
                    )
                prior = old and old["operation"]
                review = digest([proof, pin, g, prior])
                op = dict(proof=proof, pin=pin, graph=g, prior=prior, review=review)
                if action in ("preview", "status"):
                    return project(dict(op, phase="preview"))
                if action != "request" or not ticket or ticket != review:
                    raise store.StateConflict(
                        "Stale launch name or review. Preview the exact owner again."
                    )
                op["operation"] = store.new_id()
                with store.transaction(db):
                    op = save(db, op, "waiting")
                endpoint = pin["endpoint"]
            view = project(op, db)
            if endpoint and op["phase"] == "ready":
                endpoint = view["connection"]
        if endpoint and endpoint == view["connection"] and endpoint != managed.DISCONNECTED:
            managed.signal_endpoint(endpoint, "@refresh")
        return view


def control(target, values):
    action = values.get("action")
    if (
        not isinstance(action, str)
        or action not in ("preview", "request", "status", "confirm", "cancel")
        or not isinstance(values.get("name"), str)
    ):
        raise ValueError("Choose a named refresh action.")
    ticket = values.get("ticket")
    if action in ("preview", "status"):
        if "ticket" in values:
            raise ValueError("A passive read takes no decision.")
    elif not isinstance(ticket, str) or not ticket or len(ticket) > 128:
        raise ValueError("Read the current review before deciding.")
    view = inspect(values["name"], action, ticket, target=target)
    return {**view, "description": describe(view)}


def describe(view):
    i = view["identity"]
    return (
        f"{view['name']} · {i['alias']} · {i['target'][0]} · {i['deployment']} · {view['generation']} · Git {i['common'][0]}\n{view['phase']} · {view.get('blocker') or view['action']}\n"
        + json.dumps(
            {
                k: view.get(k)
                for k in (
                    "operation",
                    "connection",
                    "original_endpoint",
                    "answer",
                    "graph",
                    "scope",
                    "successor",
                    "verification",
                    "verified_settings",
                    "last_phase",
                    "action",
                )
            },
            ensure_ascii=True,
            indent=2,
        )
    )


def dispatch(args):
    action = "preview" if args.dry_run else "status"
    token = None
    for key in ("request", "confirm", "cancel"):
        if getattr(args, key, None):
            if args.dry_run:
                raise ValueError("Do not combine a refresh decision with --dry-run.")
            action, token = key, getattr(args, key)
    guided = (
        action == "status"
        and not getattr(args, "json", False)
        and sys.stdin.isatty()
        and sys.stdout.isatty()
        and not args.status
    )
    view = inspect(args.name, "preview" if guided else action, token)
    if guided:
        if view["phase"] == "preview":
            print(describe(view))
            if input("Ask this owner for a handoff? [y/N] ").lower().strip() != "y":
                return {"message": "No handoff requested."}
            view = inspect(args.name, "request", view["review"])
        elif view["phase"] == "waiting":
            view = inspect(args.name, "request", view["review"])
        deadline = time.monotonic() + 180
        while (
            view["phase"] not in TERMINAL | {"held", "unavailable"} and time.monotonic() < deadline
        ):
            if view["phase"] == "verified":
                view = inspect(args.name, "confirm", view["confirmation"])
            elif view["phase"] in ("confirmed", "cancelling") and not view.get("cancellable"):
                break
            elif view["phase"] == "cancelling":
                view = inspect(args.name, "cancel", view["operation"])
            elif view["phase"] == "confirmed" and view["connection"] != view["original_endpoint"]:
                print(describe(view))
                if (
                    input("Cancel before park and retain the original? [y/N] ").lower().strip()
                    == "y"
                ):
                    view = inspect(args.name, "cancel", view["operation"])
                break
            elif view["phase"] == "review":
                print(describe(view))
                yes = (
                    input("Park this owner and activate one successor? [y/N] ").lower().strip()
                    == "y"
                )
                view = inspect(
                    args.name,
                    "confirm" if yes else "cancel",
                    view["confirmation" if yes else "operation"],
                )
            else:
                time.sleep(0.6)
                fresh = inspect(args.name)
                if fresh.get("operation") != view.get("operation"):
                    raise store.StateConflict(
                        "The operation changed. Inspect the original receipt."
                    )
                view = fresh
    return {"refresh": view}
