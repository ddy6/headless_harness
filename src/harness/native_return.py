"""One reviewer timer. Authority comes from the admitted writer and indexed native history."""

import json
import math
import os
import re
from datetime import datetime
from pathlib import Path

from . import codex_downgrade as history
from . import hybrid, native_poll, store, waits, wake
from .family import check


def assignment(cycle):
    return f"Call harness_wait once with action timer and cycle {cycle}. Reply only with its final text."


def final(cycle):
    return "WAIT_READY " + cycle


def delivery(mode, turn, item, now):
    return {"mode": mode, "boundary": turn, "item": item, "start": now}


def sealed(row):
    return store.fingerprint(
        store.encoded(
            [
                row[k]
                for k in (
                    "id",
                    "lineage",
                    "epoch",
                    "parent",
                    "original_child",
                    "owner",
                    "job_kind",
                    "job",
                    "clock",
                    "boot",
                    "deadline",
                    "expires",
                    "check_result",
                )
            ]
        )
    )


def reserve(enrollment, params):
    grant = enrollment.grant
    box = enrollment.mailbox
    with box.connect() as db, store.transaction(db):
        row = current(db, enrollment)
        stamp = enrollment.clock()
        check(
            row["phase"] == "assignment-unknown"
            and not row["checked"]
            and not row["assignment"]
            and row["expires"] > stamp.monotonic_ns >= grant.start
            and (row["clock"], row["boot"]) == (stamp.clock_source, stamp.boot_id),
            "Keep the original timer. Do not assign again.",
        )
        db.execute(
            "UPDATE waits SET phase='timing',assignment=?,checked=1 WHERE id=?",
            (enrollment.assignment_item, grant.cycle),
        )
        store.event(
            db,
            "wait-timer-reserved",
            grant.root.lineage,
            grant.root.epoch,
            {"cycle": grant.cycle, "turn": params["turnId"], "mode": grant.mode},
        )
        return (row["deadline"] - stamp.monotonic_ns) / 1e9


def current(db, enrollment):
    from .managed_wait import _endpoint

    grant, box = enrollment.grant, enrollment.mailbox
    row = waits._bound(db, grant.root, grant.cycle)
    check(
        grant.lifetime is box.transport.lifetime
        and box.transport.connection_healthy()
        and box.root == grant.root
        and _endpoint(db, grant.root) == grant.endpoint
        and not enrollment.ambiguous
        and sealed(row) == grant.seal
        and row["owner"] == grant.child
        and waits._has_duty(db, grant.child, "wait-owner")
        and not row["transfer_allowed"],
        "Reconcile on the original writer.",
    )
    return row


def timer(enrollment, params):
    delay = reserve(enrollment, params)
    try:
        return _sleep(enrollment, params, delay)
    except (store.StateConflict, OSError, ValueError, RuntimeError):
        grant = enrollment.grant
        with enrollment.mailbox.connect() as db, store.transaction(db):
            if db.execute(
                "UPDATE waits SET phase='held' WHERE id=? AND phase='timing' AND pushed=0",
                (grant.cycle,),
            ).rowcount:
                store.event(
                    db,
                    "wait-timer-held",
                    grant.root.lineage,
                    grant.root.epoch,
                    {"cycle": grant.cycle},
                )
        raise


def _sleep(enrollment, params, delay):
    grant, box = enrollment.grant, enrollment.mailbox
    # Sleep in the authenticated child RPC, never on the broker's serial event queue.
    if box.transport.timer_interrupted(grant.stop, max(0, delay)):
        raise store.StateConflict("Writer closed or timer withdrawn. Inspect the original cycle.")
    check(wake.route(box, enrollment.reviewer) == grant.mode, "Return capability changed.")
    with box.connect() as db, store.transaction(db):
        row = current(db, enrollment)
        now = enrollment.clock()
        check(
            row["phase"] == "timing"
            and not row["pushed"]
            and row["assignment"] == enrollment.assignment_item
            and waits._due(row, grant.child, now.clock_source, now.boot_id, now.monotonic_ns),
            "Timer expired, withdrawn or invalid. Do not dispatch.",
        )
        eligible = (
            box.transport.idle_after(grant.root.thread, grant.boundary)
            if grant.mode == hybrid.NATIVE
            else box.transport.admitted_turn(grant.root.thread, grant.boundary)
        )
        check(eligible, "Parent boundary changed. Hold the original cycle.")
        grant.timer_turn = params["turnId"]
        receipt = {
            "state": "unknown",
            "mode": grant.mode,
            "child_turn": grant.timer_turn,
            "ready_ns": now.monotonic_ns,
        }
        db.execute(
            "UPDATE waits SET phase='final-pending',push_receipt=? WHERE id=?",
            (store.encoded(receipt), grant.cycle),
        )
        store.event(
            db,
            "wait-final-pending",
            grant.root.lineage,
            grant.root.epoch,
            {"cycle": grant.cycle, "mode": grant.mode},
        )
        return {"final": final(grant.cycle)}


def events(thread):
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve(strict=True)
    with history._open_rollout(home, thread) as (stream, size):
        header = json.loads(stream.readline(history._MAX_CONTEXT_RECORD + 1))
        check(
            header["type"] == "session_meta" and header["payload"]["id"] == thread,
            "Missing original thread.",
        )
        for index, row in enumerate(history._events_from_end(stream, stream.tell(), size)):
            check(index < 512, "Native return evidence exceeded its bound.")
            yield row


def _stamp(event):
    """Compare indexed instants, including equal timestamps at host resolution."""
    value = event["timestamp"]
    if isinstance(value, str):
        stamp = datetime.fromisoformat(value)
        check(stamp.tzinfo is not None, "Missing return time zone.")
        return stamp
    check(
        type(value) is int or (type(value) is float and math.isfinite(value)),
        "Invalid return time.",
    )
    return value


_YIELDED = re.compile(
    r"Script running with cell ID ([A-Za-z0-9_-]+(?::[A-Za-z0-9_-]+)*)\n"
    r"Wall time [0-9]+(?:\.[0-9]+)? seconds\nOutput:\n"
)


def _collects(call, cell):
    if call.get("name") != "wait" or not isinstance(call.get("arguments"), str):
        return False
    args = json.loads(call["arguments"], object_pairs_hook=native_poll._unique)
    return (
        isinstance(args, dict)
        and args.get("cell_id") == cell
        and set(args) <= {"cell_id", "yield_time_ms", "max_tokens", "terminate"}
        and args.get("terminate", False) is False
        and all(
            type(args[k]) is int and args[k] > 0
            for k in ("yield_time_ms", "max_tokens")
            if k in args
        )
    )


def _timer_script(call, cycle):
    """Only a single literal timer call can account for a yielded exec."""
    body = native_poll._exec_input(call)
    if body.startswith("// @exec:"):
        header, _, body = body.partition("\n")
        settings = json.loads(
            header.removeprefix("// @exec:"), object_pairs_hook=native_poll._unique
        )
        if not (
            isinstance(settings, dict)
            and set(settings) <= {"yield_time_ms", "max_output_tokens"}
            and all(type(n) is int and n > 0 for n in settings.values())
        ):
            return False
    # Accept the stock inline and local-result forms. Never evaluate tool input.
    action = r"""(?:"action"|'action'|action)\s*:\s*(?:"timer"|'timer')"""
    value = re.escape(cycle)
    token = rf"""(?:"cycle"|'cycle'|cycle)\s*:\s*(?:"{value}"|'{value}')"""
    params = rf"(?:{action}\s*,\s*{token}|{token}\s*,\s*{action})"
    invocation = rf"await\s+tools\.harness_wait\(\s*\{{\s*{params}\s*,?\s*\}}\s*\)"
    local = rf"(?:const|let|var)\s+(?P<result>[a-zA-Z_]\w*)\s*=\s*{invocation}(?:\s*;|\n)\s*"
    for prefix, expression in (("", invocation), (local, "(?P=result)")):
        for output in (expression, rf"JSON\.stringify\(\s*{expression}\s*\)"):
            if re.fullmatch(prefix + rf"text\(\s*{output}\s*\);?", body):
                return True
    return False


def _timer_exchange(rows, cycle):
    """One authenticated exec, optionally collected in order on its own host cell."""
    if not rows or len(rows) % 2:
        return False
    cell = None
    seen = set()
    for pos in range(0, len(rows), 2):
        call, result = rows[pos : pos + 2]
        kind = "custom_tool_call" if pos == 0 else "function_call"
        ident = call.get("call_id")
        if (
            call.get("type") != kind
            or call.get("namespace") not in (None, "functions")
            or not isinstance(ident, str)
            or not ident.strip()
            or ident in seen
            or result.get("type") != kind + "_output"
            or result.get("call_id") != ident
            or any(
                key in frame
                for frame in (call, result)
                for key in ("error", "terminated", "timed_out")
            )
        ):
            return False
        seen.add(ident)
        if pos == 0:
            if call.get("name") != "exec" or (len(rows) > 2 and not _timer_script(call, cycle)):
                return False
        elif not _collects(call, cell):
            return False
        output = result.get("output")
        if pos + 2 == len(rows):
            # Older uninterrupted tool pairs can omit the result body. A wait cannot.
            if not pos and "output" not in result:
                return True
            return (
                isinstance(output, list)
                and len(output) == 2
                and all(
                    isinstance(block, dict)
                    and block.get("type") == "input_text"
                    and isinstance(block.get("text"), str)
                    for block in output
                )
                and re.fullmatch(
                    r"Script completed\nWall time [0-9]+(?:\.[0-9]+)? seconds\nOutput:\n",
                    output[0]["text"],
                )
                is not None
                and json.loads(output[1]["text"], object_pairs_hook=native_poll._unique)
                == {"final": final(cycle)}
            )
        yielded = _YIELDED.fullmatch(output) if isinstance(output, str) else None
        if not yielded or (cell is not None and cell != yielded[1]):
            return False
        cell = yielded[1]
    return False


def _timer_history(child, grant, assigned, finished):
    """Join the sole reserved timer to one directed input and its bounded tool history."""
    tools = []
    latest = finished
    incoming = replied = False
    for event in child:
        p = event["payload"]
        kind = p.get("type")
        if event["type"] == "event_msg":
            if kind in ("task_started", "turn_started"):
                return (
                    incoming
                    and p.get("turn_id") == grant.timer_turn
                    and p.get("root_turn_id") == grant.origin
                    and assigned <= _stamp(event) <= latest
                    and _timer_exchange(tools[::-1], grant.cycle)
                )
            if kind in ("turn_aborted", "task_complete", "turn_complete", "user_message"):
                return False
        if event["type"] != "response_item" or kind in ("reasoning", "additional_tools"):
            continue
        meta = p.get("internal_chat_message_metadata_passthrough", {})
        stamp = _stamp(event)
        if (
            incoming
            or not isinstance(meta, dict)
            or meta.get("turn_id", grant.timer_turn) != grant.timer_turn
            or stamp > latest
        ):
            return False
        latest = stamp
        if kind == "agent_message":
            if (
                meta.get("turn_id") != grant.timer_turn
                or p.get("author") != "/root"
                or p.get("recipient") != "/root/reviewer"
            ):
                return False
            incoming = True
        elif kind == "message" and p.get("role") == "assistant":
            if tools or replied:
                return False
            replied = True
        else:
            tools.append(p)
    return False


def _assignment_boundary(parent, grant, assignment_id, assigned):
    """A protected assignment ID must occur once inside its actual parent turn."""
    for event in parent:
        p = event["payload"]
        if event["type"] == "response_item" and p.get("call_id") == assignment_id:
            return False
        if event["type"] != "event_msg":
            continue
        if p.get("type") in ("task_started", "turn_started"):
            return (
                p.get("turn_id") == grant.boundary
                and p.get("root_turn_id") == grant.origin
                and _stamp(event) <= assigned
            )
        if p.get("type") in ("turn_aborted", "task_complete", "turn_complete"):
            return False
    return False


def matches_assignment(p, grant, assignment_id, *, corroborate=None, continued=False):
    meta = p.get("internal_chat_message_metadata_passthrough")
    if not (
        p.get("type") == "function_call"
        and p.get("name") == "followup_task"
        and p.get("namespace") == "collaboration"
        and p.get("call_id") == assignment_id
        and isinstance(meta, dict)
        and meta.get("turn_id") == grant.boundary
    ):
        return False
    args = json.loads(p["arguments"], object_pairs_hook=native_poll._unique)
    if (
        not isinstance(args, dict)
        or set(args) != {"message", "target"}
        or args["target"] != "/root/reviewer"
    ):
        return False
    message = args["message"]
    if message == assignment(grant.cycle):
        return not continued or (corroborate is not None and corroborate())
    # Recognize only framing. Never decrypt, persist or authenticate by ciphertext.
    return (
        corroborate is not None
        and isinstance(message, str)
        and re.fullmatch(r"gAAAA[A-Za-z0-9_-]{93,4091}={0,2}", message) is not None
        and corroborate()
    )


def _previous(parent, grant, assignment_id, finished, match):
    ended = False
    output = False
    for event in parent:
        p = event["payload"]
        if event["type"] == "event_msg":
            if p.get("type") in {"task_complete", "turn_complete"}:
                check(
                    not ended and p["turn_id"] == grant.boundary and _stamp(event) <= finished,
                    "Reviewer finished before the parent ended.",
                )
                ended = True
            check(
                p.get("type")
                not in {"user_message", "task_started", "turn_started", "turn_aborted"},
                "Interrupted parent assignment.",
            )
        if event["type"] != "response_item" or p.get("type") in {"reasoning", "additional_tools"}:
            continue
        if ended and not output and p.get("type") == "message" and p.get("role") == "assistant":
            continue
        if (
            ended
            and not output
            and p.get("type") == "function_call_output"
            and p.get("call_id") == assignment_id
        ):
            meta = p.get("internal_chat_message_metadata_passthrough", {})
            check(
                isinstance(meta, dict) and meta.get("turn_id", grant.boundary) == grant.boundary,
                "Wrong assignment receipt turn.",
            )
            output = True
            continue
        check(
            ended and output and match(event),
            "Assignment was not the last action of the original parent.",
        )
        return
    raise store.StateConflict("Missing original assignment.")


def _session_frame(row, turn, states):
    """Only the brokered command-session annotation, never free-form developer text."""
    if row.get("type") != "message" or row.get("role") != "developer":
        return False
    meta = row.get("internal_chat_message_metadata_passthrough") or {}
    check(
        meta.get("turn_id", turn) == turn
        and any(
            row.get("content")
            == [{"type": "input_text", "text": f"<command_sessions>{state}</command_sessions>"}]
            for state in states
        ),
        "Unexpected host message during original collection.",
    )
    return True


def _open_exchange(rows, assignment_id, turn):
    """Join the assignment output to one successful, distinct mailbox exchange."""
    check(len(rows) >= 6, "Incomplete open wait.")
    assigned, call, result = rows[:3]
    wait_id = call.get("call_id")
    check(
        assigned.get("type") == "function_call_output"
        and assigned.get("call_id") == assignment_id
        and call.get("type") == "function_call"
        and call.get("namespace") == "collaboration"
        and call.get("name") == "wait_agent"
        and isinstance(wait_id, str)
        and wait_id.strip()
        and wait_id != assignment_id
        and result.get("type") == "function_call_output"
        and result.get("call_id") == wait_id,
        "No matching open wait.",
    )
    for item in (assigned, call, result):
        meta = item.get("internal_chat_message_metadata_passthrough", {})
        check(isinstance(meta, dict) and meta.get("turn_id", turn) == turn, "Wrong mailbox turn.")
    receipt = json.loads(result["output"], object_pairs_hook=native_poll._unique)
    check(
        isinstance(receipt, dict)
        and receipt.get("timed_out") is False
        and set(receipt) <= {"timed_out", "message"}
        and receipt.get("message", "Wait completed.") == "Wait completed.",
        "Missing or ambiguous mailbox completion.",
    )


def trace(grant, turn, assignment_id, report, *, verified_pair=None):
    """Authenticate the final independently of client labels, prompt text and tool arguments."""
    child = grant.child
    marker = final(grant.cycle)
    child_events = events(child)
    for event in child_events:
        p = event["payload"]
        if event["type"] == "event_msg" and p.get("type") in (
            "task_complete",
            "turn_complete",
            "task_started",
            "turn_started",
            "turn_aborted",
        ):
            check(
                p["type"] in ("task_complete", "turn_complete")
                and p.get("turn_id") == grant.timer_turn
                and p.get("last_agent_message") == marker,
                "Original reviewer has no matching final.",
            )
            finished = _stamp(event)
            break
    else:
        raise store.StateConflict("Missing child completion.")
    # A visible assignment proves its text, never the identity of a yielded cell.
    # Bound the extra evidence to the same indexed reviewer turn.
    timer_turn = []
    for event in child_events:
        timer_turn.append(event)
        if event["type"] == "event_msg" and event["payload"].get("type") in (
            "task_started",
            "turn_started",
        ):
            break
    tools = [
        e["payload"]
        for e in reversed(timer_turn)
        if e["type"] == "response_item"
        and e["payload"].get("type")
        in ("custom_tool_call", "custom_tool_call_output", "function_call", "function_call_output")
    ]
    continued = bool(tools) and not (
        len(tools) == 2
        and tools[0].get("name") in ("exec", "harness_wait")
        and tools[1].get("type") == tools[0]["type"] + "_output"
        and tools[0].get("call_id") == tools[1].get("call_id")
        and (tools[0]["name"] == "harness_wait" or isinstance(tools[1].get("output"), list))
    )
    native = grant.mode == hybrid.NATIVE
    if not native:
        check(grant.mode == hybrid.OPEN and turn == grant.boundary, "Mailbox wait ended.")
    check(isinstance(assignment_id, str) and assignment_id.strip(), "Missing assignment ID.")
    timeline = []
    parent = events(grant.root.thread)

    def match(event):
        def corroborate():
            # Protected and continued calls need both the live writer's interaction and completion
            # and the original timer turn in the independently indexed child history.
            return (
                verified_pair == (assignment_id, grant.child, grant.timer_turn)
                and bool(grant.origin)
                and _assignment_boundary(parent, grant, assignment_id, _stamp(event))
                and _timer_history(timer_turn, grant, _stamp(event), finished)
            )

        return matches_assignment(
            event["payload"], grant, assignment_id, corroborate=corroborate, continued=continued
        )

    for event in parent:
        p = event["payload"]
        if event["type"] == "event_msg" and p.get("type") in ("task_started", "turn_started"):
            check(p["turn_id"] == turn, "Wrong parent turn.")
            # OPEN must have stopped at the actual assignment, never its orphan output.
            check(native, "Missing open-turn assignment.")
            boundary_time = _stamp(event)
            check(
                turn != grant.boundary
                and p["root_turn_id"] == grant.origin
                and finished <= boundary_time,
                "Not a post-completion wake.",
            )
            break
        if event["type"] == "event_msg":
            check(
                p.get("type")
                not in {"user_message", "turn_aborted", "task_complete", "turn_complete"},
                "Interrupted return turn.",
            )
        if event["type"] == "response_item" and p.get("type") not in (
            "reasoning",
            "additional_tools",
        ):
            if (
                not native
                and p.get("type") == "function_call"
                and p.get("call_id") == assignment_id
            ):
                check(
                    match(event),
                    "Wrong open-turn assignment.",
                )
                boundary_time = _stamp(event)
                break
            timeline.append(event)
            check(len(timeline) <= 12, "Unexpected activity before collection.")
    else:
        raise store.StateConflict("Missing return boundary.")
    # The scan stopped at the native turn start or OPEN assignment. Preserve
    # event times through the poll and its receipt, before removing host frames.
    timeline.reverse()
    previous = boundary_time
    for item in timeline:
        stamp = _stamp(item)
        check(previous <= stamp, "Return evidence is out of order.")
        previous = stamp
    rows = [item["payload"] for item in timeline]
    if native:
        _previous(parent, grant, assignment_id, finished, match)
    else:
        _open_exchange(rows, assignment_id, turn)
        # The call may block before the reviewer finishes. Its successful
        # receipt, then delivery and collection, must follow the final.
        check(finished <= _stamp(timeline[2]), "Mailbox returned before reviewer completion.")
        rows = rows[3:]
    for row in rows:
        meta = row.get("internal_chat_message_metadata_passthrough", {})
        check(isinstance(meta, dict) and meta.get("turn_id", turn) == turn, "Mixed return turns.")
    # The host refreshes the session list on entry to a post-turn wake.
    # An open mailbox instead receives that frame after the reviewer's final.
    running = "running " + grant.handle
    exited = "exited; poll to collect " + grant.handle
    if native and rows and _session_frame(rows[0], turn, (running, exited)):
        rows.pop(0)
    msg = rows.pop(0) if rows else {}
    check(
        msg.get("internal_chat_message_metadata_passthrough", {}).get("turn_id") == turn,
        "Reviewer final belongs to another turn.",
    )
    if msg:
        expected = (
            "Message Type: FINAL_ANSWER\nTask name: /root\nSender: /root/reviewer\nPayload:\n"
            + marker
        )
        check(
            msg.get("type") == "agent_message"
            and msg.get("author") == "/root/reviewer"
            and msg.get("recipient") == "/root"
            and msg.get("content") == [{"type": "input_text", "text": expected}],
            "Only the original reviewer final may return.",
        )
    else:
        raise store.StateConflict("Missing reviewer final.")
    if not native and rows and _session_frame(rows[0], turn, (running, exited)):
        rows.pop(0)
    after = (running, exited) if report["status"] == "running" else ("none",)
    if len(rows) > 2 and _session_frame(rows[2], turn, after):
        rows.pop(2)
    if len(rows) == 3:
        native_poll.verify_report(rows.pop(), report)
    return native_poll.project(rows, grant.handle, report["status"])


def verify_connection(enrollment, turn, report):
    grant, box = enrollment.grant, enrollment.mailbox
    check(
        grant
        and grant.timer_turn
        and grant.cycle == report["cycle"]
        and grant.handle == report["handle"],
        "No matching timer.",
    )
    check(wake.route(box, enrollment.reviewer) == grant.mode, "Return capability changed.")
    with box.connect() as db:
        row = current(db, enrollment)
        check(
            row["phase"] == "final-pending" and row["assignment"] == enrollment.assignment_item,
            "This final is not pending.",
        )
    parent = box.transport._request(
        "thread/turns/list", {"threadId": grant.root.thread, "limit": 2, "itemsView": "full"}
    )["data"]
    check(
        parent and parent[0]["id"] == turn and parent[0]["status"] == "inProgress",
        "Original return is not active.",
    )
    if grant.mode == hybrid.NATIVE:
        check(
            len(parent) == 2
            and parent[1]["id"] == grant.boundary
            and parent[1]["status"] == "completed"
            and parent[0].get("rootTurnId") == grant.origin
            and not parent[0].get("clientTurnId")
            and not any(i["type"] == "userMessage" for i in parent[0]["items"]),
            "Do not consume operator or unrelated input.",
        )
    items = parent[-1 if grant.mode == hybrid.NATIVE else 0]["items"]
    evidence = [
        (i["kind"], i["agentThreadId"], i["id"])
        for i in items
        if i.get("type") == "subAgentActivity" and i.get("kind") in ("interacted", "completed")
    ]
    pair = [
        ("interacted", grant.child, row["assignment"]),
        ("completed", grant.child, "subagent-completed-" + grant.timer_turn),
    ]
    check(
        evidence[-2:] == pair
        and len({pair[0][2], pair[1][2]}) == 2
        and all(sum(i.get("id") == ident for i in items) == 1 for _, _, ident in pair),
        "Missing the matching native interaction and completion.",
    )
    return trace(
        grant,
        turn,
        row["assignment"],
        report,
        verified_pair=(row["assignment"], grant.child, grant.timer_turn),
    )


def close(enrollment, turn, report):
    grant, box = enrollment.grant, enrollment.mailbox
    try:
        witness = verify_connection(enrollment, turn, report)
    except store.StateConflict:
        raise
    except (KeyError, IndexError, OSError, ValueError, TypeError) as exc:
        raise store.StateConflict(
            "Hold for original inspection. Return evidence incomplete."
        ) from exc
    with box.connect() as db, store.transaction(db):
        row = current(db, enrollment)
        stamp = enrollment.clock()
        receipt = json.loads(row["push_receipt"] or "{}", object_pairs_hook=native_poll._unique)
        check(
            row["phase"] == "final-pending"
            and row["assignment"] == enrollment.assignment_item
            and row["checked"] == 1
            and not row["turn"]
            and not row["pushed"]
            and isinstance(receipt, dict)
            and receipt.get("mode") == grant.mode
            and receipt.get("state") == "unknown"
            and receipt.get("child_turn") == grant.timer_turn
            and type(receipt.get("ready_ns")) is int
            and stamp.monotonic_ns >= receipt["ready_ns"] >= row["deadline"]
            and waits._due(row, grant.child, stamp.clock_source, stamp.boot_id, stamp.monotonic_ns)
            and box.transport.admitted_turn(grant.root.thread, turn),
            "Original return expired, changed or already consumed.",
        )
        receipt.update(state="delivered", id=grant.timer_turn, native_turn=turn)
        db.execute(
            "UPDATE waits SET turn=?,pushed=1,disposition=?,push_receipt=? WHERE id=?",
            (turn, grant.mode + "-final", store.encoded(receipt), grant.cycle),
        )
        result = waits.OwnedResult(grant.root.thread, "session", grant.handle, report["status"])
        return waits._close_inspection(
            db, grant.root, row, result, turn, parent_report=True, witness=witness
        )
