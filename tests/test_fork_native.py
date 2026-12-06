import pytest

from harness import fork_native as native
from harness.managed_transport import ManagedTransportError

SOURCE = "00000000-0000-4000-a000-000000000001"
DEST = "00000000-0000-4000-a000-000000000002"
OTHER = "00000000-0000-4000-a000-000000000003"
TAG = "harness-fork-0123456789abcdef"
CUTOFF = "native-completed-cutoff"


class AppServer:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def _request(self, method, params):
        self.calls.append((method, params))
        assert self.replies, (method, params)
        expected, response = self.replies.pop(0)
        assert method == expected
        if isinstance(response, Exception):
            raise response
        return response


@pytest.fixture
def spec(tmp_path):
    return {"worktree": tmp_path.resolve(), "model": "native-model", "effort": "medium"}


def thread(spec, thread_id=DEST, **changes):
    return {
        "id": thread_id,
        "historyMode": "paginated",
        "ephemeral": False,
        "cwd": str(spec["worktree"]),
        "forkedFromId": SOURCE,
        "threadSource": TAG,
        "status": {"type": "notLoaded"},
        **changes,
    }


def fork_reply(spec, **changes):
    return {
        "thread": thread(spec, status={"type": "idle"}),
        "model": spec["model"],
        "reasoningEffort": spec["effort"],
        "cwd": str(spec["worktree"]),
        "approvalPolicy": "on-request",
        "activePermissionProfile": {"id": ":read-only"},
        "sandbox": {"type": "readOnly"},
        **changes,
    }


def page(*rows, next_cursor=None):
    return {"data": list(rows), "nextCursor": next_cursor}


def completed(turn=CUTOFF):
    return {"id": turn, "status": "completed", "items": []}


def test_selects_most_recent_completed_and_exact_older_turn(spec):
    source = {"thread": thread(spec, SOURCE)}
    active = {"id": "current", "status": "inProgress"}
    latest = AppServer(("thread/read", source), ("thread/turns/list", page(active, completed())))
    assert native.select_boundary(latest, SOURCE) == CUTOFF
    assert latest.calls[0][1] == {"threadId": SOURCE, "includeTurns": False}
    assert latest.calls[1][1]["itemsView"] == "notLoaded"

    older = AppServer(
        ("thread/read", source),
        ("thread/turns/list", page(active, completed("later"), next_cursor="cursor")),
        ("thread/turns/list", page(completed())),
    )
    assert native.select_boundary(older, SOURCE, CUTOFF) == CUTOFF
    assert older.calls[-1][1]["cursor"] == "cursor"
    assert not older.replies


@pytest.mark.parametrize("status", ["interrupted", "failed", "inProgress", None])
def test_select_refuses_noncompleted_explicit_turn(spec, status):
    server = AppServer(
        ("thread/read", {"thread": thread(spec, SOURCE)}),
        ("thread/turns/list", page({"id": CUTOFF, "status": status}, completed("earlier"))),
    )
    with pytest.raises(native.NativeForkError, match="did not complete"):
        native.select_boundary(server, SOURCE, CUTOFF)


@pytest.mark.parametrize(
    "changes",
    [{"historyMode": "legacy"}, {"ephemeral": True}, {"parentThreadId": OTHER}],
)
def test_select_holds_legacy_ephemeral_or_child_without_fork(spec, changes):
    server = AppServer(("thread/read", {"thread": thread(spec, SOURCE, **changes)}))
    with pytest.raises(native.NativeForkError, match="persisted native root"):
        native.select_boundary(server, SOURCE)
    assert len(server.calls) == 1


def test_create_verifies_scope_and_clears_goal_on_destination_only(spec):
    server = AppServer(
        ("thread/fork", fork_reply(spec)),
        ("thread/read", {"thread": thread(spec)}),
        ("thread/turns/list", page(completed(), next_cursor="older")),
        ("thread/goal/get", {"goal": {"threadId": DEST, "status": "active"}}),
        ("thread/goal/clear", {"cleared": True}),
        ("thread/goal/get", {"goal": None}),
    )
    assert native.create(server, SOURCE, CUTOFF, TAG, spec) == DEST
    assert server.calls[0] == (
        "thread/fork",
        {
            "threadId": SOURCE,
            "lastTurnId": CUTOFF,
            "cwd": str(spec["worktree"]),
            "model": spec["model"],
            "config": {"model_reasoning_effort": "medium"},
            "permissions": ":read-only",
            "approvalPolicy": "on-request",
            "ephemeral": False,
            "attachToSource": False,
            "deferGoalContinuation": True,
            "excludeTurns": True,
            "threadSource": TAG,
        },
    )
    assert all(params["threadId"] == DEST for _, params in server.calls[1:])
    assert not server.replies


@pytest.mark.parametrize(
    "changes",
    [
        {"approvalPolicy": "never"},
        {"sandbox": {"type": "workspaceWrite"}},
        {"activePermissionProfile": {"id": ":workspace-write"}},
        {"reasoningEffort": "low"},
        {"model": "unrequested-model"},
    ],
)
def test_create_refuses_returned_policy_drift_without_second_fork(spec, changes):
    server = AppServer(("thread/fork", fork_reply(spec, **changes)))
    with pytest.raises(native.NativeForkError, match="read-only fork settings"):
        native.create(server, SOURCE, CUTOFF, TAG, spec)
    assert len(server.calls) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"forkedFromId": OTHER},
        {"id": SOURCE},
        {"parentThreadId": SOURCE},
        {"attachedToThreadId": SOURCE},
        {"threadSource": "foreign-fork-tag"},
        {"cwd": "/different-worktree"},
        {"status": {"type": "active"}},
    ],
)
def test_verify_refuses_identity_scope_and_activity_drift(spec, changes):
    server = AppServer(("thread/read", {"thread": thread(spec, **changes)}))
    with pytest.raises(native.NativeForkError, match="exact stored thread|expected origin"):
        native.verify_destination(server, SOURCE, CUTOFF, TAG, spec, DEST)
    assert len(server.calls) == 1


def test_verify_refuses_newer_turn_or_goal_without_mutating(spec):
    row = ("thread/read", {"thread": thread(spec)})
    moved = AppServer(row, ("thread/turns/list", page(completed("subsequent-native-turn"))))
    with pytest.raises(native.NativeForkError, match="does not match"):
        native.verify_destination(moved, SOURCE, CUTOFF, TAG, spec, DEST)
    goal = AppServer(
        row,
        ("thread/turns/list", page(completed())),
        ("thread/goal/get", {"goal": {"threadId": DEST, "status": "paused"}}),
    )
    with pytest.raises(native.NativeForkError, match="absent destination goal"):
        native.verify_destination(goal, SOURCE, CUTOFF, TAG, spec, DEST)
    assert all(method != "thread/goal/clear" for method, _ in goal.calls)


def test_create_reports_unknown_without_replaying_or_leaking_provider_error(spec):
    server = AppServer(("thread/fork", ManagedTransportError("raw prompt in diagnostics")))
    with pytest.raises(
        native.NativeForkError, match=r"^Native Codex did not confirm thread/fork\.$"
    ):
        native.create(server, SOURCE, CUTOFF, TAG, spec)
    assert len(server.calls) == 1


def recovery_inventory(spec):
    return (
        "thread/list",
        page(*({"id": item, "cwd": str(spec["worktree"])} for item in (SOURCE, OTHER, DEST))),
    )


def test_recovers_tag_only_from_exact_cold_reads(spec):
    server = AppServer(
        recovery_inventory(spec),
        ("thread/read", {"thread": thread(spec, OTHER, threadSource="other-tag")}),
        ("thread/read", {"thread": thread(spec)}),
        ("thread/turns/list", page(completed())),
        ("thread/goal/get", {"goal": None}),
    )
    assert native.reconcile(server, SOURCE, CUTOFF, TAG, spec, candidate=DEST) == DEST
    assert not server.replies
    assert all(method not in {"thread/fork", "thread/resume"} for method, _ in server.calls)


def test_uncertain_recovery_holds_an_existing_goal_without_mutation(spec):
    server = AppServer(
        recovery_inventory(spec),
        ("thread/read", {"thread": thread(spec, OTHER, threadSource="other-tag")}),
        ("thread/read", {"thread": thread(spec)}),
        ("thread/turns/list", page(completed())),
        ("thread/goal/get", {"goal": {"threadId": DEST, "status": "paused"}}),
    )
    with pytest.raises(native.NativeForkError, match="absent destination goal"):
        native.reconcile(server, SOURCE, CUTOFF, TAG, spec)
    assert all(method != "thread/goal/clear" for method, _ in server.calls)


@pytest.mark.parametrize(
    ("other_tag", "dest_tag", "candidate", "message"),
    [
        (None, None, DEST, "No unique"),
        (None, TAG, OTHER, "No unique"),
        (TAG, TAG, DEST, "More than one"),
    ],
)
def test_recovers_neither_missing_foreign_nor_ambiguous_tag(
    spec, other_tag, dest_tag, candidate, message
):
    server = AppServer(
        recovery_inventory(spec),
        ("thread/read", {"thread": thread(spec, OTHER, threadSource=other_tag)}),
        ("thread/read", {"thread": thread(spec, threadSource=dest_tag)}),
    )
    with pytest.raises(native.NativeForkError, match=message):
        native.reconcile(server, SOURCE, CUTOFF, TAG, spec, candidate=candidate)
    assert all(method in {"thread/list", "thread/read"} for method, _ in server.calls)
