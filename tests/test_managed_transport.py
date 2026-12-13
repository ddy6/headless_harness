import json
import os
import socket
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from harness import managed, store
from harness import managed_wire as wire
from harness.managed_policy import RootPermissions, runtime_controls
from harness.managed_transport import (
    GraphTurnBusy,
    ManagedRPCError,
    ManagedTransport,
    ManagedTransportError,
    _foreground_terminal,
)

TOOL = {"name": "fixture_mailbox", "inputSchema": {"type": "object"}}
ROLE = "harness_mail_pinned"
CHILD_TOOL = "harness_mail"


class Terminal:
    def __init__(self):
        self.messages = []

    def send(self, message):
        self.messages.append(message)


class Broker(ManagedTransport):
    def __init__(self, worktree, **options):
        self.native = []
        self.committed = []
        self.invoked = []
        super().__init__(
            "/bin/codex", worktree, on_admitted=self.admit, on_tool=self.tool, **options
        )
        self._server = object()
        self._initialize = {"userAgent": "fixture", "platformFamily": "unix"}
        self._front = self.front = Terminal()
        self.thread = str(uuid4())
        self._start_params = self._fixed_start(
            {
                "model": "fixture-model",
                "dynamicTools": [TOOL],
                "config": {"model_reasoning_effort": "medium"},
            }
        )
        self._approved_tools = {(None, TOOL["name"])}
        self._on_started = lambda result: self.committed.append(result["thread"]["id"])

    def admit(self, thread, turn):
        self.committed.append((thread, turn, self.writer_for(thread, turn)))

    def tool(self, params):
        assert self.admitted_turn(self.thread, params["turnId"])
        self.invoked.append(params["callId"])
        return {"success": True, "contentItems": []}

    def _send(self, row):
        self.native.append(row)

    def drain_actions(self):
        while not self._actions.empty():
            handler, args = self._actions.get_nowait()
            handler(*args)

    def start_result(self):
        return {
            "thread": {"id": self.thread, "cwd": str(self.worktree), "turns": []},
            "cwd": str(self.worktree),
            "model": "fixture-model",
            "reasoningEffort": "medium",
            "approvalPolicy": "on-request",
            "activePermissionProfile": {"id": ":read-only"},
            "sandbox": {"type": "readOnly", "networkAccess": False},
        }

    def terminal_request(self, method, params, request_id="terminal-id"):
        self._handle_front(self.front, {"id": request_id, "method": method, "params": params})

    def native_reply(self, result):
        self._handle_server({"id": self.native[-1]["id"], "result": result})

    def enroll(self):
        self.terminal_request("thread/start", {})
        self.native_reply(self.start_result())
        self.drain_actions()

    def turn_start(self, turn, *, response_first=False):
        self.terminal_request(
            "turn/start", {"threadId": self.thread, "input": [{"type": "text", "text": "test"}]}
        )
        if response_first:
            self.native_reply({"turn": {"id": turn}})
        self.event("turn/started", turn={"id": turn})
        if not response_first:
            self.native_reply({"turn": {"id": turn}})
        self.drain_actions()

    def event(self, method, **params):
        self._handle_server({"method": method, "params": {"threadId": self.thread, **params}})

    def item(self, turn, call, arguments, *, duplicate=False):
        params = {
            "turnId": turn,
            "item": {
                "id": call,
                "type": "dynamicToolCall",
                "tool": TOOL["name"],
                "arguments": arguments,
            },
        }
        self.event("item/started", **params)
        if duplicate:
            self.event("item/started", **params)

    def callback(self, turn, call, arguments):
        self._handle_server(
            {
                "method": "item/tool/call",
                "id": f"native-{call}",
                "params": {
                    "threadId": self.thread,
                    "turnId": turn,
                    "callId": call,
                    "tool": TOOL["name"],
                    "arguments": arguments,
                },
            }
        )
        self.drain_actions()
        return self.native[-1]["result"]["success"]


class ChildBroker(Broker):
    def __init__(self, worktree, prior="root-checkpoint"):
        self.profile = worktree.resolve() / "role.toml"
        self.profile.write_text(
            'model = "luna"\nmodel_reasoning_effort = "medium"\n'
            'sandbox_mode = "read-only"\ndeveloper_instructions = "pinned"\n'
        )
        self.profile.chmod(0o600)
        self.child = str(uuid4())
        self.calls = []
        self.child_invocations = []
        self.child_status = "idle"
        self.child_role = ROLE
        self.child_parent = None
        self.child_model = "luna"
        self.child_effort = "medium"
        self.permission = ":read-only"
        self.latest_child_turn = None
        self.persisted_items = []
        self.boot = {
            "id": "boot",
            "status": "completed",
            "items": [{"type": "agentMessage", "text": "READY"}],
        }
        super().__init__(
            worktree, role_files={ROLE: self.profile}, on_child_tool=self.handle_child_mail
        )
        self._approved_tools.add((None, CHILD_TOOL))
        self.child_parent = self.thread
        self.enroll()
        self.turn_start(prior)
        self.spawn(self.child, prior=prior)

    def handle_child_mail(self, params, participant):
        self.child_invocations.append((params, participant))
        return {"success": True, "contentItems": []}

    def spawn(self, child, *, slot_path="/root/reviewer", prior="root-checkpoint"):
        self.event(
            "item/completed",
            turnId=prior,
            item=self.spawn_item(child, slot_path=slot_path),
        )

    @staticmethod
    def spawn_item(child, *, slot_path="/root/reviewer"):
        return {
            "type": "subAgentActivity",
            "kind": "started",
            "id": f"spawn-{child}",
            "agentThreadId": child,
            "agentPath": slot_path,
            "model": "luna",
            "reasoningEffort": "medium",
        }

    def child_view(self):
        return {
            "id": self.child,
            "parentThreadId": self.child_parent,
            "agentRole": self.child_role,
            "model": self.child_model,
            "reasoningEffort": self.child_effort,
            "status": {"type": self.child_status},
        }

    def _request(self, method, params=None, **kwargs):
        self.calls.append((method, params))
        if method == "thread/list":
            return {"data": [self.child_view()]}
        if method == "thread/read":
            assert params == {"threadId": self.child, "includeTurns": False}
            return {"thread": self.child_view()}
        if method == "thread/items/read":
            return {"data": self.persisted_items}
        assert method == "thread/turns/list"
        sort = params["sortDirection"]
        expected = {"threadId": self.child, "limit": 1, "sortDirection": sort}
        if sort == "asc":
            expected["itemsView"] = "full"
        assert params == expected
        assert sort in {"asc", "desc"}
        return {"data": [self.boot if sort == "asc" else self.latest_child_turn]}

    def _send(self, row):
        super()._send(row)
        if row.get("method") == "thread/resume":
            self.calls.append(("thread/resume", row["params"]))
            if self.child_status == "notLoaded":
                self.child_status = "idle"
            self.native_reply(
                {
                    "thread": self.child_view(),
                    "model": self.child_model,
                    "reasoningEffort": self.child_effort,
                    "approvalPolicy": "on-request",
                    "sandbox": {"type": "readOnly"},
                    "activePermissionProfile": {"id": self.permission},
                }
            )

    def child_event(self, method, *, child=None, **params):
        self._handle_server(
            {
                "method": method,
                "params": {"threadId": child or self.child, **params},
            }
        )

    def child_start(self, turn, *, child=None):
        self.child_status = "active"
        if child is None or child == self.child:
            self.latest_child_turn = {"id": turn, "status": "inProgress"}
        self.child_event("turn/started", child=child, turn={"id": turn})

    def child_callback(self, turn, call, args, *, child=None, item_args=None, tool=CHILD_TOOL):
        child = child or self.child
        self.child_event(
            "item/started",
            child=child,
            turnId=turn,
            item={
                "type": "dynamicToolCall",
                "id": call,
                "tool": tool,
                "arguments": args if item_args is None else item_args,
            },
        )
        self._handle_server(
            {
                "id": f"child-{call}",
                "method": "item/tool/call",
                "params": {
                    "threadId": child,
                    "turnId": turn,
                    "callId": call,
                    "tool": tool,
                    "arguments": args,
                },
            }
        )
        self.drain_actions()
        return self.native[-1]["result"]["success"]


def test_child_ready_checkpoint_then_only_native_read_or_ack(tmp_path, monkeypatch):
    monkeypatch.setattr("harness.managed_transport._PROOF_TIMEOUT", 0.01)
    broker = ChildBroker(tmp_path)
    read = {"action": "read", "claim_id": "owned"}
    ack = {"action": "ack", "claim_id": "owned", "disposition": "handled"}
    broker.child_start("boot")
    assert not broker.child_callback("boot", "first", read)
    assert not broker.ready_participants()
    broker.child_event("turn/completed", turn={"id": "boot", "status": "completed"})
    broker.child_status = "idle"

    [participant] = broker.ready_participants()
    assert participant == {
        "parent": broker.thread,
        "child": broker.child,
        "task_path": "/root/reviewer",
        "profile": ROLE,
        "model": "luna",
        "effort": "medium",
        "permission_profile": ":read-only",
        "approval_policy": "on-request",
        "spawn_turn": "root-checkpoint",
        "spawn_item": f"spawn-{broker.child}",
        "boot_turn": "boot",
    }
    assert [params for method, params in broker.calls if method == "thread/resume"] == [
        {"threadId": broker.child, "excludeTurns": True}
    ]
    assert broker.ready_participants() == [participant]
    assert not broker.child_callback("boot", "replayed-boot", read)
    broker.child_start("next")
    assert broker.child_callback("next", "read", read)
    assert not broker.child_callback("next", "read", read)
    assert broker.child_callback("next", "ack", ack)
    assert not broker.child_callback("next", "list", {"action": "list"})
    assert not broker.child_callback("next", "claim", {"action": "claim", "claim_id": "owned"})
    assert not broker.child_callback("next", "match", read, item_args=ack)
    assert not broker.child_callback("next", "extra", read | {"thread_id": broker.thread})
    assert broker.child_invocations[0][1] == participant
    broker.child_event("turn/completed", turn={"id": "next", "status": "completed"})
    assert not broker.child_callback("next", "after", read)
    assert len(broker.child_invocations) == 2


@pytest.mark.parametrize("condition", ["canceled", "missing-ready", "changed-policy", "two-spawns"])
def test_unqualified_boot_or_slot_never_grants_child_mail(tmp_path, condition):
    broker = ChildBroker(tmp_path)
    if condition == "canceled":
        broker.boot["status"] = "interrupted"
    elif condition == "missing-ready":
        broker.boot["items"][0]["text"] = "READY for something else"
    elif condition == "changed-policy":
        broker.permission = ":workspace-write"
    else:
        broker.spawn(str(uuid4()), slot_path="reviewer")
    assert broker.ready_participants() == []
    resumes = [params for method, params in broker.calls if method == "thread/resume"]
    assert len(resumes) == int(condition == "changed-policy")
    broker.child_start("next")
    assert not broker.child_callback("next", "read", {"action": "read", "claim_id": "owned"})
    assert not broker.child_invocations


@pytest.mark.parametrize(
    "field,value",
    [
        ("child_role", "different"),
        ("child_model", "other-luna"),
        ("child_effort", "high"),
        ("child_parent", "other-parent"),
    ],
)
def test_changed_live_child_metadata_refuses_and_revokes_grant(tmp_path, field, value):
    broker = ChildBroker(tmp_path)
    assert len(broker.ready_participants()) == 1
    broker.child_start("next")
    setattr(broker, field, value)
    assert not broker.child_callback("next", "read", {"action": "read", "claim_id": "owned"})
    assert not broker.child_invocations
    assert broker._children[broker.child].participant is None


def test_forked_child_and_role_snapshot_drift_refuse_in_current_lifetime(tmp_path):
    broker = ChildBroker(tmp_path)
    assert len(broker.ready_participants()) == 1
    fork = str(uuid4())
    claim = {"action": "read", "claim_id": "owned"}
    broker.child_start("fork", child=fork)
    assert not broker.child_callback("fork", "fork", claim, child=fork)
    broker.profile.write_text(broker.profile.read_text() + "\n# changed")
    broker.child_start("exact-child")
    assert not broker.child_callback("exact-child", "drift", claim)
    assert not broker.child_invocations
    assert broker._children[broker.child].participant is None


def test_attestation_race_holds_and_never_resumes_a_child_observed_active(tmp_path):
    broker = ChildBroker(tmp_path)
    original = broker._request

    def concurrent_inputs(method, params=None, **kwargs):
        result = original(method, params, **kwargs)
        if method == "thread/turns/list":
            broker.child_start("racing")
        return result

    broker._request = concurrent_inputs
    assert broker.ready_participants() == []
    assert all(method != "thread/resume" for method, _ in broker.calls)


def test_registered_role_argv_uses_a_single_file_without_instruction_content(tmp_path, monkeypatch):
    role_file = tmp_path / 'role with "quote".toml'
    role_file.write_text(
        'model = "luna"\nmodel_reasoning_effort = "medium"\ndeveloper_instructions = "pinned"\n'
    )
    role_file.chmod(0o600)
    recorded = []

    def start(argv, **kwargs):
        recorded.append(argv)
        raise OSError("fixture stops before native startup")

    monkeypatch.setattr("harness.managed_transport.subprocess.Popen", start)
    with pytest.raises(ManagedTransportError):
        with ManagedTransport("/bin/codex", tmp_path, role_files={ROLE: role_file}):
            raise AssertionError("fixture never enters")
    assert recorded == [
        [
            "/bin/codex",
            "app-server",
            "--strict-config",
            "--listen",
            "stdio://",
            "-c",
            f'agents.{ROLE}.description="Managed Harness peer-mail role"',
            "-c",
            f"agents.{ROLE}.config_file={json.dumps(str(role_file.resolve()))}",
        ]
    ]


def test_managed_native_role_rejects_an_unowned_mode_or_indirect_file(tmp_path):
    role_file = tmp_path / "spec.toml"
    role_file.write_text('model = "luna"\nmodel_reasoning_effort = "medium"\n')
    role_file.chmod(0o644)
    with pytest.raises(ValueError, match="role snapshot"):
        ManagedTransport("/bin/codex", tmp_path, role_files={ROLE: role_file})
    role_file.chmod(0o600)
    link = tmp_path / "role-link.toml"
    link.symlink_to(role_file)
    with pytest.raises(ValueError, match="role snapshot"):
        ManagedTransport("/bin/codex", tmp_path, role_files={ROLE: link})


def test_unjoined_child_activity_during_resume_does_not_grant(tmp_path):
    broker = ChildBroker(tmp_path)
    native_send = broker._send

    def send_with_activity(row):
        if row.get("method") == "thread/resume":
            broker.child_start("raced")
            broker.child_status = "idle"
        native_send(row)

    broker._send = send_with_activity
    assert broker.ready_participants() == []
    assert broker._children[broker.child].resume_attempted
    assert broker._children[broker.child].participant is None


def test_joined_spawn_remains_eligible_after_parent_turn_cache_rotates(tmp_path):
    broker = ChildBroker(tmp_path)
    broker.event("turn/completed", turn={"id": "root-checkpoint"})
    for index in range(136):
        turn_id = f"parent-turn-{index}"
        broker.turn_start(turn_id)
        broker.event("turn/completed", turn={"id": turn_id})
    broker.turn_start("new-root-checkpoint")
    assert broker.writer_for(broker.thread, "root-checkpoint") is None
    assert len(broker.ready_participants()) == 1
    assert broker._children[broker.child].spawn_joined


def test_spawn_activity_before_native_root_response_waits_for_join(tmp_path):
    broker = ChildBroker(tmp_path)
    broker._children.clear()
    broker.event("turn/completed", turn={"id": "root-checkpoint"})
    broker.terminal_request("turn/start", {"threadId": broker.thread, "input": []})
    broker.event("turn/started", turn={"id": "unjoined"})
    broker.event(
        "item/completed",
        turnId="unjoined",
        item=broker.spawn_item(broker.child),
    )
    assert not broker._children[broker.child].spawn_joined
    assert broker.ready_participants() == []
    broker.native_reply({"turn": {"id": "unjoined"}})
    broker.drain_actions()
    assert broker._children[broker.child].spawn_joined
    assert len(broker.ready_participants()) == 1


def test_rotated_child_history_still_admits_latest_native_turn_only(tmp_path):
    broker = ChildBroker(tmp_path)
    claim = {"action": "read", "claim_id": "owned"}
    assert len(broker.ready_participants()) == 1
    for index in range(136):
        turn_id = f"child-turn-{index}"
        broker.child_start(turn_id)
        broker.child_event("turn/completed", turn={"id": turn_id, "status": "completed"})
    child = broker._children[broker.child]
    assert "child-turn-0" not in child.recent_completed
    assert len(child.recent_completed) == 128
    assert child.participant is not None

    broker.child_start("latest-live-turn")
    assert broker.child_callback("latest-live-turn", "fresh", claim)
    broker.child_event("turn/started", turn={"id": "child-turn-0"})
    assert not broker.child_callback("child-turn-0", "old", claim)
    broker.child_start("another-live-turn")
    broker.latest_child_turn["status"] = "completed"
    assert not broker.child_callback("another-live-turn", "completed", claim)
    assert [params["callId"] for params, _ in broker.child_invocations] == ["fresh"]
    latest_queries = [
        params
        for method, params in broker.calls
        if method == "thread/turns/list" and params["sortDirection"] == "desc"
    ]
    assert len(latest_queries) == 3
    assert all(
        query["limit"] == 1 and query["threadId"] == broker.child for query in latest_queries
    )


@pytest.fixture
def cold_child(tmp_path):
    broker = ChildBroker(tmp_path)
    [receipt] = broker.ready_participants()
    broker._children.clear()
    broker.calls.clear()
    broker.native.clear()
    broker._resume_id = broker.thread
    broker.child_status = "notLoaded"
    broker.latest_child_turn = {"id": "last-saved", "status": "completed"}
    broker.persisted_items.append(
        {
            "turnId": receipt["spawn_turn"],
            "item": broker.spawn_item(broker.child),
        }
    )
    return broker, receipt


def test_exact_cold_child_restores_receipt_without_user_input(cold_child):
    broker, receipt = cold_child
    assert broker.ready_participants() == []
    assert not broker.calls
    assert broker.ready_participants(prior=[receipt]) == [receipt]
    assert broker.calls == [
        (
            "thread/items/read",
            {
                "threadId": broker.thread,
                "turnId": receipt["spawn_turn"],
                "itemIds": [receipt["spawn_item"]],
            },
        ),
        ("thread/list", {"parentThreadId": broker.thread, "limit": 9}),
        ("thread/read", {"threadId": broker.child, "includeTurns": False}),
        (
            "thread/turns/list",
            {"threadId": broker.child, "limit": 1, "sortDirection": "asc", "itemsView": "full"},
        ),
        ("thread/turns/list", {"threadId": broker.child, "limit": 1, "sortDirection": "desc"}),
        ("thread/resume", {"threadId": broker.child, "excludeTurns": True}),
    ]
    assert [row["method"] for row in broker.native] == ["thread/resume"]
    claim = {"action": "read", "claim_id": "prior-claim"}
    assert not broker.child_callback("last-saved", "old", claim)
    broker.child_start("fresh-after-cold-resume")
    assert broker.child_callback("fresh-after-cold-resume", "new", claim)
    assert broker.child_invocations[0][1] == receipt


def test_cold_recovery_refuses_legacy_receipt_duplicate_or_fresh_root(cold_child):
    broker, receipt = cold_child
    legacy = {key: value for key, value in receipt.items() if key != "spawn_item"}
    assert broker.ready_participants(prior=[legacy]) == []
    assert broker.ready_participants(prior=[receipt, receipt]) == []
    other = receipt | {"child": str(uuid4())}
    assert broker.ready_participants(prior=[receipt, other]) == []
    broker._resume_id = None
    assert broker.ready_participants(prior=[receipt]) == []
    assert not broker._children and not broker.calls


@pytest.mark.parametrize(
    "change",
    [
        "item-id",
        "item-turn",
        "item-kind",
        "item-path",
        "item-child",
        "item-model",
        "related-role",
        "boot-id",
        "canceled-boot",
        "latest-active",
        "active-child",
    ],
)
def test_cold_recovery_holds_unmatched_or_active_native_evidence(cold_child, change):
    broker, receipt = cold_child
    entry = broker.persisted_items[0]
    item = entry["item"]
    if change == "item-id":
        item["id"] = "wrong"
    elif change == "item-turn":
        entry["turnId"] = "wrong"
    elif change == "item-kind":
        item["kind"] = "interacted"
    elif change == "item-path":
        item["agentPath"] = "/root/another"
    elif change == "item-child":
        item["agentThreadId"] = str(uuid4())
    elif change == "item-model":
        item["model"] = "wrong"
    elif change == "related-role":
        broker.child_role = "default"
    elif change == "boot-id":
        broker.boot["id"] = "replacement-ready"
    elif change == "canceled-boot":
        broker.boot["status"] = "interrupted"
    elif change == "latest-active":
        broker.latest_child_turn["status"] = "inProgress"
    elif change == "active-child":
        broker.child_status = "active"
    assert broker.ready_participants(prior=[receipt]) == []
    assert not any(method == "thread/resume" for method, _ in broker.calls)


def test_cold_prior_recovery_never_selects_live_replacement(cold_child):
    broker, receipt = cold_child
    other = str(uuid4())
    broker.spawn(other, slot_path="/root/other-slot")
    original = broker._request

    def unrelated_child(method, params=None, **kwargs):
        if method == "thread/list":
            return {"data": [broker.child_view() | {"id": other}]}
        return original(method, params, **kwargs)

    broker._request = unrelated_child
    assert broker.ready_participants(prior=[receipt]) == []
    assert all(method != "thread/resume" for method, _ in broker.calls)


def test_cold_recovery_refuses_duplicate_native_role_in_same_roster(cold_child):
    broker, receipt = cold_child
    original = broker._request

    def duplicate_role(method, params=None, **kwargs):
        if method == "thread/list":
            return {"data": [broker.child_view(), broker.child_view() | {"id": str(uuid4())}]}
        return original(method, params, **kwargs)

    broker._request = duplicate_role
    assert broker.ready_participants(prior=[receipt]) == []
    assert all(method != "thread/resume" for method, _ in broker.calls)


def test_resumed_root_keeps_native_thread_list_filters(tmp_path):
    broker = Broker(tmp_path)
    broker.enroll()
    descendants = {
        "ancestorThreadId": broker.thread,
        "archived": True,
        "sourceKinds": ["subAgentThreadSpawn"],
        "limit": 12,
    }
    broker.terminal_request("thread/list", descendants)
    assert broker.native[-1]["params"] == {**descendants, "cwd": str(tmp_path)}

    for included, expected in ((None, [broker.thread]), ([], []), ([str(uuid4())], [])):
        broker.terminal_request("thread/list", {"includedThreadIds": included, "archived": False})
        assert broker.native[-1]["params"] == {
            "cwd": str(tmp_path),
            "includedThreadIds": expected,
            "archived": False,
        }

    count = len(broker.native)
    broker.terminal_request("thread/list", {"cwd": str(tmp_path / "other")})
    assert len(broker.native) == count
    assert broker.front.messages[-1]["result"]["data"] == []


def test_start_uses_fixed_policy_and_waits_for_hook_before_terminal_ack(tmp_path):
    broker = Broker(tmp_path)
    broker.terminal_request(
        "thread/start",
        {
            "permissions": "danger-full-access",
            "approvalPolicy": "never",
            "dynamicTools": [{"name": "unexpected"}],
            "cwd": "/unrelated",
        },
    )
    request = broker.native[-1]
    assert request["id"] != "terminal-id"
    assert request["params"]["permissions"] == ":read-only"
    assert request["params"]["approvalPolicy"] == "on-request"
    assert request["params"]["dynamicTools"] == [TOOL]
    assert request["params"]["cwd"] == str(tmp_path)
    broker.native_reply(broker.start_result())
    assert not broker.front.messages
    broker.drain_actions()
    assert broker.committed == [broker.thread]
    assert broker.front.messages[-1]["id"] == "terminal-id"
    assert broker.front.messages[-1]["result"]["thread"]["id"] == broker.thread

    broker.terminal_request("thread/start", {"ephemeral": True, "threadSource": "thread_title"})
    assert broker.native == [request]
    assert "error" in broker.front.messages[-1]
    broker.turn_start("next-turn")
    assert broker.admitted_turn(broker.thread, "next-turn")


@pytest.mark.parametrize("response_first", [True, False])
def test_verified_turn_and_tool_both_require_distinct_live_native_evidence(
    tmp_path, response_first
):
    broker = Broker(tmp_path)
    broker.enroll()
    broker.turn_start("fresh-turn", response_first=response_first)
    assert broker.committed[-1] == (broker.thread, "fresh-turn", "terminal")
    broker.item("fresh-turn", "accepted", {"a": 1, "b": "fixed"})
    assert broker.callback("fresh-turn", "accepted", {"b": "fixed", "a": 1})
    assert not broker.callback("fresh-turn", "accepted", {"b": "fixed", "a": 1})
    broker.item("fresh-turn", "mismatch", {"effect": "fixed"})
    assert not broker.callback("fresh-turn", "mismatch", {"effect": "changed"})
    broker.item("fresh-turn", "duplicate", {}, duplicate=True)
    assert not broker.callback("fresh-turn", "duplicate", {})
    broker.event("turn/completed", turn={"id": "fresh-turn"})
    assert not broker.admitted_turn(broker.thread, "fresh-turn")
    assert not broker.callback("fresh-turn", "accepted", {"b": "fixed", "a": 1})
    assert broker.invoked == ["accepted"]


def test_native_turn_seen_before_controller_input_does_not_gain_authority(tmp_path, monkeypatch):
    monkeypatch.setattr("harness.managed_transport._PROOF_TIMEOUT", 0.01)
    broker = Broker(tmp_path)
    broker.enroll()
    broker.event("turn/started", turn={"id": "unrequested"})
    broker.turn_start("unrequested")
    assert broker.writer_for(broker.thread, "unrequested") is None
    broker.item("unrequested", "foreign", {})
    assert not broker.callback("unrequested", "foreign", {})


@pytest.fixture
def graph_boundary(tmp_path):
    broker = Broker(tmp_path)
    broker.enroll()
    boundary = "completed-terminal-turn"
    broker.turn_start(boundary)
    broker.event("turn/completed", turn={"id": boundary, "status": "completed"})
    assert broker.idle_after(broker.thread, boundary)
    params = {
        "threadId": broker.thread,
        "clientUserMessageId": "fixture-assignment",
        "input": [{"type": "text", "text": "graph assignment"}],
    }
    return broker, boundary, params


def test_local_eligibility_ends_before_dispatch(graph_boundary):
    broker, boundary, params = graph_boundary
    before = list(broker.native)
    assert broker.begin_idle_turn(boundary, params, eligible=lambda: False) is None
    assert broker.native == before
    assert broker.idle_after(broker.thread, boundary)


def test_pending_permission_defers_graph_before_native_submission(graph_boundary):
    broker, boundary, params = graph_boundary
    before = list(broker.native)
    broker.permission_pending = broker.family_permissions
    assert not broker.idle_after(broker.thread, boundary)
    with pytest.raises(GraphTurnBusy):
        broker.begin_idle_turn(boundary, params)
    assert broker.native == before
    broker.permission_pending = None
    request, _ = broker.begin_idle_turn(boundary, params)
    assert request.params["clientUserMessageId"] == params["clientUserMessageId"]
    assert len(broker.native) == len(before) + 1


def test_pending_terminal_start_fences_graph_and_other_starts(graph_boundary, monkeypatch):
    broker, boundary, params = graph_boundary
    turn_id = "competing-terminal-turn"
    broker.terminal_request(
        "turn/start", {"threadId": broker.thread, "input": [{"type": "text", "text": "human"}]}
    )
    request_count = len(broker.native)
    broker.native_reply({"turn": {"id": turn_id}})
    assert broker.front.messages[-1]["result"]["turn"]["id"] == turn_id
    assert broker.writer_for(broker.thread, turn_id) is None

    with pytest.raises(GraphTurnBusy):
        broker.start_graph_turn(boundary, params)
    with pytest.raises(ManagedRPCError):
        broker.request("turn/start", params, timeout=0.01)
    broker.terminal_request("turn/start", params, request_id="second-terminal-start")
    assert broker.front.messages[-1]["id"] == "second-terminal-start"
    assert "error" in broker.front.messages[-1]
    assert len(broker.native) == request_count

    broker.event("turn/started", turn={"id": turn_id})
    broker.drain_actions()
    assert broker.writer_for(broker.thread, turn_id) == "terminal"
    with pytest.raises(GraphTurnBusy):
        broker.start_graph_turn(boundary, params)
    assert len(broker.native) == request_count

    original_send = broker._send

    def acknowledge_steer(row):
        original_send(row)
        broker.native_reply({"turnId": turn_id})

    monkeypatch.setattr(broker, "_send", acknowledge_steer)
    steer = {**params, "expectedTurnId": turn_id}
    assert broker.request("turn/steer", steer, timeout=0.01) == {"turnId": turn_id}
    assert broker.native[-1]["method"] == "turn/steer"
    assert broker.native[-1]["params"] == steer
    assert broker.writer_for(broker.thread, turn_id) == "terminal"


def test_graph_reply_reusing_prior_turn_cannot_confirm_delivery(graph_boundary, monkeypatch):
    broker, boundary, params = graph_boundary
    request_count = len(broker.native)
    original_send = broker._send

    def reply_with_prior_turn(row):
        original_send(row)
        broker.native_reply({"turn": {"id": boundary}})

    monkeypatch.setattr(broker, "_send", reply_with_prior_turn)
    with pytest.raises(ManagedTransportError, match="distinct verified turn"):
        broker.start_graph_turn(boundary, params)
    broker.drain_actions()

    assert broker.native[request_count:] == [
        {"id": broker.native[-1]["id"], "method": "turn/start", "params": params}
    ]
    assert broker.writer_for(broker.thread, boundary) == "terminal"
    assert broker.committed == [broker.thread, (broker.thread, boundary, "terminal")]


@pytest.mark.parametrize("response_first", [True, False])
def test_graph_accepts_only_its_own_reply_joined_to_fresh_start(
    graph_boundary, monkeypatch, response_first
):
    broker, boundary, params = graph_boundary
    request_count = len(broker.native)
    emitted, awaiting_start = threading.Event(), threading.Event()
    original_send = broker._send
    original_wait = broker._state.wait

    def record_send(row):
        original_send(row)
        emitted.set()

    def record_wait(timeout=None):
        awaiting_start.set()
        return original_wait(timeout)

    monkeypatch.setattr(broker, "_send", record_send)
    monkeypatch.setattr(broker._state, "wait", record_wait)
    turn_id = "fresh-graph-turn"
    reply = {"turn": {"id": turn_id}}
    with ThreadPoolExecutor(max_workers=1) as executor:
        submitted = executor.submit(broker.start_graph_turn, boundary, params)
        assert emitted.wait(2)
        assert broker.native[request_count:] == [
            {"id": broker.native[-1]["id"], "method": "turn/start", "params": params}
        ]
        if response_first:
            broker.native_reply(reply)
            assert awaiting_start.wait(2)
        else:
            broker.event("turn/started", turn={"id": turn_id})
        assert not submitted.done()
        assert broker.writer_for(broker.thread, turn_id) is None
        if response_first:
            broker.event("turn/started", turn={"id": turn_id})
        else:
            broker.native_reply(reply)
        assert submitted.result(timeout=2) == reply

    broker.drain_actions()
    assert broker.writer_for(broker.thread, turn_id) == "controller"
    assert broker.committed[-1] == (broker.thread, turn_id, "controller")


def test_opted_in_usage_uses_receipt_order_even_when_callbacks_wait(tmp_path, monkeypatch):
    enabled = False
    wall = 20_000 * 86400 * 10**9
    now = 0
    reads = []
    observed = []

    def clock():
        reads.append(now)
        return now

    def on_event(row, stamp=None):
        if row["method"] in {"thread/tokenUsage/updated", "turn/completed"}:
            observed.append((row["method"], stamp))

    monkeypatch.setattr("harness.managed_transport.time.monotonic_ns", clock)
    monkeypatch.setattr("harness.managed_transport.time.time_ns", lambda: wall + now)
    broker = Broker(tmp_path, on_event=on_event, usage_enabled=lambda: enabled)
    broker.enroll()
    broker.turn_start("uncounted")
    broker.event("turn/completed", turn={"id": "uncounted", "status": "completed"})
    broker.drain_actions()
    assert broker.usage_turn_stamp(broker.thread, "uncounted") is None
    assert reads == []
    assert observed == [("turn/completed", None)]
    observed.clear()

    enabled = True
    now = 5
    broker.turn_start("joined")
    assert broker.usage_turn_stamp(broker.thread, "joined") == (5, wall + 5)
    now = 10
    broker.event("thread/tokenUsage/updated", turnId="joined", tokenUsage={"total": {}})
    now = 15
    broker.event("turn/completed", turn={"id": "joined", "status": "interrupted"})
    now = 20
    broker._finish_usage_clock(clean=True)
    now = 25
    broker.event("thread/tokenUsage/updated", turnId="joined", tokenUsage={"total": {}})
    broker._finish_usage_clock(clean=False)
    worker = threading.Thread(target=broker._work, daemon=True)
    worker.start()
    try:
        broker.finish_usage(lambda stamp: observed.append(("clean-end", stamp)))
    finally:
        broker._actions.put_nowait(None)
        worker.join(timeout=2)

    assert reads == [5, 10, 15, 20]
    assert observed == [
        ("thread/tokenUsage/updated", (10, wall + 10)),
        ("turn/completed", (15, wall + 15)),
        ("thread/tokenUsage/updated", False),
        ("clean-end", (20, wall + 20)),
    ]
    assert set(broker.front.messages[-1]) == {"method", "params"}


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("approvalPolicy", "terminal setting mismatch (approvalPolicy)"),
        ("private-field-name", "unrecognized terminal field"),
    ],
)
def test_first_local_refusal_records_only_its_bounded_reason(tmp_path, key, expected):
    issues = []
    broker = Broker(tmp_path, on_startup_issue=issues.append)
    broker.enroll()
    params = {"threadId": broker.thread, "input": [], key: "private-value"}
    broker.terminal_request("turn/start", params)
    broker.terminal_request("turn/start", params)
    broker.drain_actions()
    assert issues == [expected]
    assert [row["method"] for row in broker.native] == ["thread/start"]


def test_native_first_turn_refusal_records_only_its_code(tmp_path):
    issues = []
    broker = Broker(tmp_path, on_startup_issue=issues.append)
    broker.enroll()
    broker.terminal_request("turn/start", {"threadId": broker.thread, "input": []})
    broker._handle_server(
        {"id": broker.native[-1]["id"], "error": {"code": -32600, "message": "private error"}}
    )
    broker.drain_actions()
    assert issues == ["native refusal (-32600)"]


@pytest.mark.parametrize(
    ("provider", "selection", "accepted"),
    [
        ("openai", "standard", True),
        ("openai", None, True),
        ("openai", "daybreakBlue", False),
        ("openai", "daybreakRed", False),
        ("openai", "unknown", False),
        ("custom", "standard", False),
    ],
)
def test_managed_openai_turn_preserves_only_explicit_standard_selection(
    tmp_path, provider, selection, accepted
):
    broker = Broker(tmp_path)
    broker.terminal_request("thread/start", {})
    broker.native_reply(broker.start_result() | {"modelProvider": provider})
    broker.drain_actions()
    params = {"threadId": broker.thread, "input": [], "cyberAccessProgram": selection}
    broker.terminal_request("turn/start", params)
    if accepted:
        expected = params if selection else {"threadId": broker.thread, "input": []}
        assert broker.native[-1]["method"] == "turn/start"
        assert broker.native[-1]["params"] == expected
    else:
        assert [row["method"] for row in broker.native] == ["thread/start"]
        assert "error" in broker.front.messages[-1]


@pytest.mark.parametrize("entry", ["thread/start", "thread/resume"])
@pytest.mark.parametrize("summary", ["absent", None, "auto", "concise", "detailed", "none"])
def test_terminal_turn_preserves_native_reasoning_summary(tmp_path, entry, summary):
    broker = Broker(tmp_path)
    if entry == "thread/resume":
        broker._resume_id = broker.thread
    broker.terminal_request(entry, {"threadId": broker.thread} if entry == "thread/resume" else {})
    # The 0.173/0.174 native start and resume replies both omit the summary.
    broker.native_reply(broker.start_result() | {"modelProvider": "openai"})
    broker.drain_actions()
    payload = {"threadId": broker.thread, "input": [{"type": "text", "text": "fixture"}]}
    params = payload | {"approvalPolicy": "on-request", "turnTrigger": "user"}
    if summary != "absent":
        params["summary"] = summary
    broker.terminal_request("turn/start", params)
    assert [row["method"] for row in broker.native] == [entry, "turn/start"]
    expected = payload | ({"summary": summary} if summary not in (None, "absent") else {})
    assert broker.native[-1]["params"] == expected
    turn = "summary-turn"
    broker.native_reply({"turn": {"id": turn}})
    broker.event("turn/started", turn={"id": turn})
    broker.drain_actions()
    assert broker.writer_for(broker.thread, turn) == "terminal"
    assert broker.admitted_turn(broker.thread, turn)
    assert broker.root_settings(broker.thread) == ("fixture-model", "medium")


@pytest.mark.parametrize("summary", ["", "unrecognized", "AUTO", {}, [], ["auto"], True, 1])
def test_terminal_turn_refuses_invalid_reasoning_summary_without_native_submission(
    tmp_path, summary
):
    issues = []
    broker = Broker(tmp_path, on_startup_issue=issues.append)
    broker.enroll()
    broker.terminal_request(
        "turn/start", {"threadId": broker.thread, "input": [], "summary": summary}
    )
    broker.drain_actions()
    assert [row["method"] for row in broker.native] == ["thread/start"]
    assert "error" in broker.front.messages[-1]
    assert issues == ["terminal setting mismatch (summary)"]
    assert broker.root_settings(broker.thread) is None


@pytest.mark.parametrize(
    ("method", "override"),
    [
        ("turn/start", {"threadId": "different-thread"}),
        ("turn/start", {"approvalPolicy": "never"}),
        ("turn/start", {"sandboxPolicy": {"type": "dangerFullAccess"}}),
        ("turn/start", {"cyberAccessProgram": "daybreakBlue"}),
        ("turn/steer", {"expectedTurnId": "owned"}),
        ("turn/interrupt", {"turnId": "owned"}),
    ],
)
def test_reasoning_summary_cannot_extend_native_turn_admission(tmp_path, method, override):
    broker = Broker(tmp_path)
    broker.terminal_request("thread/start", {})
    broker.native_reply(broker.start_result() | {"modelProvider": "openai"})
    broker.drain_actions()
    broker.turn_start("owned")
    payload = {"threadId": broker.thread, "summary": "auto"}
    if method != "turn/interrupt":
        payload["input"] = []
    before = list(broker.native)
    broker.terminal_request(method, payload | override)
    assert broker.native == before
    assert "error" in broker.front.messages[-1]
    assert not broker.admitted_turn(broker.thread, "owned")


def test_changed_policy_refuses_input_and_invalidates_existing_grant(tmp_path):
    broker = Broker(tmp_path)
    broker.enroll()
    broker.turn_start("owned")
    params = {
        "threadId": broker.thread,
        "input": [],
        "turnTrigger": "user",
        "approvalPolicy": "on-request",
        "serviceTier": "default",
        "collaborationMode": {
            "mode": "default",
            "settings": {
                "model": "fixture-model",
                "reasoning_effort": "medium",
                "developer_instructions": None,
            },
        },
    }
    assert broker._turn_params("turn/start", params) == {
        "threadId": broker.thread,
        "input": [],
        "serviceTier": "default",
    }
    params["collaborationMode"]["settings"]["developer_instructions"] = "new instructions"
    before = list(broker.native)
    broker.terminal_request("turn/start", params)
    assert broker.native == before
    assert "error" in broker.front.messages[-1]
    assert not broker.admitted_turn(broker.thread, "owned")


def test_exact_resume_one_read_and_no_replacement_tool_registration(tmp_path):
    broker = Broker(tmp_path)
    broker._resume_id = broker.thread
    broker.terminal_request("thread/read", {"threadId": str(uuid4())})
    assert not broker.native
    broker.terminal_request("thread/read", {"threadId": broker.thread})
    assert broker.native[-1]["method"] == "thread/read"
    broker.native_reply({"thread": {"id": broker.thread}})
    broker.terminal_request("thread/resume", {"threadId": broker.thread, "excludeTurns": True})
    request = broker.native[-1]
    assert request["params"]["permissions"] == ":read-only"
    assert request["params"]["excludeTurns"] is True
    assert "dynamicTools" not in request["params"]
    broker.native_reply(broker.start_result())
    broker.drain_actions()
    assert broker.committed == [broker.thread]
    broker.turn_start("resumed-turn")
    broker.terminal_request("thread/resume", {"threadId": broker.thread})
    assert not broker.admitted_turn(broker.thread, "resumed-turn")
    assert "error" in broker.front.messages[-1]


@pytest.mark.parametrize("model", ["other-model", None])
def test_terminal_model_selection_follows_effective_native_settings(tmp_path, model):
    broker = Broker(tmp_path)
    broker.enroll()
    broker.turn_start("owned")
    selected = model or "fixture-model"
    mode = {"mode": "default", "settings": {"model": selected, "reasoning_effort": "high"}}
    params = {
        "threadId": broker.thread,
        "model": model,
        "effort": "high",
        "collaborationMode": mode,
        "serviceTier": "default",
        "approvalPolicy": None,
    }
    broker.terminal_request("thread/settings/update", params)
    assert broker.native[-1]["params"] == {
        "threadId": broker.thread,
        "effort": "high",
        "serviceTier": "default",
        **({"model": model} if model else {}),
    }
    broker.native_reply({})
    assert broker.root_settings(broker.thread) == ("fixture-model", "medium")
    base = broker.start_result()
    settings = {
        "cwd": base["cwd"],
        "approvalPolicy": base["approvalPolicy"],
        "activePermissionProfile": base["activePermissionProfile"],
        "sandboxPolicy": base["sandbox"],
        "model": selected,
        "effort": "high",
    }
    settings["serviceTier"] = "default"
    broker.event("thread/settings/updated", threadId=str(uuid4()), threadSettings=settings)
    assert broker.root_settings(broker.thread) == ("fixture-model", "medium")
    broker.event("thread/settings/updated", threadSettings=settings)
    assert broker.root_settings(broker.thread) == (selected, "high")
    assert broker.writer_for(broker.thread, "owned") == "terminal"
    assert broker._turn_params("turn/start", params | {"input": []}) == {
        "serviceTier": "default",
        "threadId": broker.thread,
        "input": [],
    }
    broker.event("thread/settings/updated", threadSettings=settings | {"modelProvider": "foreign"})
    assert broker.root_settings(broker.thread) is None
    assert not broker.admitted_turn(broker.thread, "owned")


def test_settings_command_can_only_change_permitted_root_pair(tmp_path):
    broker = Broker(tmp_path)
    broker.enroll()
    before = list(broker.native)
    for overrides in [
        {"threadId": str(uuid4())},
        {"model": ["bad"]},
        {"cwd": "/tmp"},
        {"effort": {}},
        {"serviceTier": "unrecognized"},
        {"modelProvider": "other"},
        {
            "collaborationMode": {
                "mode": "default",
                "settings": {
                    "model": "next",
                    "developer_instructions": "override",
                },
            }
        },
        {"collaborationMode": {"mode": "default", "settings": {"model": "different"}}},
    ]:
        broker.terminal_request(
            "thread/settings/update", {"threadId": broker.thread, "model": "next", **overrides}
        )
        assert "error" in broker.front.messages[-1]
    with pytest.raises(ManagedRPCError):
        broker.request("thread/settings/update", {"threadId": broker.thread, "model": "next"})
    assert broker.native == before


def workspace_start(tmp_path):
    policy = RootPermissions.for_generation(
        tmp_path, {"lineage": "engine", "epoch": 3}, {"managed_workspace_write": True}
    )
    broker = Broker(tmp_path, root_permissions=policy)
    reply = broker.start_result() | {
        "runtimeWorkspaceRoots": [str(tmp_path)],
        "activePermissionProfile": {"id": policy.name, "extends": ":read-only"},
        "sandbox": {
            "type": "workspaceWrite",
            "writableRoots": [],
            "networkAccess": False,
            "excludeSlashTmp": True,
            "excludeTmpdirEnvVar": True,
        },
    }
    return broker, reply


def test_writable_root_protects_nested_runtime_and_separate_git_metadata(tmp_path, monkeypatch):
    tree = tmp_path / "repo"
    tree.mkdir()
    nested = [tree / ".venv", tree / "saved-git", tree / "codex-state"]
    monkeypatch.setenv("CODEX_HOME", str(nested[2]))
    controls = runtime_controls(tree, nested[0] / "codex", nested[1])
    root = RootPermissions.for_generation(
        tree,
        {"lineage": "seat", "epoch": 1},
        {"managed_workspace_write": True},
        control_dirs=controls,
    )
    profile = root.start_params({})["config"]["permissions"][root.name]
    for directory in nested:
        assert profile["filesystem"][str(directory)] == "read"
    assert str(tmp_path / "external") not in profile["filesystem"]
    with pytest.raises(ValueError, match="runtime control"):
        runtime_controls(tree, tree / "codex", nested[1])


def test_writable_binding_matches_previous_pilot():
    tree = Path("/workspace")
    policy = RootPermissions.for_generation(
        tree,
        {"lineage": "editor", "epoch": 7},
        {"managed_workspace_write": True},
        control_dirs=(tree / ".venv",),
    )
    assert policy.binding()["workspace_scope_sha256"] == (
        "471020f28eb5146d8c5d3a9ff243354aaeebbb38c4d42c1bb468fe951a0b4737"
    )


def test_workspace_policy_is_fixed_for_start_resume_and_later_turns(tmp_path):
    for resume in (False, True):
        broker, reply = workspace_start(tmp_path)
        if resume:
            broker._resume_id = broker.thread
        method = "thread/resume" if resume else "thread/start"
        broker.terminal_request(
            method,
            {
                "threadId": broker.thread,
                "permissions": ":workspace",
                "runtimeWorkspaceRoots": ["/"],
            },
        )
        fixed = broker.native[-1]["params"]
        assert fixed["runtimeWorkspaceRoots"] == [str(tmp_path)]
        name = broker.root_permissions.name
        assert fixed["permissions"] == name
        assert fixed["config"]["default_permissions"] == name
        profile = fixed["config"]["permissions"][name]
        assert profile["extends"] == ":read-only"
        assert profile["filesystem"][str(tmp_path)] == "write"
        assert all(
            profile["filesystem"][str(tmp_path / path)] == "read"
            for path in (".git", ".codex", ".agents", ".harness")
        )
        broker.native_reply(reply)
        broker.drain_actions()
        broker.turn_start("original")
        assert broker.writer_for(broker.thread, "original") == "terminal"
        broker.event(
            "thread/settings/updated",
            threadSettings={
                "cwd": str(tmp_path),
                "approvalPolicy": "on-request",
                "model": "next",
                "effort": "high",
                "sandboxPolicy": reply["sandbox"],
                "activePermissionProfile": reply["activePermissionProfile"],
            },
        )
        assert broker.root_settings(broker.thread) == ("next", "high")
        broker.terminal_request(
            "turn/start",
            {
                "threadId": broker.thread,
                "input": [],
                "runtimeWorkspaceRoots": [str(tmp_path), str(tmp_path.parent)],
            },
        )
        assert "error" in broker.front.messages[-1]
        assert not broker.admitted_turn(broker.thread, "original")


@pytest.mark.parametrize(
    "field,change",
    [
        ("runtimeWorkspaceRoots", []),
        ("runtimeWorkspaceRoots", ["/"]),
        ("activePermissionProfile", {"id": ":workspace", "extends": None}),
        ("sandbox", {"excludeSlashTmp": False}),
        ("sandbox", {"excludeTmpdirEnvVar": False}),
        ("sandbox", {"writableRoots": ["/"]}),
        ("sandbox", {"networkAccess": True}),
    ],
)
def test_managed_workspace_refuses_wider_native_start(tmp_path, field, change):
    broker, reply = workspace_start(tmp_path)
    reply[field] = reply[field] | change if field == "sandbox" else change
    broker.terminal_request("thread/start", {})
    broker.native_reply(reply)
    broker.drain_actions()
    assert "error" in broker.front.messages[-1]
    assert not broker.committed


def test_settings_storage_failure_is_reported_before_frontend_delivery(tmp_path):
    def busy_ledger(row):
        raise ValueError("private ledger detail")

    broker = Broker(tmp_path, on_event=busy_ledger)
    broker.enroll()
    initial = broker.start_result()
    before = list(broker.front.messages)
    with pytest.raises(ManagedTransportError, match="settings could not be recorded"):
        broker.event(
            "thread/settings/updated",
            threadSettings={
                "cwd": initial["cwd"],
                "approvalPolicy": initial["approvalPolicy"],
                "sandboxPolicy": initial["sandbox"],
                "activePermissionProfile": initial["activePermissionProfile"],
                "model": "selected",
                "effort": "high",
            },
        )
    assert broker.front.messages == before


@pytest.mark.parametrize(
    "changed",
    [
        {"effort": None},
        {"activePermissionProfile": 42},
        {"cwd": "/"},
        {"approvalPolicy": "never"},
        {"sandboxPolicy": {"type": "workspaceWrite"}},
    ],
)
def test_incomplete_or_changed_native_settings_close_managed_authority(tmp_path, changed):
    broker = Broker(tmp_path)
    broker.enroll()
    broker.turn_start("owned")
    base = broker.start_result()
    observed = {
        "cwd": base["cwd"],
        "approvalPolicy": base["approvalPolicy"],
        "sandboxPolicy": base["sandbox"],
        "activePermissionProfile": base["activePermissionProfile"],
        "model": "next",
        "effort": "high",
    }
    broker.event("thread/settings/updated", threadSettings=observed | changed)
    assert broker.root_settings(broker.thread) is None
    assert not broker.admitted_turn(broker.thread, "owned")


def test_turn_steer_negative_is_typed_only_for_exact_native_rejection():
    stale = {"code": -32600, "message": "expected active turn id `old` but found `new`"}
    assert ManagedRPCError("turn/steer", stale, {"expectedTurnId": "old"}).stale_turn
    assert not ManagedRPCError("turn/steer", stale, {"expectedTurnId": "other"}).stale_turn
    assert not ManagedRPCError("turn/start", stale, {"expectedTurnId": "old"}).stale_turn
    assert "old" not in str(ManagedRPCError("turn/steer", stale, {"expectedTurnId": "old"}))


def test_wire_enrolled_socket_accepts_native_rpc_upgrade_and_masked_json():
    if not wire.supported():
        pytest.skip("peer PID enrollment is unavailable")
    left, right = socket.socketpair()
    with left, right:
        left.settimeout(1)
        right.settimeout(1)
        assert wire.peer_pid(left) == os.getpid()
        ws = wire.WebSocket(left)
        upgrade = (
            b"GET /rpc HTTP/1.1\r\nHost: localhost\r\nConnection: upgrade\r\n"
            b"Upgrade: websocket\r\nSec-WebSocket-Version: 13\r\n"
            b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n"
        )
        right.sendall(upgrade)
        ws.upgrade()
        assert right.recv(4096).startswith(b"HTTP/1.1 101")
        payload = json.dumps({"id": 1, "method": "initialize"}).encode()
        key = b"abcd"
        masked = bytes(value ^ key[index % 4] for index, value in enumerate(payload))
        right.sendall(bytes([0x81, 0x80 | len(masked)]) + key + masked)
        assert ws.receive() == {"id": 1, "method": "initialize"}


def test_incomplete_terminal_handshake_times_out_without_dispatch():
    left, right = socket.socketpair()
    with left, right:
        right.sendall(b"GET /rpc HTTP/1.1\r\n")
        with pytest.raises(TimeoutError):
            wire.WebSocket(left).upgrade(timeout=0.02)


def test_controller_turn_and_terminal_turn_use_separate_request_id_spaces(tmp_path):
    broker = Broker(tmp_path)
    broker.enroll()
    emitted = threading.Event()
    original_send = broker._send

    def record(row):
        original_send(row)
        emitted.set()

    broker._send = record
    result = []
    controller = threading.Thread(
        target=lambda: result.append(
            broker.request("turn/start", {"threadId": broker.thread, "input": []}, timeout=1)
        )
    )
    controller.start()
    assert emitted.wait(1)
    internal_id = broker.native[-1]["id"]
    # Frontend may reuse numeric IDs without modifying a controller request.
    broker.terminal_request("turn/start", {"threadId": broker.thread, "input": []}, internal_id)
    assert broker.front.messages[-1]["id"] == internal_id
    assert "error" in broker.front.messages[-1]
    broker.native_reply({"turn": {"id": "controller-turn"}})
    broker.event("turn/started", turn={"id": "controller-turn"})
    controller.join(1)
    broker.drain_actions()
    assert result == [{"turn": {"id": "controller-turn"}}]
    assert broker.writer_for(broker.thread, "controller-turn") == "controller"


def test_keyboard_interrupt_restores_only_owned_terminal_settings(monkeypatch):
    native = "harness.managed_transport"
    owner = 90
    other = 91
    foreground = [owner]
    restored = []
    monkeypatch.setattr(native + ".os.isatty", lambda _: True)
    monkeypatch.setattr(native + ".os.getpgrp", lambda: owner)
    monkeypatch.setattr(native + ".os.tcgetpgrp", lambda _: foreground[0])
    monkeypatch.setattr(native + ".termios.tcgetattr", lambda _: "original")
    monkeypatch.setattr(
        native + ".termios.tcsetattr", lambda fd, _, saved: restored.append((fd, saved))
    )
    with pytest.raises(KeyboardInterrupt), _foreground_terminal():
        raise KeyboardInterrupt
    assert restored == [(0, "original")]
    with _foreground_terminal():
        foreground[0] = other
    assert restored == [(0, "original")]


@pytest.mark.parametrize("clean", [True, False])
def test_frontend_eof_allows_normal_exit_and_bounds_orphan_cleanup(tmp_path, clean):
    class Process:
        def __init__(self, finishes_on_its_own=False):
            self.exit = None
            self.terminations = 0
            self.finishes_on_its_own = finishes_on_its_own
            self.waits = []

        def poll(self):
            return self.exit

        def wait(self, timeout):
            self.waits.append(timeout)
            if self.finishes_on_its_own:
                self.exit = 0
            if self.exit is None:
                raise subprocess.TimeoutExpired("fixture", timeout)
            return self.exit

        def terminate(self):
            self.terminations += 1
            self.exit = -15

    broker = ManagedTransport("/bin/codex", tmp_path)
    broker._server = Process()
    broker._tui = Process(finishes_on_its_own=clean)
    broker._frontend_disconnected()
    assert not broker._grants
    assert broker._tui.waits[0] <= 1
    assert broker._tui.terminations == (0 if clean else 1)
    assert broker._server.terminations == (0 if clean else 1)
    assert (broker._failure is None) == clean


def test_bound_name_targets_only_verified_thread_without_model_input(tmp_path, monkeypatch):
    broker = Broker(tmp_path)
    broker.enroll()
    sent = []
    saved_name = None

    def native(row):
        nonlocal saved_name
        sent.append((row["method"], row["params"]))
        if row["method"] == "thread/name/set":
            saved_name = row["params"]["name"]
            result = {}
        else:
            result = {"thread": {"id": broker.thread, "name": saved_name}}
        broker._reply_server(row["id"], {"result": result})

    monkeypatch.setattr(broker, "_send", native)
    assert not broker.name_bound_thread("foreign-thread", "engineer")
    assert sent == []
    assert broker.name_bound_thread(broker.thread, "engineer")
    assert sent == [
        ("thread/name/set", {"threadId": broker.thread, "name": "engineer"}),
        ("thread/read", {"threadId": broker.thread, "includeTurns": False}),
    ]
    broker._revoke()
    assert not broker.name_bound_thread(broker.thread, "replacement")
    assert saved_name == "engineer"


@pytest.mark.parametrize("before_reply", ["thread/name/set", "thread/read", None])
def test_first_writer_name_readback_allows_ordered_settings(tmp_path, monkeypatch, before_reply):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    dep = SimpleNamespace(id=str(uuid4()), directory=state)
    store.initialize(state, dep.id)
    spec = {"role": "engineer", "model": "fixture-model", "effort": "medium"}
    with store.connect(state, dep.id) as db:
        reservation = store.reserve_launch(
            db,
            "engine",
            expected_epoch=0,
            config_digest="config",
            role_revision="role",
            worktree=str(tmp_path),
            spec=spec,
        )
        store.launch_attempt(db, reservation)
    mailbox = managed.ManagedMailbox(
        dep, reservation, "engine", tmp_path, spec, "managed-mail:test"
    )
    broker = Broker(tmp_path, on_event=mailbox.event)
    broker.on_admitted = mailbox.admitted
    broker._on_started = mailbox.started
    mailbox.transport = broker
    names = []
    mailbox.on_writer = lambda binding: names.append(
        broker.name_bound_thread(binding["thread"], spec["role"])
    )
    broker.enroll()
    initial = broker.start_result()
    settings = {
        "cwd": initial["cwd"],
        "model": spec["model"],
        "effort": "high",
        "approvalPolicy": initial["approvalPolicy"],
        "activePermissionProfile": initial["activePermissionProfile"],
        "sandboxPolicy": initial["sandbox"],
    }
    replies = []
    saved = None

    def deliver(row):
        nonlocal saved
        method = row["method"]
        if method == before_reply:
            broker.event("thread/settings/updated", threadSettings=settings)
        if method == "thread/name/set":
            saved = row["params"]["name"]
            result = {}
        else:
            result = {"thread": {"id": broker.thread, "name": saved}}
        broker._handle_server({"id": row["id"], "result": result})
        if method == "thread/read" and before_reply is None:
            broker.event("thread/settings/updated", threadSettings=settings)

    with ThreadPoolExecutor(max_workers=1) as reader:

        def send(row):
            broker.native.append(row)
            if row["method"] in {"thread/name/set", "thread/read"}:
                replies.append(reader.submit(deliver, row))

        monkeypatch.setattr(broker, "_send", send)
        broker.turn_start("original")
        for reply in replies:
            reply.result()
    assert names == [True] and saved == spec["role"]
    assert broker.admitted_turn(broker.thread, "original")
    assert [r["method"] for r in broker.native] == [
        "thread/start",
        "turn/start",
        "thread/name/set",
        "thread/read",
    ]
    with store.connect(state, dep.id, readonly=True) as db:
        observed = db.execute("SELECT lineage,epoch,effort FROM observed_settings").fetchall()
        assert [tuple(row) for row in observed] == [
            (reservation["lineage"], reservation["epoch"], "high")
        ]


@pytest.mark.parametrize("tier", ["priority", "default", None])
@pytest.mark.parametrize("save_ok", [True, False])
@pytest.mark.parametrize("thread_ok", [True, False])
def test_terminal_thread_and_user_default_are_independent(tmp_path, tier, save_ok, thread_ok):
    config = tmp_path / "config.toml"
    broker = Broker(tmp_path, env={"CODEX_HOME": str(tmp_path)})
    receipts = []
    broker.on_preference = lambda kind, detail: receipts.append((kind, detail))
    broker.enroll()
    broker.terminal_request(
        "thread/settings/update", {"threadId": broker.thread, "serviceTier": tier}
    )
    if thread_ok:
        broker.native_reply({})
        reply = broker.start_result()
        broker.event(
            "thread/settings/updated",
            threadSettings={
                "cwd": str(tmp_path),
                "approvalPolicy": "on-request",
                "activePermissionProfile": reply["activePermissionProfile"],
                "sandboxPolicy": reply["sandbox"],
                "model": reply["model"],
                "effort": reply["reasoningEffort"],
                "serviceTier": tier,
            },
        )
    else:
        broker._handle_server({"id": broker.native[-1]["id"], "error": {"code": -32602}})
    assert ("serviceTier" in broker.tier_choice()) == thread_ok
    saved = "fast" if tier == "priority" else tier
    edit = {"mergeStrategy": "replace", "keyPath": "service_tier", "value": saved}
    broker.terminal_request("config/batchWrite", {"edits": [edit], "reloadUserConfig": True})
    assert broker.native[-1]["method"] == "config/batchWrite"
    if save_ok:
        config.write_text("service_tier = " + json.dumps(saved) + "\n" if saved else "")
        broker.native_reply({"status": "ok", "filePath": str(config), "version": "v2"})
        user = {"name": {"type": "user", "file": str(config)}, "version": "v2"}
        project = {
            "name": {"type": "project", "dotCodexFolder": str(tmp_path / ".codex")},
            "version": "p1",
        }
        broker._read_default_layers = lambda: {
            "config": {"service_tier": "default"},
            "origins": {"service_tier": project},
            "layers": [
                dict(project, config={"service_tier": "default"}),
                dict(user, config={"service_tier": saved} if saved else {}),
            ],
        }
        broker.drain_actions()
        assert receipts[-1][1]["effective_layers"] == {"service_tier": "project"}
        assert receipts[-1][1]["effective_default"] == {"service_tier": "default"}
        assert receipts[-1][1]["saved"] == {"service_tier": saved}
    else:
        broker._handle_server({"id": broker.native[-1]["id"], "error": {"code": -32602}})
        broker.drain_actions()
        assert receipts[-1][1]["state"] == "refused"
    assert receipts[-1][0] == "default" and receipts[-1][1]["scope"] == "user"
    before = list(broker.native)
    for body in (
        {"edits": [edit, dict(edit, keyPath="sandbox_mode")]},
        {"edits": [edit], "filePath": str(tmp_path / "project.toml")},
    ):
        broker.terminal_request("config/batchWrite", body)
        assert broker.native == before and "error" in broker.front.messages[-1]
    broker.turn_start("after-save")
    assert broker.admitted_turn(broker.thread, "after-save")


@pytest.mark.parametrize("reply_first", [False, True])
def test_narrow_permission_requires_original_scope_and_native_event(tmp_path, reply_first):
    broker, start = workspace_start(tmp_path)
    start["approvalsReviewer"] = "auto_review"
    receipts = []
    broker.on_preference = lambda kind, detail: receipts.append((kind, detail))
    broker.terminal_request("thread/start", {})
    broker.native_reply(start)
    broker.drain_actions()
    broker.narrow_attested = True
    broker.terminal_request("permissionProfile/list", {})
    broker.native_reply(
        {
            "data": [
                {"id": name, "allowed": True}
                for name in (
                    broker.narrow_policy.name,
                    broker.family_permissions.name,
                    ":danger-full-access",
                )
            ]
        }
    )
    assert [r["id"] for r in broker.front.messages[-1]["result"]["data"]] == [
        broker.narrow_policy.name,
        broker.family_permissions.name,
    ]
    params = {
        "threadId": broker.thread,
        "permissions": broker.narrow_policy.name,
        "approvalPolicy": None,
        "approvalsReviewer": None,
    }
    before = list(broker.native)
    for bad in (
        dict(params, threadId=str(uuid4())),
        dict(params, permissions=":danger-full-access"),
        dict(params, permissions=":read-only"),
        dict(params, approvalPolicy="never"),
        dict(params, approvalsReviewer="untrusted"),
    ):
        broker.terminal_request("thread/settings/update", bad)
        assert broker.native == before
    # A pending Fast update competes with a stock picker request, even after
    # the reply when its matching settings notification is still outstanding.
    broker.terminal_request(
        "thread/settings/update", {"threadId": broker.thread, "serviceTier": "priority"}
    )
    broker.native_reply({})
    sent = len(broker.native)
    broker.terminal_request("thread/settings/update", params)
    assert len(broker.native) == sent and broker.permission_pending is None and broker._grants
    assert receipts[-1][0] == "limitation" and receipts[-1][1]["state"] == "refused"
    broker.event(
        "thread/settings/updated",
        threadSettings={
            "cwd": str(tmp_path),
            "model": "fixture-model",
            "effort": "medium",
            "serviceTier": "priority",
            "approvalsReviewer": "auto_review",
            "approvalPolicy": "on-request",
            "activePermissionProfile": start["activePermissionProfile"],
            "sandboxPolicy": start["sandbox"],
        },
    )
    broker.terminal_request("thread/settings/update", params)
    select_id = broker.native[-1]["id"]
    if reply_first:
        broker.native_reply({})
    assert receipts[-1][1]["state"] == "pending"
    assert receipts[-1][1]["requested"] == ":read-only"
    assert broker.native[-1]["params"]["permissions"] == broker.narrow_policy.name
    assert broker.native[-1]["params"]["approvalsReviewer"] == "auto_review"
    assert set(broker.narrow_policy.narrow_declaration()["filesystem"].values()) == {"deny"}
    broker.terminal_request("turn/start", {"threadId": broker.thread, "input": []})
    assert broker.native[-1]["method"] == "thread/settings/update"
    broker.event(
        "thread/settings/updated",
        threadSettings={
            "cwd": str(tmp_path),
            "model": "fixture-model",
            "effort": "medium",
            "approvalsReviewer": "auto_review",
            "approvalPolicy": "on-request",
            "activePermissionProfile": {"id": broker.narrow_policy.name, "extends": ":read-only"},
            "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
        },
    )
    if not reply_first:
        assert receipts[-1][1]["state"] == "pending"
        broker._handle_server({"id": select_id, "result": {}})
    assert receipts[-1][1]["state"] == "verified"
    assert (
        broker.root_permissions == broker.narrow_policy
        and broker.family_permissions.name != ":read-only"
    )
    assert broker._turn_params("turn/start", params | {"input": []}) == {
        "threadId": broker.thread,
        "input": [],
    }
    broker.turn_start("after-reduction")
    assert broker.admitted_turn(broker.thread, "after-reduction")
    broker.event("turn/completed", turn={"id": "after-reduction", "status": "completed"})
    broker.terminal_request(
        "thread/settings/update", dict(params, permissions=broker.family_permissions.name)
    )
    assert receipts[-1][1]["state"] == "pending" and receipts[-1][1]["effective"] == ":read-only"
    assert broker.permission_pending == broker.family_permissions


@pytest.mark.parametrize("wrong", ["thread", "grant", "historical_model"])
def test_substitution_rejects_unverified_original_before_settings_write(tmp_path, wrong):
    broker = Broker(tmp_path)
    broker.receiving_settings = ("fixture-model", "medium")
    broker._resume_id = broker.thread
    raw = broker.start_result() | {"serviceTier": None}
    if wrong == "thread":
        raw["thread"]["id"] = str(uuid4())
    elif wrong == "grant":
        raw["sandbox"]["networkAccess"] = True
    else:
        raw["model"] = "unverified"
    with pytest.raises(ManagedTransportError):
        broker._restore_terminal_choice(
            raw, broker._start_params | {"model": "substitute", "serviceTier": "priority"}
        )
    assert not broker.native and not broker._started


def test_default_override_metadata_distinguishes_absent_and_explicit_reset(tmp_path):
    from harness import terminal_settings

    path = tmp_path / "config.toml"
    path.write_text('service_tier="fast"')
    result = {
        "filePath": str(path),
        "status": "okOverridden",
        "overriddenMetadata": {"overridingLayer": {"name": {"type": "project"}}},
    }

    def read():
        return terminal_settings.default_receipt(path, {"result": result}, {"service_tier": "fast"})

    assert "effective_default" not in read()
    assert read()["overriding_layer"] == "project"
    result["overriddenMetadata"]["effectiveValue"] = None
    assert read()["effective_default"] == {"service_tier": None}


@pytest.mark.parametrize(
    "fault",
    ["different user version", "different source version", "different value", "missing origin"],
)
def test_unmatched_layer_read_keeps_saved_default_without_inferred_winner(tmp_path, fault):
    from harness import terminal_settings

    path = tmp_path / "config.toml"
    receipt = {"state": "ok", "version": "u1", "saved": {"service_tier": "fast"}}
    origin = {"name": {"type": "project"}, "version": "p1"}
    layer = {**origin, "config": {"service_tier": "default"}}
    user = {
        "name": {"type": "user", "file": str(path)},
        "version": "u1",
        "config": receipt["saved"],
    }
    read = {
        "config": layer["config"].copy(),
        "origins": {"service_tier": origin},
        "layers": [layer, user],
    }
    if fault == "different user version":
        user["version"] = "u2"
    elif fault == "different source version":
        layer["version"] = "p2"
    elif fault == "different value":
        read["config"]["service_tier"] = "fast"
    else:
        read["origins"].clear()
    terminal_settings.observe_default(receipt, read, path)
    assert receipt == {"state": "ok", "version": "u1", "saved": {"service_tier": "fast"}}


@pytest.mark.parametrize(
    "fault",
    [
        "ok",
        "busy",
        "other",
        "missing",
        "permission",
        "race",
        "input",
        "stale",
        "delay",
        "delay-only",
        "duration",
        "interrupted",
        "clock",
        "order",
        "early",
        "extra",
        "twice",
        "progress",
        "wrong-turn",
        "wrong-item",
        "wrong-boot",
        "wrong-child",
        "second-boot",
        "duplicate",
        "mixed",
        "stale-ack",
        "unobserved",
        "wrong-role",
        "changed-snapshot",
        "uncertain",
    ],
)
def test_graph_boundary_on_only_the_initial_ready(tmp_path, monkeypatch, fault):
    from harness import hybrid, wake

    prior = str(uuid4())
    b = ChildBroker(tmp_path, prior)
    valid = fault in {"ok", "delay", "delay-only"}
    b.wake_options = {wake.OVERRIDE: True}
    b._scope["modelProvider"] = "fixture"
    b.boot["id"] = str(uuid4())
    b.boot.update(itemsView="full", rootTurnId=prior)
    delay = dict(type="sleep", id="one", durationMs=1000, startedAtMs=2000, completedAtMs=3001)
    if fault != "ok":
        reply = b.boot["items"][0]
        reply.update(phase="final_answer", startedAtMs=3100)
        b.boot.update(items=[dict(type="reasoning"), delay, reply])
        if fault == "delay-only":
            b.boot["items"].pop(0)
        if fault == "duration":
            delay["durationMs"] = 999
        if fault == "interrupted":
            delay["completedAtMs"] = 2700
        if fault == "clock":
            del delay["startedAtMs"]
        if fault == "order":
            b.boot["items"].reverse()
        if fault == "early":
            reply["startedAtMs"] = 2800
        if fault in ("extra", "twice", "mixed"):
            kind = {"extra": "commandExecution", "twice": "sleep", "mixed": "userMessage"}[fault]
            b.boot["items"].insert(1, {**delay, "id": "two", "type": kind})
        if fault == "progress":
            reply["phase"] = "commentary"
        if fault == "wrong-boot":
            b.boot["rootTurnId"] = str(uuid4())
    b.event("turn/completed", turn={"id": prior, "status": "completed"})
    assert not b.idle_after(b.thread, prior)
    b.event("turn/started", turn={"id": "ready", "rootTurnId": prior})
    end = dict(
        id="ready",
        itemsView="full",
        rootTurnId=prior,
        status="completed",
        items=[dict(type="userMessage" if fault == "input" else "agentMessage", text="Received")],
    )
    b.event("turn/completed", turn=end)
    if fault == "busy":
        b.child_status = "active"
    if fault == "other":
        b.boot["items"][-1]["text"] = "Other work"
    if fault == "stale":
        b.child_parent = str(uuid4())
    if fault == "permission":
        b.permission_pending = b.family_permissions
    if fault == "unobserved":
        monkeypatch.setattr(b, "wake_observed", lambda *args: False)
    if fault == "wrong-role":
        b.child_role = "other"
    if fault == "changed-snapshot":
        b.profile.write_text("changed")
    records = []
    signals = []
    monkeypatch.setattr(wake, "owns", lambda t: True)
    monkeypatch.setattr(hybrid, "record", lambda box, mode: records.append(mode))
    old = b._request

    def rpc(method, params):
        if method == "experimentalFeature/list":
            return {
                "data": [
                    dict(name=k, enabled=(k != wake.FLAG or params["threadId"] == b.thread))
                    for k in (wake.FLAG, "multi_agent_v2", "multi_agent_v2_dynamic_tools")
                ]
            }
        if method == "thread/loaded/list":
            return {"data": [b.thread, b.child]}
        if method == "thread/items/read":
            assert params == {"threadId": b.child, "turnId": b.boot["id"], "itemIds": ["one"]}
            return {
                "data": [
                    dict(
                        turnId="other" if fault == "wrong-turn" else b.boot["id"],
                        item={**delay, "id": "different"} if fault == "wrong-item" else delay,
                        outputDeferred=fault == "uncertain",
                    )
                ]
            }
        if method == "thread/turns/list":
            if params["threadId"] == b.child:
                return {"data": [b.boot] * (2 if fault == "second-boot" else 1)}
            if fault == "race":
                b.event("turn/started", turn={"id": "operator"})
            item = dict(
                id="subagent-completed-" + b.boot["id"],
                agentThreadId=prior if fault == "wrong-child" else b.child,
                kind="completed",
                type="subAgentActivity",
                agentPath="/root/reviewer",
            )
            return {
                "data": [
                    {**end, "id": "different"} if fault == "stale-ack" else end,
                    dict(
                        id=prior,
                        itemsView="full",
                        status="completed",
                        items=[]
                        if fault == "missing"
                        else [item] * (2 if fault == "duplicate" else 1),
                    ),
                ]
            }
        return old(method, params)

    monkeypatch.setattr(b, "_request", rpc)
    box = SimpleNamespace(
        transport=b,
        thread=b.thread,
        root=object(),
        previous=None,
        usage=None,
        connection_receipt=None,
        active_turn=None,
        boundary=prior,
        job_returns=None,
        graph=SimpleNamespace(finished_turn=signals.append),
        spec={
            "wait_policy": "auto",
            "managed_wait_reviewer": ROLE,
            "slots": {"reviewer": {"model": "luna", "effort": "medium"}},
        },
    )
    row = dict(method="turn/completed", params=dict(threadId=b.thread, turn=end))
    assert not b.idle_after(b.thread, "ready")
    managed.ManagedMailbox.event(box, row)
    managed.ManagedMailbox.event(box, row)
    assert not b.writer_for(b.thread, "ready") and not b.admitted_turn(b.thread, "ready")
    assert b.idle_after(b.thread, "ready") == valid
    assert len(signals) == len(records) == int(valid)
    assert (b.wake_proof is not None) == bool(records)
    if valid:
        params = dict(threadId=b.thread, input=[dict(type="text", text="authorized")])
        request, _ = b.begin_idle_turn("ready", params)
        b.event("turn/started", turn={"id": "work"})
        b.native_reply({"turn": {"id": "work"}})
        b.drain_actions()
        assert request.joined_turn == "work"
        assert b.committed[-1] == (b.thread, "work", "controller")
        assert not b.idle_after(b.thread, "ready")
