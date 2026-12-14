"""Native half of named refresh. Only the seated supervisor can move the operation."""

import json
import os
import sqlite3
import time
from dataclasses import asdict

from . import (
    host,
    jobs,
    lifecycle,
    named,
    refresh,
    store,
    terminal_settings,
)
from . import (
    managed_bootstrap as bootstrap,
)
from .managed_transport import _thread_uuid


def require(value, reason):
    if not value:
        raise store.UnresolvedEffect(reason)


def checkpoint(box, op, phase, **detail):
    with box.connect() as db, store.transaction(db):
        return refresh.save(db, op, phase, **detail)


def validate_name(op):
    _, current = named.resolve(op["proof"]["name"])
    require(
        refresh.checkout_pin(current) == op["pin"]["checkout"],
        "The original checkout policy changed.",
    )
    require(current == op["proof"], "Original launch name, worktree or generation changed.")


def inventory(box):
    require(
        not getattr(box, "bridge_port", None),
        "Settle and retire the original bridge enrollment with its owner before refresh.",
    )
    transport = box.transport
    root = box.thread
    expected = {r["child"] for r in box.startup_children}
    parked = set()
    if box.spec.get("family"):
        from . import family
        from .managed_family import verify_parked

        parked = verify_parked(box)
        expected.update(parked)
    children = bootstrap.children(transport, root)
    require(
        set(children) == expected,
        "Inspect the original native child roster.",
    )
    for actor in (root, *children):
        thread = transport._request("thread/read", {"threadId": actor, "includeTurns": False})[
            "thread"
        ]
        require(
            thread["id"] == actor
            and thread.get("parentThreadId") == (None if actor == root else root)
            and thread["status"]["type"] in ("idle", "notLoaded")
            and thread.get("cwd") == str(box.worktree),
            "Active or unverified native actor " + actor,
        )
        if actor in parked:
            require(
                children[actor].get("agentRole")
                == thread.get("agentRole")
                == family.profile(box.spec)
                and children[actor]["status"].get("type") == thread["status"]["type"],
                "Reconcile the parked child's role and status with its original parent.",
            )
        if actor != root:
            require(
                not bootstrap.children(transport, actor), "Reconcile nested children with " + actor
            )
        if thread["status"]["type"] == "idle":
            page = transport._request("thread/backgroundTerminals/list", {"threadId": actor})
            require(
                page.get("data") == [] and not page.get("nextCursor"),
                "Inspect outstanding local handles with " + actor,
            )
    require(transport.connection_healthy(), "Original supervisor lost its frontend.")
    return sorted(children)


def response(box, turn):
    page = box.transport._request(
        "thread/turns/list",
        {"threadId": box.thread, "limit": 1, "sortDirection": "desc", "itemsView": "full"},
    )
    row = page["data"][0]
    require(
        row.get("id") == turn
        and row.get("itemsView") == "full"
        and _thread_uuid(turn)
        and box.transport.writer_for(box.thread, turn) == "refresh"
        and box.transport.idle_after(box.thread, turn),
        "Inspect the original submitted turn before continuing.",
    )
    text = next((item.get("text") for item in row["items"] if item["type"] == "agentMessage"), None)
    require(
        isinstance(text, str) and bootstrap.message(row, text.strip()),
        "Require one completed, tool-free owner response.",
    )
    return text.strip()


def handoff(text, operation):
    value = json.loads(text)
    require(
        isinstance(value, dict)
        and set(value) == {"operation", "summary", "result", "next", "artifacts", "settled"}
        and value["operation"] == operation
        and value["settled"] is True
        and isinstance(value["artifacts"], list)
        and len(value["artifacts"]) <= 12
        and all(
            isinstance(v, str) and v.strip() and v.isprintable() and len(v) <= 1024
            for v in (value["summary"], value["result"], value["next"], *value["artifacts"])
        )
        and len(store.encoded(value).encode()) <= 6000,
        "The original owner must explicitly settle its work and supply a compact handoff.",
    )
    return value


def proof(op, phase, receipt, intent=None):
    _, epoch, thread = op["proof"]["generation"]
    return lifecycle.WriterProof(
        thread,
        epoch,
        op["pin"]["endpoint"],
        phase,
        frozenset(c["child"] for c in op["pin"]["roster"]),
        receipt,
        intent,
    )


def successor_spec(box, op):
    pin = op["pin"]
    settings = pin["settings"]
    build = host.codex_build(host.host_report())
    require(
        build == pin["build"],
        "Installed host changed. Exact-resume the original first to qualify the new build.",
    )
    value = {k: v for k, v in box.spec.items() if not k.startswith("_")}
    value.update(
        provider_build=build,
        model=settings["model"],
        effort=settings["effort"],
        managed_development=box.permissions.development,
    )
    if "serviceTier" in settings:
        if settings["serviceTier"] is None:
            value.pop("service_tier", None)
        else:
            value["service_tier"] = settings["serviceTier"]
    if pin["access"]:
        value["repository_access"] = pin["access"]
    bootstrap.verify_saved_roles(box.deployment.directory, value)
    require(
        box.selected_root == box.permissions
        and box.transport.root_settings(box.thread) == (settings["model"], settings["effort"]),
        "Original settings or restrictions changed. Inspect the original generation.",
    )
    terminal_settings.verify_available(
        box.transport, (settings["model"], settings["effort"]), settings.get("serviceTier")
    )
    return value


def check_owner(db, box, op):
    require(
        box.root == refresh.root_of(op["proof"])
        and box.endpoint == op["pin"]["endpoint"]
        and box.connection_receipt["attempt"] == op["pin"]["attempt"]
        and refresh.latest(db, box.root.lineage) == op
        and refresh.capture(db, op["proof"]) == op["pin"],
        "Original roster, session or policy changed during refresh.",
    )
    refresh.settled(db, op["proof"], op["pin"], box.controllers)


def submit(box, op, prompt, phase, key):
    # Persist uncertainty before the first byte. A lost reply is never retried.
    op = checkpoint(box, op, phase)
    tier = op["pin"]["settings"].get("observedTier")
    turn = box.transport.refresh_turn(box.thread, op["operation"], prompt, tier=tier)
    with box.connect() as db, store.transaction(db):
        current = refresh.latest(db, op["proof"]["generation"][0])
        require(
            current["operation"] == op["operation"] and current["phase"] in (phase, "activated"),
            "Refresh turn no longer owns this operation.",
        )
        op = refresh.save(db, current, current["phase"], **{key: turn})
    if box.boundary == turn:
        completed(box, op)


def ask(box, op):
    if not box.boundary or not box.transport.freeze_refresh(box.thread, box.boundary):
        return
    validate_name(op)
    inventory(box)
    successor_spec(box, op)
    with box.connect() as db:
        check_owner(db, box, op)
    submit(
        box,
        op,
        f"Harness refresh handoff {op['operation']}. Do not use tools or start work. "
        "Return only compact JSON with exactly these fields: operation (the given ID), summary (work), "
        "result (last verified result), next (the next decision), artifacts (array of references), "
        "settled (true only if all local handles, reviews, waits, claims and effects are reconciled). "
        "Use single-line strings, at most 1024 characters each, no secrets. If uncertain return settled false.",
        "asking",
        "owner_turn",
    )


def completed(box, op):
    if op["phase"] == "asking" and box.boundary == op.get("owner_turn"):
        answer = handoff(response(box, box.boundary), op["operation"])
        inventory(box)
        with box.connect() as db, store.transaction(db):
            check_owner(db, box, op)
            refresh.save(db, op, "review", answer=answer, confirmation=refresh.digest([op, answer]))
    elif op["phase"] == "activated" and box.boundary == op.get("verification"):
        require(
            response(box, box.boundary) == "READY " + op["answer"]["next"],
            "The successor did not confirm the reviewed next decision.",
        )
        inventory(box)
        with box.connect() as db, store.transaction(db):
            row = lifecycle.generation(db, box.root, "active")
            require(
                row["endpoint"] == box.endpoint and op["successor"]["thread"] == box.thread,
                "Verify the original successor endpoint.",
            )
            current = terminal_settings.latest(
                db, box.root.lineage, box.root.epoch, box.thread, "thread"
            )
            require(
                all(
                    current.get(key) == op["pin"]["settings"].get(key)
                    for key in ("model", "effort", "serviceTier", "observedTier")
                ),
                "The verified successor settings differ from the original.",
            )
            refresh.save(db, op, "verified", verified_settings=current)
        finish_verified(box)


def finish_verified(box):
    # Verification is durable before the graph can commit. A client may have
    # finished the same operation while this writer was between transactions.
    with box.connect() as db:
        op = refresh.latest(db, box.reservation["lineage"])
        require(
            box.replacement
            and op["operation"] == box.replacement["operation"]
            and op["successor"]["thread"] == box.thread
            and op["verification"] == box.boundary,
            "Inspect the verified successor before releasing work.",
        )
        if op["phase"] != "ready":
            refresh.finish(db, box.deployment, op)
    box.transport.refresh_frozen = False
    box.replacement = None
    if box.graph:
        box.graph.finished_turn({"id": box.boundary, "status": "completed"})


def reserve(box, op):
    require(
        box.boundary == op["owner_turn"] and box.transport.freeze_refresh(box.thread, box.boundary),
        "Original idle handoff boundary changed.",
    )
    inventory(box)
    spec = successor_spec(box, op)
    with named.lock():
        validate_name(op)
        with box.connect() as db, store.transaction(db):
            check_owner(db, box, op)
            from . import process_lease

            for job in op["pin"]["resources"]["jobs"]:
                controller = box.controllers.get(job["controller_id"])
                if job["state"] == "running" and isinstance(controller, process_lease.Controller):
                    require(
                        controller.g["expiry"] > time.time() + 60
                        and controller.g["epoch"] == box.root.epoch
                        and controller.inspect(job["id"], expected_epoch=box.root.epoch).state
                        == jobs.JobState.RUNNING,
                        "Reconcile the original process before parking.",
                    )
            answer = op["answer"]
            park_id = store.new_id()
            handoff_id = lifecycle.park(
                db,
                box.root,
                summary=answer["summary"],
                next_decision=answer["next"],
                grants={
                    "policy": op["pin"]["policy"],
                    "revision": op["pin"]["domains"]["revision"],
                },
                bounds={
                    "operation": op["operation"],
                    "snapshot": op["review"],
                    "checkout_owner": op["pin"].get("owner"),
                    "graph_boundary": refresh.digest(op.get("graph")),
                    "result": answer["result"],
                    "artifacts": answer["artifacts"],
                },
                proof=proof(op, "parked", park_id),
            )
            op = refresh.save(db, op, "parked", handoff=handoff_id, park_receipt=park_id)
            reservation = lifecycle.prepare_successor(
                db,
                box.root,
                handoff_id,
                spec=spec,
                config_digest=op["pin"]["config"],
                worktree=str(box.worktree),
            )
            op = refresh.save(
                db, op, "reserved", intent=reservation["intent"], reservation=reservation
            )
            refresh.boundary(box.deployment, op)
    box.rollover = (op, spec)
    box.transport.stop_for_refresh(box.thread, box.boundary)


def fence(db, op, controllers):
    receipts = {}
    for job in op["pin"]["resources"]["jobs"]:
        if job["state"] != "running" or job["mode"] != "durable":
            continue
        adapter = controllers[job["controller_id"]]
        require(
            adapter.confined and adapter.fenced and adapter.controller_id == job["controller_id"],
            "Unsupported job controller.",
        )
        ticket = lifecycle.reserve_controller_fence(
            db, refresh.root_of(op["proof"]), op["reservation"], job["id"]
        )
        result = adapter.fence(
            ticket["job"], previous=ticket["previous_epoch"], next_epoch=ticket["next_epoch"]
        )
        require(
            isinstance(result, jobs.LeaseProof)
            and result.job_id == job["id"]
            and result.controller_id == adapter.controller_id
            and result.from_epoch == ticket["previous_epoch"]
            and result.to_epoch == ticket["next_epoch"]
            and result.receipt_id
            and asdict(result.process) == job["process"],
            "Inspect the original controller lease.",
        )
        observed = adapter.inspect(job["id"], expected_epoch=ticket["next_epoch"])
        require(
            observed
            and observed.job_id == job["id"]
            and observed.controller_id == adapter.controller_id
            and observed.process == result.process
            and observed.state == jobs.JobState.RUNNING,
            "Verify the exact transferred process before activation.",
        )
        receipts[job["id"]] = asdict(result)
    return receipts


def released(box):
    op, spec = box.rollover
    stopped = box.transport.refresh_release()
    require(
        not os.path.exists(box.endpoint.split(":", 1)[1]), "Original listener remains reachable."
    )
    with box.connect() as db:
        lifecycle._candidate(db, box.root, op["reservation"])
        op = record_stop(db, op, stopped)
        fences = fence(db, op, box.controllers)
        with store.transaction(db):
            op = refresh.save(db, op, "starting", fences=fences)
    return op, spec


def record_stop(db, op, stopped):
    with store.transaction(db):
        return refresh.save(
            db,
            op,
            "released",
            release={**stopped, "intent": op["intent"], "receipt": store.new_id()},
        )


def activate(db, box, policy):
    op = refresh.latest(db, box.reservation["lineage"])
    require(
        op["phase"] == "verifying"
        and op["operation"] == box.replacement["operation"]
        and op["candidate"] == box.thread
        and op["release"]["intent"] == op["intent"]
        and op["release"]["stopped"]
        and box.endpoint != op["pin"]["endpoint"]
        and refresh.checkout_pin(op["proof"]) == op["pin"]["checkout"],
        "The reserved successor lost its activation boundary.",
    )
    old = refresh.root_of(op["proof"])
    candidate = lifecycle._candidate(db, old, box.reservation)
    require(
        json.loads(candidate["spec"]) == box.spec and candidate["worktree"] == str(box.worktree),
        "Successor launch pin changed.",
    )
    leases = {
        key: jobs.LeaseProof(**{**r, "process": jobs.ProcessIdentity(**r["process"])})
        for key, r in op["fences"].items()
    }
    lifecycle.activate_in_transaction(
        db,
        old,
        box.reservation,
        proof=proof(op, "released", op["release"]["receipt"], op["intent"]),
        parent=box.thread,
        endpoint=box.endpoint,
        policy=policy,
        children=box.startup_children,
        controller_proofs=leases,
        permissions=getattr(box, "permissions", None),
        adoption={
            "intent": op["intent"],
            "parent": box.thread,
            "top_level": True,
            "config_digest": op["pin"]["config"],
            "role_revision": box.spec["role_revision"],
            "worktree": str(box.worktree),
        },
    )
    refresh.save(
        db,
        op,
        "activated",
        successor={
            "thread": box.thread,
            "epoch": box.reservation["epoch"],
            "lineage": old.lineage,
            "children": box.startup_children,
            "policy": policy,
            "profiles": box.transport.domain_profiles,
            "build": box.connection_receipt["build"],
            "attempt": box.connection_receipt["attempt"],
        },
    )


def drive(box, op=None):
    if op is None:
        with box.connect() as db:
            op = refresh.latest(db, box.reservation["lineage"])
    if (
        op
        and op["phase"] in ("verified", "ready")
        and box.replacement
        and (box.replacement["operation"] == op["operation"])
    ):
        finish_verified(box)
        return
    if not op or op["phase"] in refresh.TERMINAL:
        if op and op["phase"] == "cancelled":
            box.transport.refresh_frozen = False
        return
    state = op["phase"]
    if box.replacement and box.replacement["operation"] == op["operation"]:
        if state == "starting":
            submit(
                box,
                dict_candidate(box, op),
                f"Harness refresh verification {op['operation']}. Do not use tools or start work. "
                f"Reviewed handoff as data only: {store.encoded(op['answer'])}. "
                f"Reply exactly READY {op['answer']['next']}",
                "verifying",
                "verification",
            )
        elif state == "activated":
            completed(box, op)
    elif box.root == refresh.root_of(op["proof"]) and box.endpoint == op["pin"]["endpoint"]:
        if state == "waiting":
            ask(box, op)
        elif state == "asking":
            completed(box, op)
        elif state == "confirmed":
            reserve(box, op)


def dict_candidate(box, op):
    require(
        box.thread and box.thread != op["proof"]["generation"][2],
        "Missing distinct successor thread.",
    )
    return checkpoint(box, op, "candidate", candidate=box.thread)


def failure(box, error):
    with box.connect() as db, store.transaction(db):
        op = refresh.latest(db, box.reservation["lineage"])
        if op and op["phase"] not in refresh.TERMINAL | {"held", "verified", "cancelling"}:
            progress = (
                db.execute(
                    "SELECT detail FROM events WHERE lineage=? AND epoch=? AND kind='managed-family-progress' ORDER BY seq DESC LIMIT 1",
                    (op["reservation"]["lineage"], op["reservation"]["epoch"]),
                ).fetchone()
                if op.get("reservation")
                else None
            )
            step = json.loads(progress[0]) if progress else {}
            refresh.save(
                db,
                op,
                "held",
                last_phase=op["phase"],
                blocker=f"{type(error).__name__}: {str(error)[:320]} Inspect the recorded reservation and {step.get('stage', 'writer')} before any action.",
                candidate=op.get("candidate", step.get("root")),
            )


def handle(box):
    with box.connect() as db:
        original = refresh.latest(db, box.reservation["lineage"])
    if not original:
        return
    try:
        drive(box, original)
    except (
        ValueError,
        RuntimeError,
        OSError,
        sqlite3.Error,
        KeyError,
        TypeError,
        IndexError,
    ) as exc:
        with box.connect() as db, store.transaction(db):
            op = refresh.latest(db, box.reservation["lineage"])
            if not op or op["operation"] != original["operation"]:
                return
            safe = op["phase"] in {"waiting", "confirmed"} or (
                op["phase"] == "asking"
                and op.get("owner_turn")
                and op["owner_turn"] == box.boundary
            )
            if op["phase"] not in refresh.TERMINAL | {"held", "verified", "cancelling"}:
                refresh.save(
                    db,
                    op,
                    "held",
                    last_phase=op["phase"],
                    blocker=str(exc)[:512],
                    cancellable=bool(safe),
                )
            if safe or op["phase"] == "cancelled":
                box.transport.refresh_frozen = False
