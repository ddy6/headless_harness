import json
import os
import socket
import subprocess
import threading
from uuid import uuid4

import pytest

from harness import managed_wire as wire
from harness.managed_transport import ManagedRPCError, ManagedTransport, _foreground_terminal

TOOL = {"name": "fixture_mailbox", "inputSchema": {"type": "object"}}


class Terminal:
    def __init__(self):
        self.messages = []

    def send(self, message):
        self.messages.append(message)


class Broker(ManagedTransport):
    def __init__(self, worktree):
        self.native = []
        self.committed = []
        self.invoked = []
        super().__init__("/bin/codex", worktree, on_admitted=self.admit, on_tool=self.tool)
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
    assert broker._turn_params("turn/start", params) == {"threadId": broker.thread, "input": []}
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
