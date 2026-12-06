"""Native history-bound fork operations on a fresh operator-owned app server."""

import re
from pathlib import Path

from .managed_policy import READ_ONLY, RootPermissions
from .managed_transport import ManagedTransportError, _identifier, _thread_uuid

_PAGE_SIZE = 32
_MAX_PAGES = 16
_APPROVAL = "on-request"
_QUIET_STATES = {"idle", "notLoaded"}


class NativeForkError(ValueError):
    """The native fork proof is absent or the effect could not be established."""


def _request(transport, method, params):
    try:
        result = transport._request(method, params)
    except ManagedTransportError:
        raise NativeForkError(f"Native Codex did not confirm {method}.") from None
    if not isinstance(result, dict):
        raise NativeForkError(f"Native Codex returned invalid metadata for {method}.")
    return result


def _thread(transport, thread_id):
    reply = _request(transport, "thread/read", {"threadId": thread_id, "includeTurns": False})
    thread = reply.get("thread")
    if not isinstance(thread, dict) or thread.get("id") != thread_id:
        raise NativeForkError("Native Codex did not verify the exact stored thread.")
    return thread


def _pages(transport, method, params, *, max_pages=_MAX_PAGES):
    seen_ids, seen_cursors = set(), set()
    for _ in range(max_pages):
        reply = _request(transport, method, params)
        rows, cursor = reply.get("data"), reply.get("nextCursor")
        if not isinstance(rows, list) or len(rows) > params["limit"]:
            raise NativeForkError("Native Codex returned an invalid page.")
        for row in rows:
            item_id = row.get("id") if isinstance(row, dict) else None
            if not _identifier(item_id) or item_id in seen_ids:
                raise NativeForkError("Native Codex returned an ambiguous inventory.")
            seen_ids.add(item_id)
        yield rows
        if cursor is None:
            return
        if not isinstance(cursor, str) or not cursor or cursor in seen_cursors or not rows:
            raise NativeForkError("Native Codex returned an invalid page cursor.")
        seen_cursors.add(cursor)
        params = {**params, "cursor": cursor}
    raise NativeForkError("Native inventory exceeded the fork proof limit.")


def _turn_pages(transport, thread_id, *, limit=_PAGE_SIZE, max_pages=_MAX_PAGES):
    return _pages(
        transport,
        "thread/turns/list",
        {"threadId": thread_id, "sortDirection": "desc", "itemsView": "notLoaded", "limit": limit},
        max_pages=max_pages,
    )


def select_boundary(transport, source_id, at=None) -> str:
    """Return the requested completed turn or the newest completed source turn."""
    if not _thread_uuid(source_id) or (at is not None and not _identifier(at)):
        raise NativeForkError("The native source or cutoff identifier is invalid.")
    thread = _thread(transport, source_id)
    if (
        thread.get("historyMode") != "paginated"
        or thread.get("ephemeral") is not False
        or thread.get("parentThreadId") is not None
        or thread.get("attachedToThreadId") is not None
    ):
        raise NativeForkError("Branching requires a persisted native root with paginated history.")
    for rows in _turn_pages(transport, source_id):
        for turn in rows:
            if at is None or turn["id"] == at:
                if turn.get("status") == "completed":
                    return turn["id"]
                if at is not None:
                    raise NativeForkError("The selected native source turn did not complete.")
    raise NativeForkError("No matching completed native source turn was found.")


def validate_inputs(source_id, turn, tag, spec) -> Path:
    """Verify locally held prerequisites before reserving a native fork submission."""
    if (
        not _thread_uuid(source_id)
        or not _identifier(turn)
        or not isinstance(tag, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", tag)
    ):
        raise NativeForkError("The native fork identity is invalid.")
    worktree = spec.get("worktree")
    if not isinstance(worktree, (str, Path)) or not Path(worktree).is_absolute():
        raise NativeForkError("The fork requires an absolute worktree.")
    try:
        worktree = Path(worktree).resolve(strict=True)
    except (OSError, RuntimeError):
        raise NativeForkError("The fork worktree could not be verified.") from None
    if not worktree.is_dir() or not all(_identifier(spec.get(key)) for key in ("model", "effort")):
        raise NativeForkError("The fork worktree, model, or effort was not resolved.")
    return worktree


def _destination(thread, source_id, tag, worktree):
    destination = thread.get("id")
    if (
        not _thread_uuid(destination)
        or destination == source_id
        or thread.get("threadSource") != tag
        or thread.get("forkedFromId") != source_id
        or thread.get("parentThreadId") is not None
        or thread.get("attachedToThreadId") is not None
        or thread.get("cwd") != str(worktree)
        or thread.get("ephemeral") is not False
        or thread.get("historyMode") != "paginated"
        or not isinstance(thread.get("status"), dict)
        or thread["status"].get("type") not in _QUIET_STATES
    ):
        raise NativeForkError("Native Codex did not verify an idle fork with the expected origin.")
    return destination


def _cutoff(transport, destination, turn):
    latest = next(_turn_pages(transport, destination, limit=1, max_pages=1))
    if len(latest) != 1 or (latest[0]["id"], latest[0].get("status")) != (turn, "completed"):
        raise NativeForkError("The fork's latest native turn does not match the completed cutoff.")


def _goal(transport, thread_id, *, clear):
    params = {"threadId": thread_id}
    result = _request(transport, "thread/goal/get", params)
    if "goal" in result and result["goal"] is None:
        return
    goal = result.get("goal")
    if not clear or not isinstance(goal, dict) or goal.get("threadId") != thread_id:
        raise NativeForkError("Native Codex did not verify an absent destination goal.")
    cleared = _request(transport, "thread/goal/clear", params)
    if cleared.get("cleared") is not True:
        raise NativeForkError("Native Codex did not confirm removal of the copied goal.")
    _goal(transport, thread_id, clear=False)


def _verify(transport, source_id, turn, tag, worktree, candidate):
    if not _thread_uuid(candidate) or candidate == source_id:
        raise NativeForkError("The native fork candidate is invalid.")
    destination = _destination(_thread(transport, candidate), source_id, tag, worktree)
    _cutoff(transport, destination, turn)
    return destination


def create(transport, source_id, turn, tag, spec) -> str:
    """Submit one native fork, then verify the exact cutoff and clear its copied goal."""
    worktree = validate_inputs(source_id, turn, tag, spec)
    result = _request(
        transport,
        "thread/fork",
        {
            "threadId": source_id,
            "lastTurnId": turn,
            "cwd": str(worktree),
            "model": spec["model"],
            "config": {"model_reasoning_effort": spec["effort"]},
            "permissions": READ_ONLY,
            "approvalPolicy": _APPROVAL,
            "ephemeral": False,
            "attachToSource": False,
            "deferGoalContinuation": True,
            "excludeTurns": True,
            "threadSource": tag,
        },
    )
    thread = result.get("thread")
    if (
        not isinstance(thread, dict)
        or not RootPermissions(worktree).matches_start(result)
        or result.get("approvalPolicy") != _APPROVAL
        or result.get("cwd") != str(worktree)
        or (result.get("model"), result.get("reasoningEffort")) != (spec["model"], spec["effort"])
    ):
        raise NativeForkError("Native Codex did not verify the read-only fork settings.")
    destination = _destination(thread, source_id, tag, worktree)
    _verify(transport, source_id, turn, tag, worktree, destination)
    _goal(transport, destination, clear=True)
    return destination


def verify_destination(transport, source_id, turn, tag, spec, candidate) -> str:
    """Verify an unused confirmed fork before the first managed resume."""
    worktree = validate_inputs(source_id, turn, tag, spec)
    destination = _verify(transport, source_id, turn, tag, worktree, candidate)
    _goal(transport, destination, clear=False)
    return destination


def reconcile(transport, source_id, turn, tag, spec, candidate=None) -> str:
    """Recover a unique persisted fork by its native tag without submitting a fork."""
    worktree = validate_inputs(source_id, turn, tag, spec)
    if candidate is not None and (not _thread_uuid(candidate) or candidate == source_id):
        raise NativeForkError("The native fork candidate is invalid.")
    matches = []
    for rows in _pages(
        transport,
        "thread/list",
        {"cwd": str(worktree), "modelProviders": [], "limit": _PAGE_SIZE},
    ):
        for row in rows:
            if row["id"] == source_id:
                continue
            if not _thread_uuid(row["id"]) or row.get("cwd") != str(worktree):
                raise NativeForkError("Native Codex returned inconsistent worktree metadata.")
            thread = _thread(transport, row["id"])
            if thread.get("threadSource") == tag:
                matches.append(thread)
                if len(matches) > 1:
                    raise NativeForkError("More than one native branch carries the recovery tag.")
    if not matches or (candidate is not None and matches[0]["id"] != candidate):
        raise NativeForkError("No unique native branch with this recovery tag was found.")
    destination = _destination(matches[0], source_id, tag, worktree)
    _cutoff(transport, destination, turn)
    _goal(transport, destination, clear=False)
    return destination
