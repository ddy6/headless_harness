"""Parent-only native demand actions. An external write always follows durable intent."""

import json
import re

from . import family, slots, store
from . import managed_bootstrap as boot
from .family import check
from .managed_policy import RootPermissions
from .managed_transport import ManagedRPCError, ManagedTransportError

FIELDS = {
    "reserve": {"task"},
    "ready": {"intent"},
    "begin": {"intent", "task"},
    "complete": {"intent"},
    "park": {"intent", "handoff", "settled"},
    "archive": {"intent"},
    "status": set(),
}
TOOL_SPEC = {
    "type": "function",
    "name": "harness_family",
    "description": (
        "Parent only. A scoped task may inherit workspace writes. No timers, network, delegated authority or descendants. Reserve a unique task before exactly one clean spawn_agent using returned task_name and agent_type. "
        "Ask for READY only. Never retry a spawn. Verify ready by intent, begin with task before one bounded followup_task, "
        "then complete after the final reply. Accept the handoff digest with park and settled=true only after all work, "
        "follow-ups and effects are settled. Only archive a parked exceptional child. Inspect status after interruptions."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(FIELDS)},
            **{k: {"type": "string"} for k in ("intent", "task", "handoff")},
            "settled": {"type": "boolean"},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}


def _archive_list(box, parent):
    page = box.transport._request(
        "thread/list", {"parentThreadId": parent, "archived": True, "limit": 50}
    )
    rows = page.get("data")
    check(
        isinstance(rows, list)
        and not page.get("nextCursor")
        and all(r.get("parentThreadId") == parent and r.get("id") for r in rows)
        and len({r["id"] for r in rows}) == len(rows),
        "Incomplete archived child inventory.",
    )
    return {r["id"]: r for r in rows}


def _handoff(turn):
    """Bind the actual final answer, never an earlier progress message."""
    items = turn["items"]
    replies = [
        i for i in items if i.get("type") == "agentMessage" and i.get("phase") != "commentary"
    ]
    check(
        len(replies) == 1
        and replies[0] is items[-1]
        and replies[0].get("phase") in (None, "final_answer")
        and isinstance(replies[0].get("text"), str)
        and replies[0]["text"].strip(),
        "Require a single unambiguous final task handoff.",
    )
    return store.fingerprint(replies[0]["text"])


def _check_completions(db, root, item, turns):
    # A busy optional child has one new turn awaiting completion. Its earlier
    # results still belong to the original assignments, in ledger order.
    completed = turns[1:-1] if item["phase"] == "busy" else turns[1:]
    receipts = [
        event
        for (detail,) in db.execute(
            "SELECT detail FROM events WHERE kind='family-task' AND lineage=? AND epoch=? ORDER BY seq",
            (root.lineage, root.epoch),
        )
        if (event := json.loads(detail))["intent"] == item["intent"]
        and event["phase"] == "completed"
    ]
    check(
        len(receipts) == len(completed)
        and all(
            receipt["parent"] == item["parent"]
            and receipt["child"] == item["child"]
            and receipt["last"] == turn["id"]
            and receipt["handoff"] == _handoff(turn)
            for receipt, turn in zip(receipts, completed, strict=True)
        )
        and (not receipts or item.get("handoff") == receipts[-1]["handoff"]),
        "Task history no longer matches the original completion receipts.",
    )


def _observe(box, db, item, *, ready=False):
    n = box.transport
    root = item["parent"]
    child = item["child"]
    spec = box.spec
    slot = spec["slots"][item["slot"]]
    view = boot.history(n, child)
    observed_state = view["status"]["type"]
    check(
        view.get("parentThreadId") == root == box.thread
        and view.get("agentRole") == item["agent_type"] == family.profile(spec)
        and view.get("cwd") == str(box.worktree)
        and observed_state in {"idle", "notLoaded"}
        and not boot.children(n, child)
        and not _archive_list(box, child),
        "Verify the original idle, childless task and profile.",
    )
    if observed_state == "idle":
        page = n._request("thread/backgroundTerminals/list", {"threadId": child})
        check(
            page.get("data") == [] and not page.get("nextCursor"),
            "Collect outstanding child handles first.",
        )
    turns = view["turns"]
    check(
        len(turns) == item["count"]
        and boot.message(turns[0], "READY")
        and all(
            t["status"] == "completed"
            and t.get("id")
            and t.get("error") is None
            and t.get("itemsView", "full") == "full"
            and isinstance(t.get("items"), list)
            for t in turns
        )
        and len({t["id"] for t in turns}) == len(turns)
        and (ready or turns[0]["id"] == item["boot_turn"]),
        "Require exact original READY and one completed native turn per assignment.",
    )
    ro = RootPermissions(box.worktree)
    observed = boot.original_child_policy(
        n,
        child,
        slot,
        box.permissions.child_scope or box.permissions,
        ro,
        task=True,
        expected_turn=turns[-1]["id"],
        expected_items=turns[-1]["items"],
    )
    check(
        observed == ro or (observed == box.permissions and boot.task_scope(observed)),
        "Require an enrolled read-only or network-disabled workspace task.",
    )
    grant = "read-only" if observed == ro else "workspace-write"
    check(ready or grant == item.get("grant"), "The effective task grant changed.")
    if ready:
        item["grant"] = grant
        item["permission_profile"] = observed.name
    last = turns[-1]
    check(
        all(
            i.get("type") not in {"subAgentActivity", "dynamicToolCall"}
            for t in turns
            for i in t["items"]
        ),
        "Task delegated work or attempted managed tools. Inspect it with its parent.",
    )
    if item["phase"] == "busy":
        check(turns[-2]["id"] == item["last"], "The prior task boundary changed.")
    elif not ready:
        check(
            last["id"] == item["last"], "Unrequested native follow-up. Reconcile the original task."
        )
    _check_completions(db, box.root, item, turns)
    check(child not in _archive_list(box, root), "Task already appears in the archived roster.")
    direct = boot.children(n, root).get(child)
    check(
        direct
        and direct.get("id") == child
        and direct.get("parentThreadId") == root
        and direct.get("agentRole") == item["agent_type"]
        and direct.get("status", {}).get("type") == observed_state == view["status"]["type"],
        "Require matching original task ownership, role and idle or unloaded state.",
    )
    return last


def _owner(box, db, root):
    from . import lifecycle

    check(
        root == box.root
        and root.thread == box.thread
        and lifecycle.generation(db, root, "active")["endpoint"] == box.endpoint
        and slots._spec(db, root).get("family") == box.spec["family"],
        "The original parent, endpoint or family changed.",
    )


def verify_parked(box):
    with box.connect() as db:
        _owner(box, db, box.root)
        items = family.records(db, box.root.lineage, box.root.epoch)
        ids = family.parked(db, box.root)
        for item in items.values():
            if item["phase"] == "parked":
                _observe(box, db, item)
        _owner(box, db, box.root)
        check(
            items == family.records(db, box.root.lineage, box.root.epoch),
            "The task ledger changed during verification.",
        )
    return ids


def _event(db, root, item, phase, **changes):
    updated = {**item, **changes, "phase": phase}
    store.event(db, "family-task", root.lineage, root.epoch, updated)
    return updated


def _settled(db, root, child):
    from . import lifecycle

    inv = lifecycle._inventory(db, root)
    check(
        not inv["waits"]
        and not inv["claims"]
        and not inv["unknown_effects"]
        and not any(
            j["pending_operation"] or j["needs_inspection"] or j["state"] in {"running", "unknown"}
            for j in inv["jobs"]
        )
        and not db.execute(
            "SELECT 1 FROM claims WHERE owner=? AND acked IS NULL", (child,)
        ).fetchone(),
        "Settle claims, jobs and WAIT before parking the task.",
    )


def _checked(box, db, root, turn):
    _owner(box, db, root)
    check(
        box.transport.admitted_turn(root.thread, turn)
        and not getattr(box.transport, "refresh_frozen", False),
        "The original parent, admission or policy changed.",
    )
    return family.records(db, root.lineage, root.epoch)


def operate(box, root, params):
    try:
        return _operate(box, root, params)
    except (ManagedTransportError, KeyError, TypeError, IndexError, OSError) as exc:
        raise store.UnresolvedEffect(
            "Incomplete native evidence. Inspect the original task. Do not repeat a native action."
        ) from exc


def _operate(box, root, params):
    args = params.get("arguments")
    turn = params["turnId"]
    op = args.get("action") if isinstance(args, dict) else None
    check(
        isinstance(op, str)
        and op in FIELDS
        and args.keys() == FIELDS[op] | {"action"}
        and all(
            isinstance(args[k], str) and re.fullmatch("[a-zA-Z0-9_-]{1,96}", args[k])
            for k in FIELDS[op] - {"settled"}
        ),
        "Supply the exact family action fields.",
    )
    policy = box.spec["family"]
    task = args.get("task")
    with box.connect() as db, store.transaction(db):
        items = _checked(box, db, root, turn)
        if op == "status":
            return family.view(db, root.lineage, root.epoch)
        if op in {"reserve", "begin"}:
            check(
                not any(
                    task in json.loads(r[0])["tasks"]
                    for r in db.execute(
                        "SELECT detail FROM events WHERE lineage=? AND epoch<? AND kind='family-task'",
                        (root.lineage, root.epoch),
                    )
                ),
                "Task key already consumed by an earlier generation.",
            )
        if op == "reserve":
            check(
                boot.task_scope(box.permissions) and box.selected_root == box.permissions,
                "Task creation needs the enrolled network-disabled workspace. No Git or development grant may flow to a task.",
            )
            check(
                not any(
                    task in t["tasks"] or t["phase"].endswith("unknown") for t in items.values()
                ),
                "Task already reserved or a prior native action is unresolved.",
            )
            check(
                len(items) < box.spec["slots"][policy["slot"]]["count"]
                or policy["next_task"]
                and len(items) == 1
                and next(iter(items.values()))["phase"] == "archived",
                "No remaining allowance. Review prior reservations with the original parent.",
            )
            known = {
                r[0]
                for r in db.execute(
                    "SELECT child FROM child_bindings WHERE lineage=? AND epoch=?",
                    (root.lineage, root.epoch),
                )
            }
            check(
                set(boot.children(box.transport, root.thread)) == known
                and len(known) < box.spec["native_slot_cap"],
                "Reconcile native slots with the original roster.",
            )
            ticket = slots.request(db, root, policy["slot"])
            return _event(
                db,
                root,
                ticket,
                "spawn-unknown",
                task_name="task_" + ticket["intent"].replace("-", ""),
                agent_type=family.profile(box.spec),
                tasks=[task],
                reserved_turn=turn,
                count=1,
            )
        item = items.get(args["intent"])
        check(item and item["parent"] == root.thread, "Only the reserving parent may act.")
        phase = item["phase"]
        if op == "ready":
            check(phase == "spawn-unknown", "Inspect the recorded READY. Never spawn twice.")
            known = {
                r[0]
                for r in db.execute(
                    "SELECT child FROM child_bindings WHERE lineage=? AND epoch=?",
                    (root.lineage, root.epoch),
                )
            }
            direct = boot.children(box.transport, root.thread)
            check(
                known < set(direct) and len(direct) == len(known) + 1,
                "Require exactly one new child.",
            )
            (child,) = set(direct) - known
            matches = [
                match[1]
                for t in boot.history(box.transport, root.thread)["turns"]
                for i in t["items"]
                if (match := box.transport._spawn_evidence(root.thread, t["id"], i))
                and match[0] == child
            ]
            check(
                len(matches) == 1
                and matches[0].task_path == "/root/" + item["task_name"]
                and (matches[0].model, matches[0].effort) == (item["model"], item["effort"])
                and direct[child].get("agentRole") == item["agent_type"],
                "Spawn receipt does not match the reservation.",
            )
            item = _event(
                db,
                root,
                item,
                "launched",
                child=child,
                spawn_item=matches[0].item,
                spawn_turn=matches[0].turn,
            )
            last = _observe(box, db, item, ready=True)
            slots.adopt(db, root, item["intent"], item, receipt=last["id"])
            return _event(db, root, item, "ready", boot_turn=last["id"], last=last["id"])
        child = item.get("child")
        check(
            child and phase in {"ready", "busy", "completed", "parked"},
            "Inspect the original native outcome. No further attempt.",
        )
        last = _observe(box, db, item)
        if op == "begin":
            check(
                (phase == "ready" and task == item["tasks"][0])
                or (
                    phase == "parked"
                    and policy["mode"] == "optional"
                    and all(task not in t["tasks"] for t in items.values())
                ),
                "Only a new, bounded optional task can reuse a parked child.",
            )
            if phase == "parked":
                _settled(db, root, child)
            return _event(
                db,
                root,
                item,
                "busy",
                count=item["count"] + 1,
                tasks=list(dict.fromkeys([*item["tasks"], task])),
            )
        if op == "complete":
            check(phase == "busy", "Require the final task handoff.")
            return _event(db, root, item, "completed", last=last["id"], handoff=_handoff(last))
        _settled(db, root, child)
        if op == "park":
            check(
                phase == "completed"
                and args["settled"] is True
                and args["handoff"] == item["handoff"],
                "Accept the exact final handoff and settle all work first.",
            )
            return _event(db, root, item, "parked", accepted=turn)
        check(
            op == "archive" and phase == "parked" and policy["mode"] == "exceptional",
            "Only the parent may archive its safely parked exceptional child.",
        )
        pending = _event(db, root, item, "archive-unknown", archive_turn=turn)
    # Never retry after an interrupted or rejected archive.
    try:
        response = box.transport._request("thread/archive", {"threadId": child})
    except ManagedRPCError as error:
        with box.connect() as db, store.transaction(db):
            _event(db, root, pending, "archive-denied")
        raise store.UnresolvedEffect("Native archive refused. No retry.") from error
    archived = _archive_list(box, root.thread).get(child, {})
    check(
        response == {}
        and child not in boot.children(box.transport, root.thread)
        and archived.get("agentRole") == item["agent_type"]
        and isinstance(archived.get("status"), dict)
        and archived["status"].get("type") in {"idle", "notLoaded"},
        "Archive intent retained. Verify the original outcome without retry.",
    )
    with box.connect() as db, store.transaction(db):
        check(_checked(box, db, root, turn)[item["intent"]] == pending, "Lost archive ownership.")
        receipt = store.fingerprint(store.encoded([pending, response, child]))
        slots._receipt(db, item["intent"], "archived", receipt)
        db.execute(
            "UPDATE child_slots SET state='archived',receipt=? WHERE id=?",
            (receipt, item["intent"]),
        )
        db.execute("DELETE FROM child_duties WHERE child=?", (child,))
        db.execute("DELETE FROM child_bindings WHERE child=? AND parent=?", (child, root.thread))
        return _event(db, root, pending, "archived", archive_receipt=receipt, release="unverified")
