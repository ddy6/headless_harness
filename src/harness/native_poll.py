"""Verify a restricted first-action poll in the indexed parent rollout. Never retain output."""

import json
import os
import re
from pathlib import Path

from . import codex_downgrade as history
from . import store
from .family import check


def source(handle):
    check(
        handle.isascii() and handle.isdecimal() and str(int(handle)) == handle,
        "Invalid original session ID.",
    )
    args = {"session_id": int(handle), "chars": "", "max_output_tokens": 100}
    return f"const r = await tools.write_stdin({json.dumps(args)}); text(JSON.stringify(r));"


def _unique(pairs):
    value = dict(pairs)
    check(len(value) == len(pairs), "Ambiguous poll receipt.")
    return value


def verify(parent, turn, handle, status, *, report=None):
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve(strict=True)
    with history._open_rollout(home, parent) as (stream, size):
        header = json.loads(stream.readline(history._MAX_CONTEXT_RECORD + 1))
        check(
            header["type"] == "session_meta" and header["payload"]["id"] == parent,
            "Original rollout mismatch.",
        )
        actions = []
        for row in history._events_from_end(stream, stream.tell(), size):
            p = row["payload"]
            kind = p.get("type")
            if row["type"] == "event_msg" and kind in ("turn_started", "task_started"):
                check(p.get("turn_id") == turn, "Inspect the current original turn.")
                break
            if row["type"] == "response_item" and kind not in (
                "message",
                "reasoning",
                "additional_tools",
                "agent_message",
            ):
                actions.append(p)
                check(len(actions) <= 3, "Only the original poll and report are permitted.")
        else:
            raise store.StateConflict("Missing native poll boundary.")
    actions.reverse()
    if len(actions) == 3:
        verify_report(actions.pop(), report)
    return project(actions, handle, status)


def _exec_input(call):
    # The stock host can terminate the tool source with one LF. No general trimming.
    body = call.get("input", "")
    check(isinstance(body, str), "Invalid native tool input.")
    return body.removesuffix("\n")


def verify_report(call, report):
    direct = call.get("type") == "function_call" and call.get("name") == "harness_wait"
    wrapped = call.get("type") == "custom_tool_call" and call.get("name") == "exec"
    body = _exec_input(call) if wrapped else ""
    prefix = "const r = await tools.harness_wait("
    end = "); text(JSON.stringify(r));"
    check(
        call.get("namespace") in (None, "functions")
        and (direct or wrapped and body.startswith(prefix) and body.endswith(end)),
        "Unexpected action between the first poll and report.",
    )
    received = json.loads(
        call["arguments"] if direct else body[len(prefix) : -len(end)],
        object_pairs_hook=_unique,
    )
    check(report and received == report, "Poll belongs to a different parent report.")


def project(actions, handle, status):
    check(
        len(actions) == 2,
        "Missing first poll or intervening action.",
    )
    call, out = actions[:2]
    check(
        call.get("type") == "custom_tool_call"
        and call.get("namespace") in (None, "functions")
        and call.get("name") == "exec"
        and _exec_input(call) == source(handle)
        and isinstance(call.get("call_id"), str)
        and call["call_id"].strip()
        and out.get("call_id") == call["call_id"]
        and out.get("type") == "custom_tool_call_output",
        "The first tool must only poll the original session.",
    )
    blocks = out.get("output")
    check(
        isinstance(blocks, list)
        and len(blocks) == 2
        and all(
            isinstance(b, dict) and b.get("type") == "input_text" and isinstance(b.get("text"), str)
            for b in blocks
        )
        and re.fullmatch(
            r"Script completed\nWall time [0-9]+(?:\.[0-9]+)? seconds\nOutput:\n", blocks[0]["text"]
        ),
        "Invalid native poll framing.",
    )
    data = json.loads(blocks[1]["text"], object_pairs_hook=_unique)
    # Only the command result and ordinary transport metadata are evidence.
    # An error, interruption or competing status must not become a clean exit.
    check(
        isinstance(data, dict)
        and isinstance(data.get("output"), str)
        and set(data)
        <= {
            "output",
            "exit_code",
            "session_id",
            "chunk_id",
            "wall_time_seconds",
            "original_token_count",
        },
        "Missing or ambiguous shell result.",
    )
    code = data.get("exit_code")
    session = data.get("session_id")
    if session is not None:
        check(str(session) == handle and code is None, "Different running handle.")
        observed = "running"
    else:
        check(type(code) is int, "Missing terminal exit code.")
        observed = "completed" if code == 0 else "failed"
    check(status == observed, "Parent status does not match the original native poll.")
    return {
        "source": "native-first-poll",
        "call": store.fingerprint(call["call_id"]),
        "exit_code": code,
    }
