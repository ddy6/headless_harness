"""Broker one foreground Codex TUI over a launcher-owned app-server stdio pipe."""

import copy
import hashlib
import json
import os
import queue
import re
import select
import socket
import subprocess
import tempfile
import termios
import threading
import time
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

from . import managed_wire as wire

_RPC_TIMEOUT = 8
_PROOF_TIMEOUT = 2
_FRONT_CONNECT_TIMEOUT = 30
_FRONT_EXIT_GRACE = 1
_POLICY = ":read-only"
_APPROVAL = "on-request"
_SERVER_FEATURES = {"multi_agent_v2", "multi_agent_v2_dynamic_tools"}
_GLOBAL_READS = {
    "account/bedrock/checkGovCloudRequirements",
    "account/read",
    "account/rateLimits/read",
    "app/list",
    "apps/list",
    "collaborationMode/list",
    "config/read",
    "configRequirements/read",
    "experimentalFeature/list",
    "hooks/list",
    "mcpServerStatus/list",
    "model/list",
    "modelProviderCapabilities/read",
    "plugin/list",
    "plugin/installed",
    "skills/list",
}
_THREAD_READS = {
    "thread/backgroundTerminals/list",
    "thread/goal/get",
    "thread/items/list",
    "thread/read",
    "thread/turns/list",
    "thread/turns/items/list",
    "thread/tokenUsage/read",
}
_TERMINAL_THREAD_METADATA = {"thread/name/set", "thread/readState/update"}
_TURN_INPUT = {
    "input",
    "threadId",
    "clientUserMessageId",
    "additionalContext",
    "responsesapiClientMetadata",
    "responsesapiClientMetadataPatch",
}
_DEFAULT_TURN_FIELDS = {
    "disabledPluginIds",
    "environments",
    "multiAgentMode",
    "personality",
    "runtimeWorkspaceRoots",
    "serviceTier",
    "serviceTierForTurn",
    "summary",
}
_POLICY_METHODS = {
    "thread/resume",
    "thread/fork",
    "thread/rollback",
    "thread/unsubscribe",
    "config/value/write",
    "config/batchWrite",
    "account/logout",
}


class ManagedTransportError(RuntimeError):
    """A transport outcome could not be established."""


class ManagedRPCError(ManagedTransportError):
    """A matched negative response from the native process or local precheck."""

    def __init__(self, method, error, params=None):
        raw_code = error.get("code")
        self.code = raw_code if type(raw_code) is int else None
        expected = (params or {}).get("expectedTurnId")
        message = error.get("message")
        self.stale_turn = (
            method == "turn/steer"
            and self.code == -32600
            and isinstance(expected, str)
            and isinstance(message, str)
            and (
                message == "no active turn to steer"
                or re.fullmatch(
                    rf"expected active turn id `{re.escape(expected)}` but found `[^`]+`", message
                )
                is not None
            )
        )
        super().__init__("Managed Codex rejected the request")


def _identifier(value):
    return isinstance(value, str) and 0 < len(value) <= 256


def _request_id(value):
    return type(value) is int or _identifier(value)


def _thread_uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def _tool_identity(item):
    args = json.dumps(item.get("arguments"), sort_keys=True, separators=(",", ":"))
    return item.get("namespace"), item.get("tool"), hashlib.sha256(args.encode()).digest()


def _stop_process(process):
    if process is None:
        return
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)


@contextmanager
def _foreground_terminal():
    original = None
    try:
        if os.isatty(0) and os.tcgetpgrp(0) == os.getpgrp():
            original = termios.tcgetattr(0)
    except (OSError, termios.error):
        pass
    try:
        yield
    finally:
        if original is not None:
            try:
                if os.tcgetpgrp(0) == os.getpgrp():
                    termios.tcsetattr(0, termios.TCSANOW, original)
            except (OSError, termios.error):
                pass


@dataclass
class _Request:
    method: str
    params: dict
    writer: str
    frontend_id: int | str | None = None
    front: wire.WebSocket | None = None
    sequence: int = 0
    reply: dict | None = None
    ready: threading.Event = field(default_factory=threading.Event)


@dataclass
class _Turn:
    sequence: int
    writer: str | None = None
    admitted: bool = False
    completed: bool = False
    calls: dict = field(default_factory=dict)
    seen_calls: set = field(default_factory=set)


class ManagedTransport:
    """Own an expiring app-server and single kernel-enrolled frontend.

    Hooks run off the native read loop and may make controller requests. A UI
    failure closes this transport; its provisional enrollment cannot reconnect.
    """

    def __init__(
        self,
        codex,
        worktree,
        *,
        on_tool=None,
        on_event=None,
        on_admitted=None,
        env: Mapping[str, str] | None = None,
        settings=(),
    ):
        if not Path(codex).is_absolute() or not Path(worktree).is_absolute():
            raise ValueError("Managed Codex executable and worktree must be absolute")
        if set(settings) - _SERVER_FEATURES:
            raise ValueError("Unknown managed Codex feature")
        self.codex, self.worktree = str(codex), Path(worktree).resolve(strict=True)
        self.env = None if env is None else dict(env)
        self.settings = tuple(dict.fromkeys(settings))
        self.on_tool, self.on_event, self.on_admitted = on_tool, on_event, on_admitted
        self.lifetime = object()
        self._state = threading.Condition()
        self._write_lock = threading.Lock()
        self._actions = queue.Queue(maxsize=256)
        self._closing = threading.Event()
        self._failure = None
        self._server = self._tui = self._socket = self._listener = None
        self._reader = self._worker = self._frontend = None
        self._front = None
        self._initialize = None
        self._grants = True
        self._launch_used = False
        self._thread = None
        self._scope = {}
        self._start_params = {}
        self._resume_id = None
        self._approved_tools = set()
        self._on_started = None
        self._starting = False
        self._started = False
        self._next_id = self._sequence = 0
        self._requests = {}
        self._server_requests = {}
        self._turns = {}
        self._active_turn = None
        self._turn_opening = None
        self._turn_responses = {}

    def __enter__(self):
        if self._server is not None or self._closing.is_set() or not wire.supported():
            raise ManagedTransportError("Managed Codex is unavailable for this transport")
        args = [self.codex, "app-server", "--strict-config", "--listen", "stdio://"]
        for setting in self.settings:
            args.extend(("--enable", setting))
        try:
            self._server = subprocess.Popen(
                args,
                cwd=self.worktree,
                env=self.env,
                start_new_session=True,
                bufsize=0,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            os.set_blocking(self._server.stdin.fileno(), False)
            self._worker = self._daemon(self._work)
            self._reader = self._daemon(self._read_server)
            self._initialize = self._request(
                "initialize",
                {
                    "clientInfo": {"name": "harness-managed", "version": "1"},
                    "capabilities": {"experimentalApi": True},
                },
            )
            self._send({"method": "initialized"})
            return self
        except (OSError, ManagedTransportError):
            self.close()
            raise ManagedTransportError("Could not start managed Codex") from None

    def __exit__(self, *exc):
        self.close()

    @staticmethod
    def _daemon(handler, *args):
        thread = threading.Thread(target=handler, args=args, daemon=True)
        thread.start()
        return thread

    def _revoke(self):
        with self._state:
            self._grants = False
            self._state.notify_all()

    def _fail(self, message):
        with self._state:
            first = self._failure is None
            if first:
                self._failure = message
            self._grants = False
            for request in self._requests.values():
                request.ready.set()
            self._state.notify_all()
        if first:
            _stop_process(self._tui)
            _stop_process(self._server)

    def close(self):
        if self._closing.is_set():
            return
        self._closing.set()
        self._fail("Managed Codex is closed")
        try:
            self._actions.put_nowait(None)
        except queue.Full:
            pass
        self._close_front()
        if self._listener is not None:
            self._listener.close()
        _stop_process(self._tui)
        _stop_process(self._server)
        for thread in (self._frontend, self._reader, self._worker):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=2)
        if self._server is not None:
            self._server.stdin.close()
            self._server.stdout.close()

    def _check(self):
        if self._failure is not None:
            raise ManagedTransportError(self._failure)
        if self._server is None:
            raise ManagedTransportError("Managed Codex is not started")

    def _send(self, message):
        self._check()
        try:
            pending = memoryview(wire.encode(message) + b"\n")
            deadline = time.monotonic() + _RPC_TIMEOUT
            with self._write_lock:
                while pending:
                    remain = max(0, deadline - time.monotonic())
                    fd = self._server.stdin.fileno()
                    if not select.select([], [fd], [], remain)[1]:
                        raise TimeoutError
                    try:
                        pending = pending[os.write(fd, pending) :]
                    except BlockingIOError:
                        continue
        except (OSError, wire.WireError, ValueError):
            self._fail("Managed Codex native write failed")
            raise ManagedTransportError(self._failure) from None

    def _submit(self, request):
        with self._state:
            self._check()
            if len(self._requests) >= 128:
                raise ManagedTransportError("Managed Codex has too many in-flight requests")
            if request.method in {"turn/start", "turn/steer"} and (
                not self._grants or request.params.get("threadId") != self._thread
            ):
                raise ManagedRPCError(request.method, {"code": -32000})
            if request.method == "turn/start":
                if self._turn_opening is not None:
                    raise ManagedRPCError(request.method, {"code": -32000})
                self._turn_opening = request
            self._next_id += 1
            request_id = self._next_id
            request.sequence = self._sequence
            self._requests[request_id] = request
            try:
                self._send({"id": request_id, "method": request.method, "params": request.params})
            except ManagedTransportError:
                self._requests.pop(request_id, None)
                raise
        return request_id

    def request(self, method, params=None, *, timeout=_RPC_TIMEOUT):
        """Submit scoped controller input or inspect the enrolled native thread."""
        params = params or {}
        if method in {"turn/start", "turn/steer", "turn/interrupt"}:
            params = self._turn_params(method, params)
        elif (
            method not in _THREAD_READS
            or self._thread is None
            or params.get("threadId") != self._thread
        ):
            raise ManagedRPCError(method, {"code": -32000})
        return self._request(method, params, timeout=timeout)

    def _request(self, method, params=None, *, timeout=_RPC_TIMEOUT):
        request = _Request(method, dict(params or {}), "controller")
        request_id = self._submit(request)
        if not request.ready.wait(timeout):
            with self._state:
                self._requests.pop(request_id, None)
            self._fail("Managed Codex did not acknowledge the request")
            self._check()
        response = request.reply
        if response is None:
            self._check()
            raise ManagedTransportError("Managed Codex reply is unavailable")
        if "result" not in response:
            raise ManagedRPCError(method, response["error"], request.params)
        return response["result"]

    def _fixed_start(self, start_params):
        fixed = copy.deepcopy(dict(start_params))
        if (
            "sandbox" in fixed
            or fixed.get("permissions", _POLICY) != _POLICY
            or fixed.get("approvalPolicy", _APPROVAL) != _APPROVAL
            or fixed.get("ephemeral", False) is not False
            or Path(fixed.get("cwd", self.worktree)).resolve() != self.worktree
            or not _identifier(fixed.get("model"))
        ):
            raise ValueError("Managed Codex requires an exact read-only on-request worktree")
        fixed.update(
            cwd=str(self.worktree), permissions=_POLICY, approvalPolicy=_APPROVAL, ephemeral=False
        )
        return fixed

    def _accept_start(self, reply, fixed, *, resumed=False):
        thread = reply.get("thread", {})
        profile = reply.get("activePermissionProfile")
        sandbox = reply.get("sandbox")
        if not (
            _thread_uuid(thread.get("id"))
            and Path(thread.get("cwd", "")).resolve() == self.worktree
            and Path(reply.get("cwd", "")).resolve() == self.worktree
            and isinstance(profile, dict)
            and profile.get("id") == _POLICY
            and isinstance(sandbox, dict)
            and sandbox.get("type") == "readOnly"
            and reply.get("approvalPolicy") == _APPROVAL
            and reply.get("model") == fixed.get("model")
            and (not thread.get("turns") if not resumed else thread["id"] == self._resume_id)
            and (
                fixed.get("config", {}).get("model_reasoning_effort") is None
                or fixed["config"]["model_reasoning_effort"] == reply.get("reasoningEffort")
            )
        ):
            raise ManagedTransportError("Managed Codex start did not verify the effective scope")
        with self._state:
            self._thread = thread["id"]
            self._scope = {
                key: reply.get(key)
                for key in _DEFAULT_TURN_FIELDS
                | {
                    "approvalsReviewer",
                    "sandbox",
                    "model",
                    "reasoningEffort",
                }
            }

    def run_new_tui(self, *, argv, start_params, on_started, resume_thread_id=None):
        """Run normal foreground argv with one validated fresh start or exact resume."""
        if self._launch_used or self._started or not callable(on_started):
            raise ManagedTransportError("Managed Codex cannot attach another terminal")
        if (
            not argv
            or argv[0] != self.codex
            or "--remote" in argv
            or (resume_thread_id is None and "--" not in argv)
        ):
            raise ValueError("Managed Codex requires normal foreground startup argv")
        if resume_thread_id is not None and (
            not _thread_uuid(resume_thread_id) or argv[1:2] != ["resume"]
        ):
            raise ValueError("Managed resume requires the native resume command and exact thread")
        self._launch_used = True
        self._resume_id = resume_thread_id
        self._start_params, self._on_started = self._fixed_start(start_params), on_started
        self._approved_tools = {
            (tool.get("namespace"), tool["name"])
            for tool in self._start_params.get("dynamicTools", [])
        }
        self._check()
        remote_at = argv.index("--") if resume_thread_id is None else 2
        options_end = argv.index("--") if "--" in argv else len(argv)
        strict = [] if "--strict-config" in argv[:options_end] else ["--strict-config"]
        with _foreground_terminal():
            return self._run_tui(argv, remote_at, strict)

    def _run_tui(self, argv, remote_at, strict):
        try:
            with tempfile.TemporaryDirectory(prefix="harness-ui-", dir="/tmp") as scratch:
                endpoint = Path(scratch) / "tui.sock"
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                    self._listener = listener
                    listener.bind(str(endpoint))
                    endpoint.chmod(0o600)
                    listener.listen(8)
                    listener.settimeout(0.2)
                    args = [
                        *argv[:remote_at],
                        *strict,
                        "--remote",
                        f"unix://{endpoint}",
                        *argv[remote_at:],
                    ]
                    with self._state:
                        self._tui = subprocess.Popen(args, cwd=self.worktree, env=self.env)
                        self._frontend = self._daemon(self._serve_front, listener, endpoint)
                    self._tui.wait()
                    self._check()
                    if not self._started:
                        raise ManagedTransportError("Managed Codex did not enroll a native thread")
                    return self._tui.returncode
        except OSError:
            raise ManagedTransportError("Could not run managed Codex terminal") from None
        finally:
            self._revoke()
            self._close_front()
            _stop_process(self._tui)

    def _close_front(self):
        if self._socket is not None:
            try:
                self._socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self._socket.close()

    def _serve_front(self, listener, endpoint):
        deadline = time.monotonic() + _FRONT_CONNECT_TIMEOUT
        try:
            while not self._closing.is_set() and self._tui.poll() is None:
                if time.monotonic() >= deadline:
                    self._fail("Managed Codex terminal did not open its enrolled connection")
                    return
                try:
                    peer, _ = listener.accept()
                except TimeoutError:
                    continue
                with peer:
                    try:
                        same_pid = wire.peer_pid(peer) == self._tui.pid
                    except (OSError, wire.WireError):
                        same_pid = False
                    if not same_pid:
                        continue
                    listener.close()
                    endpoint.unlink()
                    self._socket = peer
                    peer.settimeout(_RPC_TIMEOUT)
                    front = wire.WebSocket(peer)
                    front.upgrade(timeout=_RPC_TIMEOUT)
                    peer.settimeout(None)
                    while not self._closing.is_set():
                        self._handle_front(front, front.receive())
                    return
        except (EOFError, ConnectionResetError, BrokenPipeError):
            self._frontend_disconnected()
        except (OSError, wire.WireError, ManagedTransportError):
            if not self._closing.is_set() and self._tui.poll() is None:
                self._fail("Managed Codex terminal connection failed")
        finally:
            self._revoke()

    def _frontend_disconnected(self):
        self._revoke()
        if not self._closing.is_set() and self._tui.poll() is None:
            try:
                self._tui.wait(timeout=_FRONT_EXIT_GRACE)
            except subprocess.TimeoutExpired:
                self._fail("Managed Codex terminal disconnected unexpectedly")

    @staticmethod
    def _refuse(front, request_id):
        front.send(
            {
                "id": request_id,
                "error": {
                    "code": -32000,
                    "message": "Operation unavailable in this managed Codex terminal",
                },
            }
        )

    def _handle_front(self, front, message):
        request_id, method = message.get("id"), message.get("method")
        params = message.get("params", {})
        if not isinstance(params, dict):
            raise wire.WireError("invalid terminal request")
        if method == "initialize" and _request_id(request_id) and self._front is None:
            self._front = front
            front.send({"id": request_id, "result": self._initialize})
            return
        if self._front is not front:
            raise wire.WireError("terminal has not initialized")
        if method == "initialized" and request_id is None:
            return
        if method is None and _request_id(request_id):
            with self._state:
                if request_id in self._server_requests:
                    self._server_requests.pop(request_id)
                    if ("result" in message) != ("error" in message):
                        self._send(message)
            return
        if not _request_id(request_id) or not isinstance(method, str):
            return
        initial_method = "thread/resume" if self._resume_id is not None else "thread/start"
        if method == initial_method and not self._starting:
            self._starting = True
            # Only these presentation fields come from the terminal. The rest is
            # the launcher's pinned worktree, policy, model and tool registration.
            if self._resume_id is not None:
                if params.get("threadId") != self._resume_id:
                    self._revoke()
                    self._refuse(front, request_id)
                    return
                params = (
                    {
                        key: self._start_params[key]
                        for key in (
                            "approvalPolicy",
                            "cwd",
                            "permissions",
                            "model",
                            "config",
                            "modelProvider",
                        )
                        if key in self._start_params
                    }
                    | {
                        key: params[key]
                        for key in ("excludeTurns", "initialTurnsPage")
                        if key in params
                    }
                    | {"threadId": self._resume_id}
                )
            else:
                params = {
                    **{
                        key: params[key]
                        for key in ("personality", "sessionStartSource")
                        if key in params
                    },
                    **self._start_params,
                }
        elif method in {"thread/list", "thread/loaded/list"}:
            if self._thread is None:
                front.send({"id": request_id, "result": {"data": [], "nextCursor": None}})
                return
            if method == "thread/list":
                # Keep native filters. Returning the root for its own descendant
                # query puts the restored TUI into a read-only subagent view.
                params = dict(params)
                worktree = str(self.worktree)
                paths = params.get("cwd")
                if paths and worktree not in (paths if isinstance(paths, list) else [paths]):
                    front.send({"id": request_id, "result": {"data": [], "nextCursor": None}})
                    return
                params["cwd"] = worktree
                if self._thread not in (
                    params.get("parentThreadId"),
                    params.get("ancestorThreadId"),
                ):
                    included = params.get("includedThreadIds")
                    params["includedThreadIds"] = (
                        [self._thread] if included is None or self._thread in included else []
                    )
            else:
                front.send(
                    {"id": request_id, "result": {"data": [self._thread], "nextCursor": None}}
                )
                return
        elif method in {"turn/start", "turn/steer", "turn/interrupt"}:
            try:
                params = self._turn_params(method, params)
            except ManagedRPCError:
                self._refuse(front, request_id)
                return
        elif method not in _GLOBAL_READS and not (
            (
                method in _THREAD_READS | _TERMINAL_THREAD_METADATA
                and self._thread is not None
                and params.get("threadId") == self._thread
            )
            or (
                method == "thread/read"
                and not self._starting
                and self._resume_id is not None
                and params.get("threadId") == self._resume_id
            )
        ):
            if method in _POLICY_METHODS:
                self._revoke()
            self._refuse(front, request_id)
            return
        try:
            self._submit(_Request(method, params, "terminal", request_id, front))
        except ManagedRPCError:
            self._refuse(front, request_id)

    def _turn_params(self, method, params):
        allowed = set(_TURN_INPUT)
        if method == "turn/steer":
            allowed.add("expectedTurnId")
        elif method == "turn/interrupt":
            allowed = {"threadId", "turnId"}
        comparable = {
            "cwd": str(self.worktree),
            "approvalPolicy": _APPROVAL,
            "approvalsReviewer": self._scope.get("approvalsReviewer"),
            "sandboxPolicy": self._scope.get("sandbox"),
            "permissions": _POLICY,
            "model": self._scope.get("model"),
            "effort": self._scope.get("reasoningEffort"),
        }
        if (
            not self._started
            or self._thread is None
            or params.get("threadId") != self._thread
            or any(
                key not in allowed
                and value is not None
                and not (
                    method == "turn/start"
                    and (
                        (key in comparable and value == comparable[key])
                        or (key, value) == ("turnTrigger", "user")
                        or (key, value) == ("serviceTier", "default")
                        or (key == "collaborationMode" and self._same_collaboration(value))
                        or (
                            key in _DEFAULT_TURN_FIELDS
                            and (value in ({}, []) or value == self._scope.get(key))
                        )
                    )
                )
                for key, value in params.items()
            )
        ):
            self._revoke()
            raise ManagedRPCError(method, {"code": -32000})
        if method != "turn/interrupt" and not self._grants:
            raise ManagedRPCError(method, {"code": -32000})
        return {key: value for key, value in params.items() if key in allowed}

    def _same_collaboration(self, value):
        if not isinstance(value, dict) or set(value) != {"mode", "settings"}:
            return False
        settings = value["settings"]
        return (
            value["mode"] == "default"
            and isinstance(settings, dict)
            and set(settings) <= {"model", "reasoning_effort", "developer_instructions"}
            and settings.get("model") == self._scope.get("model")
            and settings.get("reasoning_effort") in (None, self._scope.get("reasoningEffort"))
            and settings.get("developer_instructions") is None
        )

    def writer_for(self, thread_id, turn_id):
        """Return a joined writer only during the current verified lifetime."""
        with self._state:
            turn = self._turns.get(turn_id)
            if self._grants and thread_id == self._thread and turn is not None:
                return turn.writer
        return None

    def admitted_turn(self, thread_id, turn_id):
        """Confirm a still-open turn has an accepted join and a completed admission hook."""
        with self._state:
            turn = self._turns.get(turn_id)
            return bool(
                self.writer_for(thread_id, turn_id)
                and turn.admitted
                and not turn.completed
                and self._active_turn == turn_id
            )

    def _schedule(self, handler, *args):
        try:
            self._actions.put_nowait((handler, args))
        except queue.Full:
            self._fail("Managed Codex observation backlog exceeded")

    def _work(self):
        while not self._closing.is_set():
            action = self._actions.get()
            if action is None:
                return
            handler, args = action
            try:
                handler(*args)
            except Exception:
                self._fail("Managed Codex controller callback failed")

    def _read_server(self):
        buffer = bytearray()
        try:
            while not self._closing.is_set():
                chunk = os.read(self._server.stdout.fileno(), 65536)
                if not chunk:
                    break
                buffer.extend(chunk)
                while (end := buffer.find(b"\n")) >= 0:
                    if end > wire.MAX_MESSAGE:
                        raise wire.WireError("oversize native message")
                    line = bytes(buffer[:end])
                    del buffer[: end + 1]
                    self._handle_server(wire.decode(line))
                if len(buffer) > wire.MAX_MESSAGE:
                    raise wire.WireError("oversize native message")
        except (
            OSError,
            wire.WireError,
            ManagedTransportError,
            TypeError,
            AttributeError,
            KeyError,
        ):
            self._fail("Managed Codex native protocol failed")
        finally:
            if not self._closing.is_set():
                self._fail("Managed Codex native connection closed")

    def _front_send(self, front, message):
        try:
            front.send(message)
            return True
        except OSError:
            self._revoke()
            self._close_front()
            return False

    def _handle_server(self, row):
        method, request_id = row.get("method"), row.get("id")
        params = row.get("params", {})
        if method is None and type(request_id) is int:
            self._reply_server(request_id, row)
        elif method == "item/tool/call" and _request_id(request_id):
            self._schedule(self._handle_tool, request_id, params)
        elif isinstance(method, str) and _request_id(request_id):
            # Preserve Codex's interactive approval/user-input channel.
            if self._front is not None and params.get("threadId") == self._thread:
                with self._state:
                    if len(self._server_requests) >= 32 or request_id in self._server_requests:
                        raise wire.WireError("ambiguous native server request")
                    self._server_requests[request_id] = method
                self._front_send(self._front, row)
            else:
                self._send(
                    {
                        "id": request_id,
                        "error": {
                            "code": -32000,
                            "message": "Managed terminal is unavailable",
                        },
                    }
                )
        elif isinstance(method, str) and request_id is None:
            self._observe(method, params)
            if self.on_event is not None:
                self._schedule(self.on_event, row)
            if self._front is not None:
                self._front_send(self._front, row)
        else:
            raise wire.WireError("invalid native message envelope")

    def _reply_server(self, request_id, reply):
        with self._state:
            request = self._requests.pop(request_id, None)
            if request is None:
                return
            if ("result" in reply) == ("error" in reply) or (
                "error" in reply and not isinstance(reply["error"], dict)
            ):
                request.ready.set()
                raise wire.WireError("invalid native response")
            request.reply = reply
        delivered = True
        if request.front is not None:
            if request.method in {"thread/start", "thread/resume"} and "result" in reply:
                self._schedule(self._finish_start, request, reply["result"])
            else:
                delivered = self._front_send(request.front, {**reply, "id": request.frontend_id})
        with self._state:
            if request.method == "turn/start":
                self._turn_opening = None
                result = reply.get("result")
                if delivered and isinstance(result, dict):
                    turn_id = result.get("turn", {}).get("id")
                    if _identifier(turn_id):
                        self._turn_responses[turn_id] = request
                        self._join(turn_id)
            request.ready.set()

    def _finish_start(self, request, result):
        try:
            self._accept_start(result, request.params, resumed=request.method == "thread/resume")
            self._on_started(result)
        except Exception:
            self._revoke()
            self._refuse(request.front, request.frontend_id)
            return
        self._started = True
        self._front_send(request.front, {"id": request.frontend_id, "result": result})

    def _join(self, turn_id):
        request = self._turn_responses.get(turn_id)
        turn = self._turns.get(turn_id)
        if request is None or turn is None:
            return
        self._turn_responses.pop(turn_id)
        if turn.writer is None and turn.sequence > request.sequence and self._grants:
            turn.writer = request.writer
            self._schedule(self._admit, turn_id)
        self._state.notify_all()

    def _observe(self, method, params):
        if self._thread is None or params.get("threadId") != self._thread:
            return
        turn_id = (
            params.get("turn", {}).get("id")
            if method in {"turn/started", "turn/completed"}
            else params.get("turnId")
        )
        if not _identifier(turn_id):
            return
        with self._state:
            self._sequence += 1
            turn = self._turns.get(turn_id)
            if method == "turn/started":
                if turn is not None:
                    return
                if len(self._turns) >= 128:
                    old_id = next(iter(self._turns))
                    if not self._turns[old_id].completed:
                        raise wire.WireError("too many native turns")
                    self._turns.pop(old_id)
                    self._turn_responses.pop(old_id, None)
                if len(self._turn_responses) > 128:
                    raise wire.WireError("too many unjoined native turns")
                self._turns[turn_id] = _Turn(self._sequence)
                self._active_turn = turn_id
                self._join(turn_id)
            elif turn is not None and method == "turn/completed":
                turn.completed = True
                turn.calls.clear()
                turn.seen_calls.clear()
                if self._active_turn == turn_id:
                    self._active_turn = None
            elif turn is not None and method == "item/started":
                item = params.get("item", {})
                if (
                    item.get("type") == "dynamicToolCall"
                    and _identifier(item.get("id"))
                    and "arguments" in item
                ):
                    if len(turn.calls) >= 256:
                        raise wire.WireError("too many dynamic tool items")
                    call_id = item["id"]
                    turn.calls[call_id] = (
                        _tool_identity(item) if call_id not in turn.calls else None
                    )
            self._state.notify_all()

    def _admit(self, turn_id):
        with self._state:
            turn = self._turns.get(turn_id)
            if turn is None or turn.admitted or not self.writer_for(self._thread, turn_id):
                return
            thread_id = self._thread
        if self.on_admitted is not None:
            self.on_admitted(thread_id, turn_id)
        with self._state:
            turn.admitted = True

    def _handle_tool(self, request_id, params):
        refused = {
            "success": False,
            "contentItems": [
                {
                    "type": "inputText",
                    "text": "Managed Codex could not verify this tool invocation.",
                }
            ],
        }
        verified = self._verify_tool(params)
        result = refused
        if verified and self.on_tool is not None:
            self._admit(params["turnId"])
            if self.admitted_turn(params["threadId"], params["turnId"]):
                try:
                    value = self.on_tool(params)
                    if (
                        isinstance(value, dict)
                        and type(value.get("success")) is bool
                        and isinstance(value.get("contentItems"), list)
                    ):
                        result = value
                except Exception:
                    pass
        self._send({"id": request_id, "result": result})

    def _verify_tool(self, params):
        thread_id, turn_id, call_id = (params.get(key) for key in ("threadId", "turnId", "callId"))
        if not all(_identifier(value) for value in (thread_id, turn_id, call_id)):
            return False
        if (
            not _identifier(params.get("tool"))
            or (params.get("namespace") is not None and not _identifier(params["namespace"]))
            or (params.get("namespace"), params["tool"]) not in self._approved_tools
        ):
            return False
        deadline = time.monotonic() + _PROOF_TIMEOUT
        with self._state:
            while self._grants and thread_id == self._thread:
                turn = self._turns.get(turn_id)
                if turn is not None:
                    if turn.completed or call_id in turn.seen_calls:
                        return False
                    if turn.writer is not None and call_id in turn.calls:
                        if (
                            self._active_turn != turn_id
                            or "arguments" not in params
                            or turn.calls[call_id] != _tool_identity(params)
                        ):
                            return False
                        turn.seen_calls.add(call_id)
                        return True
                remain = deadline - time.monotonic()
                if remain <= 0:
                    break
                self._state.wait(remain)
        return False
