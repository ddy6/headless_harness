"""Decision and public projection for hybrid session waits. No process data in views."""

import json

from . import store

AUTO = "auto"
NATIVE = "native"
OPEN = "open"
GUARDED = "guarded-dispatch"
MANUAL = "manual"
MODES = {MANUAL, OPEN, NATIVE, GUARDED}
COMMANDS = (
    "For predictable noninteractive work use one exec_command with yield_time_ms {initial} "
    "(up to 30000 for expected duration), and an outer wait longer than the call. "
    "Use {outer} ms outer for the initial budget and {collection} ms for a single collection. "
    "Allow earlier input, approval, cancellation and deadline handling. A completed command "
    "requires no WAIT. For one exit-only session outside mandatory WAIT use at most one "
    "bounded write_stdin collection with the same session_id and empty chars. Never loop on short yields. "
    "For a running enrolled handle prepare WAIT immediately, without a grace poll. "
    "Never transfer a session to a new writer or substitute it for a registered workload."
)
ASSIGN = (
    "For an enrolled running session or scheduled check use harness_wait action prepare with the original "
    "handle as a string and due_in_seconds. The broker retains the full binding and clock. "
    "Use only the returned route. Give the exact assignment once to the existing reviewer "
    "via direct followup_task. For native end your turn immediately. For open make exactly "
    "one interruptible wait_agent call for the returned timeout. Never send again. "
    "After the matching final, run the supplied poll body alone as your first tool, then "
    "harness_wait report with that cycle, string handle and observed status. For unrelated "
    "messages do no job, graph or follow-up work and end the turn. On ambiguity keep the "
    "original handle for operator inspection. No reviewer is available for review during WAIT."
)
REVIEWER = (
    "For a Harness timer assignment the local call replaces all chunked sleeps and guarded checks. "
    "Call harness_wait once with action timer and the assigned "
    'cycle using text(await tools.harness_wait({action:"timer",cycle:"<cycle>"})). '
    "This single local wait owns the deadline. If exec yields, use functions.wait only on "
    "that same cell until complete. Return its final text verbatim once. "
    "Do no other work, progress messages, polling, pushes, transfers or handle inspection. "
    "On refusal report held once. Do not retry."
)


def plan(
    *,
    running=False,
    enrolled=False,
    scheduled=False,
    collected=False,
    interactive=False,
    expected_ms=10000,
    remaining_ms=None,
):
    """Bound both sides of an exec yield. Never extend a supplied deadline."""
    if (
        type(expected_ms) is not int
        or expected_ms < 0
        or (remaining_ms is not None and (type(remaining_ms) is not int or remaining_ms < 0))
    ):
        raise ValueError("Expected whole milliseconds.")
    if running and (enrolled or scheduled):
        return {"action": "prepare"}
    if interactive or (remaining_ms is not None and remaining_ms <= 1000):
        return {"action": "return-control"}
    if running and collected:
        return {"action": "manual"}
    budget = max(10000, min(expected_ms, 30000))
    if remaining_ms is not None:
        budget = min(budget, remaining_ms - 1000)
    return {
        "action": "collect" if running else "start",
        "yield_time_ms": budget,
        "outer_ms": budget + 1000,
        **({"chars": ""} if running else {}),
    }


def guidance():
    initial = plan()
    return COMMANDS.format(
        initial=initial["yield_time_ms"],
        outer=initial["outer_ms"],
        collection=plan(running=True, expected_ms=30000)["yield_time_ms"],
    )


def configure(spec, resolved, *, guarded, delegated):
    """Pin policy only for new managed specs. Existing snapshots are never rewritten."""
    configured = resolved["defaults"]["wake"]
    if configured == MANUAL:
        if guarded:
            raise ValueError("Manual wake policy conflicts with automatic return.")
        spec["wait_policy"] = MANUAL
        return False
    if guarded:
        return True
    if (
        configured not in {AUTO, OPEN}
        or delegated
        or not spec["provider_build"].get("entry_sha256")
    ):
        return False
    slot = spec["slots"].get("reviewer", {})
    if (
        slot.get("count") != 1
        or slot.get("activation") != "startup"
        or "wait-owner" not in resolved["roles"][slot["role"]]["duties"]
    ):
        return False
    spec["wait_policy"] = configured
    return True


def default_mode(spec):
    if spec.get("wait_policy") in {AUTO, OPEN, MANUAL}:
        return MANUAL
    return GUARDED if spec.get("managed_wait_reviewer") else MANUAL


def record(box, mode):
    root = box.root
    with box.connect() as db, store.transaction(db):
        from .managed_wait import _endpoint

        if _endpoint(db, root) != box.endpoint:
            raise store.StateConflict("Original writer changed.")
        store.event(
            db,
            "wait-capability",
            root.lineage,
            root.epoch,
            {"mode": mode, "endpoint": store.fingerprint(box.endpoint)},
        )


def view(spec, db=None, seat=None):
    mode = default_mode(spec)
    configured = spec.get("wait_policy", mode)
    fallback = "awaiting verified writer" if configured in {AUTO, OPEN} else ""
    row = None
    if db is not None and seat:
        key = (seat["lineage"], seat["epoch"])
        endpoint = seat["endpoint"]
        detached = not endpoint or endpoint == "managed-mail:disconnected"
        receipt = db.execute(
            "SELECT detail FROM events WHERE lineage=? AND epoch=? AND kind='wait-capability' ORDER BY seq DESC LIMIT 1",
            key,
        ).fetchone()
        if receipt and not detached:
            saved = json.loads(receipt[0])
            if saved.get("endpoint") == store.fingerprint(endpoint) and saved.get("mode") in MODES:
                mode = saved["mode"]
                fallback = "" if mode == NATIVE or configured == mode else "native wake unproved"
        row = db.execute(
            "SELECT phase,deadline,original_child=owner AS reviewer,check_result,disposition FROM waits WHERE lineage=? AND epoch=? ORDER BY rowid DESC LIMIT 1",
            key,
        ).fetchone()
        if detached:
            mode, fallback = MANUAL, "writer disconnected"
    phase, owner, due, kind = "idle", "parent", None, "command"
    action = "Use one bounded call."
    if row and row["phase"] != "closed":
        phase = row["phase"]
        if phase not in {
            "assignment-unknown",
            "armed",
            "checking",
            "push-unknown",
            "transfer-unknown",
            "awaiting-inspection",
            "withdrawn",
            "timing",
            "final-pending",
            "held",
        }:
            phase = "held"
        kind, due = "timed", row["deadline"]
        if phase in {"final-pending", "assignment-unknown"}:
            fallback = (
                "delivery unconfirmed" if phase == "final-pending" else "assignment unconfirmed"
            )
        owner = "reviewer" if row["reviewer"] else "communicator"
        if phase in {"withdrawn", "awaiting-inspection", "held"}:
            owner = "parent"
        action = (
            "Inspect the original handle first."
            if owner == "parent"
            else "Keep the existing owner. Do not resend."
        )
        if phase in {"held", "withdrawn"} or fallback == "writer disconnected":
            action = "Reconcile on the original writer. Never replay."
    elif mode == MANUAL:
        action = "Keep the original handle for manual inspection."
    elif mode in {NATIVE, OPEN}:
        action = "Use one bounded call. Verify the reviewer at WAIT preparation."
    summary = f"WAIT {configured} → {mode} · {owner} · {kind} · {phase}"
    if due is not None:
        summary += f" · due {due} monotonic ns"
    if fallback:
        summary += " · " + fallback
    return dict(
        configured=configured,
        effective=mode,
        owner=owner,
        state=phase,
        due_ns=due,
        work_class=kind,
        fallback=fallback,
        next_action=action,
        summary=summary + " · " + action,
    )
