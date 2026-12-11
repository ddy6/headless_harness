"""Broker one foreground Codex TUI over a launcher-owned app-server stdio pipe."""

import copy
import hashlib
import json
import os
import queue
import re
import select
import socket
import stat
import subprocess
import tempfile
import termios
import threading
import time
import tomllib
from collections.abc import Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from uuid import UUID

from . import managed_wire as wire
from .managed_policy import READ_ONLY, RootPermissions

_RPC_TIMEOUT = 8
_PROOF_TIMEOUT = 2
_FRONT_CONNECT_TIMEOUT = 30
_FRONT_EXIT_GRACE = 1
_APPROVAL = "on-request"
_SERVER_FEATURES = {"multi_agent_v2", "multi_agent_v2_dynamic_tools"}
_USAGE_EVENTS = {"thread/tokenUsage/updated", "turn/completed"}
_ROLE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,95}")
_DIRECT_TASK = re.compile(r"(?:/root/)?([A-Za-z0-9][A-Za-z0-9_-]{0,63})")
_CHILD_LIMIT = 8
_CHILD_TURN_LIMIT = 128
_CHILD_MAIL = "harness_mail"


class GraphTurnBusy(Exception):
    """A graph prompt lost the idle boundary before submission."""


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
_OPENING_READS = _GLOBAL_READS | _THREAD_READS | {"initialize", "thread/list"}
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

    def __init__(self, method, error, params=None, *, refusal=None):
        self.refusal = refusal
        raw_code = error.get("code")
        self.code = raw_code if type(raw_code) is int else None
        expected = (params or {}).get("expectedTurnId")
        message = error.get("message")
        self.sandbox_setup_denied = isinstance(message, str) and (
            "sandbox_apply" in message and "Operation not permitted" in message
        )
        # Only an explicit missing-provider refusal permits the copied-rollout probe to retry.
        missing = (
            re.fullmatch(
                r"This chat uses model provider “([^“”\r\n]{1,256})”, which is no longer configured\. "
                r"Restore this provider’s configuration to continue\.",
                message,
            )
            if method == "thread/resume" and self.code == -32600 and isinstance(message, str)
            else None
        )
        self.missing_saved_provider = missing.group(1) if missing else None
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


def _profile_bytes(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_size > wire.MAX_MESSAGE
        ):
            raise ValueError("Managed native role snapshot is not an owner-only regular file")
        value = stream.read(wire.MAX_MESSAGE + 1)
    if len(value) > wire.MAX_MESSAGE:
        raise ValueError("Managed native role snapshot is too large")
    return value


@dataclass(frozen=True)
class _RoleFile:
    path: Path
    digest: bytes
    model: str
    effort: str

    @classmethod
    def load(cls, path):
        path = Path(path)
        try:
            if not path.is_absolute() or path.is_symlink():
                raise ValueError("Managed native role snapshot needs an absolute file path")
            path = path.resolve(strict=True)
            raw = _profile_bytes(path)
            settings = tomllib.loads(raw.decode("utf-8"))
            model, effort = settings.get("model"), settings.get("model_reasoning_effort")
            if not _identifier(model) or not _identifier(effort):
                raise ValueError("Managed native role snapshot needs pinned model and effort")
        except (OSError, ValueError):
            raise ValueError("Managed native role snapshot is unavailable or invalid") from None
        return cls(path, hashlib.sha256(raw).digest(), model, effort)

    def current(self):
        try:
            return hashlib.sha256(_profile_bytes(self.path)).digest() == self.digest
        except (OSError, ValueError):
            return False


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
    joined_turn: str | None = None
    reply: dict | None = None
    ready: threading.Event = field(default_factory=threading.Event)


@dataclass
class _Turn:
    sequence: int
    writer: str | None = None
    admitted: bool = False
    completed: bool = False
    usage_stamp: tuple[int, int] | None = None
    calls: dict = field(default_factory=dict)
    seen_calls: set = field(default_factory=set)


@dataclass(frozen=True)
class _Spawn:
    turn: str
    item: str
    task_path: str
    model: str
    effort: str


@dataclass(frozen=True)
class _PriorChild:
    child: str
    spawn: _Spawn
    profile: str
    boot_turn: str


@dataclass(frozen=True)
class _Participant:
    parent: str
    child: str
    spawn: _Spawn
    profile: str
    boot_turn: str
    lifetime: object

    def projection(self):
        return {
            "parent": self.parent,
            "child": self.child,
            "task_path": self.spawn.task_path,
            "profile": self.profile,
            "model": self.spawn.model,
            "effort": self.spawn.effort,
            "permission_profile": READ_ONLY,
            "approval_policy": _APPROVAL,
            "spawn_turn": self.spawn.turn,
            "spawn_item": self.spawn.item,
            "boot_turn": self.boot_turn,
        }


@dataclass
class _Child:
    spawn: _Spawn
    spawn_joined: bool = False
    prior: _PriorChild | None = None
    participant: _Participant | None = None
    resume_attempted: bool = False
    ambiguous: bool = False
    active: tuple[str, _Turn] | None = None
    recent_completed: dict[str, None] = field(default_factory=dict)
    history_rotated: bool = False
    sequence: int = 0

    def remember_completed(self, turn_id):
        if turn_id in self.recent_completed:
            return
        if len(self.recent_completed) >= _CHILD_TURN_LIMIT:
            self.recent_completed.pop(next(iter(self.recent_completed)))
            self.history_rotated = True
        self.recent_completed[turn_id] = None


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
        opening_dispatch=nullcontext,
        on_child_tool=None,
        role_files: Mapping[str, Path] | None = None,
        env: Mapping[str, str] | None = None,
        settings=(),
        root_permissions=None,
        restore_profile=False,
        executable_digest=None,
        usage_enabled=None,
        on_startup_issue=None,
    ):
        if not Path(codex).is_absolute() or not Path(worktree).is_absolute():
            raise ValueError("Managed Codex executable and worktree must be absolute")
        if set(settings) - _SERVER_FEATURES:
            raise ValueError("Unknown managed Codex feature")
        self._role_files = {}
        for role, path in (role_files or {}).items():
            if not isinstance(role, str) or not _ROLE_NAME.fullmatch(role):
                raise ValueError("Invalid managed native role name")
            self._role_files[role] = _RoleFile.load(path)
        if len(self._role_files) > _CHILD_LIMIT:
            raise ValueError("Too many managed native role snapshots")
        self.codex, self.worktree = str(codex), Path(worktree).resolve(strict=True)
        self.executable_digest = executable_digest
        self.root_permissions = root_permissions or RootPermissions(self.worktree)
        if self.root_permissions.worktree != self.worktree:
            raise ValueError("Managed root permissions must match the selected worktree")
        self.server_profile = None
        self.domain_profiles = {}
        if restore_profile or self.root_permissions.domain_revision:
            # Declare the saved grant on this process before any bare parent or child resume.
            # Selection remains per thread; a fresh or policy-less participant starts read-only.
            scope = self.root_permissions.start_params({})["config"].get("permissions", {})
            self.server_profile = scope.get(self.root_permissions.name)
        self.env = None if env is None else dict(env)
        self.settings = tuple(dict.fromkeys(settings))
        self.on_tool, self.on_event, self.on_admitted = on_tool, on_event, on_admitted
        self.opening_dispatch = opening_dispatch
        self.on_child_tool = on_child_tool
        self._usage_enabled = usage_enabled
        self._startup_issue_handler = on_startup_issue
        self._usage_clock_closed = False
        self._usage_end = None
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
        self._opening_effect = "no-protected-write"
        self._requests = {}
        self._server_requests = {}
        self._turns = {}
        self._active_turn = None
        self._turn_opening = None
        self._turn_responses = {}
        self._children: dict[str, _Child] = {}
        self._child_overflow = False

    def _verify_process(self, proc):
        if self.executable_digest is None:
            return
        import ctypes

        from .codex_compat import Incompatible, verify_entry

        path = ctypes.create_string_buffer(4096)
        api = ctypes.CDLL("/usr/lib/libproc.dylib")
        if (
            api.proc_pidpath(proc.pid, path, len(path)) <= 0
            or os.fsdecode(path.value) != self.codex
        ):
            raise ManagedTransportError("Native Codex PID did not match the selected executable.")
        try:
            verify_entry({"entry": self.codex, "entry_sha256": self.executable_digest})
        except (OSError, Incompatible) as error:
            raise ManagedTransportError(
                "Native Codex executable changed during startup."
            ) from error

    def _server_arguments(self):
        args = [self.codex, "app-server", "--strict-config", "--listen", "stdio://"]
        if self.root_permissions.development or self.root_permissions.domain_names:
            args.extend(("--enable", "network_proxy"))
        if self.server_profile is not None:
            args.extend(
                (
                    "-c",
                    'default_permissions=":read-only"',
                    "-c",
                    self.root_permissions.server_profile_argument(self.server_profile),
                )
            )
        for setting in self.settings:
            args.extend(("--enable", setting))
        for role, snapshot in self._role_files.items():
            if not snapshot.current():
                raise ManagedTransportError("Managed native role snapshot changed before launch")
            args.extend(
                (
                    "-c",
                    f'agents.{role}.description="Managed Harness peer-mail role"',
                    "-c",
                    f"agents.{role}.config_file={json.dumps(str(snapshot.path), ensure_ascii=False)}",
                )
            )
        return args

    def _development_config_matches(self, config, requirements):
        if self.server_profile is not None:
            return self.root_permissions.restored_config_matches(
                self.server_profile, config, requirements
            )
        return self.root_permissions.development_config_matches(config, requirements)

    def __enter__(self):
        if self._server is not None or self._closing.is_set() or not wire.supported():
            raise ManagedTransportError("Managed Codex is unavailable for this transport")
        args = self._server_arguments()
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
            self._verify_process(self._server)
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
            if self.root_permissions.development or self.server_profile is not None:
                config = self._request("config/read", {"cwd": str(self.worktree)})
                requirements = self._request("configRequirements/read", {})
                if not self._development_config_matches(config, requirements):
                    raise ManagedTransportError(
                        "The native configuration cannot attest the managed permission profile"
                    )
            return self
        except ManagedTransportError:
            self.close()
            raise
        except OSError:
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

    def _opening_write(self, request):
        """Classify before writing, so a partial write or lost reply stays uncertain."""
        if request.method in _OPENING_READS or self._opening_effect == "uncertain":
            return
        if (
            request.writer == "controller"
            and not self._launch_used
            and request.method in {"thread/resume", "thread/settings/update"}
            and self._opening_effect in {"no-protected-write", "restoring-family"}
        ):
            self._opening_effect = "restoring-family"
        elif (
            self._opening_effect == "verified-family-restore"
            and request.writer == "terminal"
            and request.method == "thread/resume"
            and request.params.get("threadId") == self._resume_id
        ):
            self._opening_effect = "resuming-terminal"
        else:
            self._opening_effect = "uncertain"

    def family_restored(self):
        """Called only after synchronous native identity, idle and grant checks complete."""
        with self._state:
            if self._opening_effect == "restoring-family" and not self._requests:
                self._opening_effect = "verified-family-restore"

    def stopped_opening_proof(self):
        with self._state:
            if (
                self._closing.is_set()
                and self._server is not None
                and self._server.poll() is not None
                and (self._tui is None or self._tui.poll() is not None)
                and not any(
                    t and t.is_alive() for t in (self._reader, self._worker, self._frontend)
                )
                and self._opening_effect in {"no-protected-write", "verified-family-restore"}
            ):
                return self._opening_effect
        return None

    def _submit(self, request):
        guard = (
            self.opening_dispatch()
            if request.method
            in {
                "thread/start",
                "thread/resume",
                "thread/settings/update",
                "turn/start",
                "turn/steer",
            }
            else nullcontext()
        )
        with guard, self._state:
            self._check()
            if len(self._requests) >= 128:
                raise ManagedTransportError("Managed Codex has too many in-flight requests")
            if request.method in {"turn/start", "turn/steer", "thread/settings/update"} and (
                not self._grants or request.params.get("threadId") != self._thread
            ):
                raise ManagedRPCError(request.method, {"code": -32000})
            if request.method == "turn/start":
                if self._turn_opening is not None or self._turn_responses:
                    raise ManagedRPCError(request.method, {"code": -32000})
                self._turn_opening = request
            self._next_id += 1
            request_id = self._next_id
            request.sequence = self._sequence
            self._requests[request_id] = request
            try:
                self._opening_write(request)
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

    def name_bound_thread(self, thread, role):
        """Set and read back the admitted root name without opening a turn."""
        from .host import terminal_role

        for method, fields in (
            ("thread/name/set", {"name": terminal_role(role)}),
            ("thread/read", {"includeTurns": False}),
        ):
            with self._state:
                if not self._grants or thread != self._thread or not self._started:
                    return False
                request = _Request(method, {"threadId": thread, **fields}, "controller")
                request_id = self._submit(request)
            # A missing metadata reply is inconclusive. Keep the writer enrolled.
            if not request.ready.wait(_PROOF_TIMEOUT):
                with self._state:
                    self._requests.pop(request_id, None)
                return False
            result = (request.reply or {}).get("result")
            if not isinstance(result, dict):
                return False
        observed = result.get("thread")
        return (
            isinstance(observed, dict)
            and observed.get("id") == thread
            and observed.get("name") == role
        )

    def idle_after(self, thread, boundary):
        """Require the most recent joined turn and no competing native request."""
        with self._state:
            turn = self._turns.get(boundary)
            return bool(
                self._grants
                and self._thread == thread
                and turn
                and turn.admitted
                and turn.completed
                and turn.writer
                and next(reversed(self._turns)) == boundary
                and self._active_turn is None
                and self._turn_opening is None
                and not self._turn_responses
            )

    def begin_idle_turn(self, boundary, params, *, eligible=None):
        """Serialize the final idle-boundary check and write, without waiting on a native reply."""
        with self._state:
            if not self.idle_after(params["threadId"], boundary):
                raise GraphTurnBusy()
            request = _Request("turn/start", self._turn_params("turn/start", params), "controller")
            if eligible is not None and not eligible():
                return None
            return request, self._submit(request)

    def start_graph_turn(self, boundary, params):
        return self.finish_idle_turn(*self.begin_idle_turn(boundary, params))

    def finish_idle_turn(self, request, request_id):
        """Join this specific submission to its native turn after releasing the caller's ledger."""
        result = self._await_response(request, request_id, _RPC_TIMEOUT)
        receipt = result.get("turn") if isinstance(result, dict) else None
        turn_id = receipt.get("id") if isinstance(receipt, dict) else None
        if not _identifier(turn_id):
            raise ManagedTransportError("Managed input has no verified native turn.")
        with self._state:
            self._state.wait_for(
                lambda: not self._grants or turn_id in self._turns, timeout=_PROOF_TIMEOUT
            )
            if not self._grants or request.joined_turn != turn_id:
                raise ManagedTransportError("Managed input did not open a distinct verified turn.")
        return result

    def _request(self, method, params=None, *, timeout=_RPC_TIMEOUT):
        request = _Request(method, dict(params or {}), "controller")
        request_id = self._submit(request)
        return self._await_response(request, request_id, timeout)

    def _await_response(self, request, request_id, timeout):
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
            raise ManagedRPCError(request.method, response["error"], request.params)
        return response["result"]

    def ready_participants(self, prior=()) -> list[dict]:
        """Verify idle direct children at the current authenticated root checkpoint."""
        saved = tuple(islice(prior, _CHILD_LIMIT + 1))
        with self._state:
            parent, parent_turn = self._thread, self._active_turn
            if (
                not self._role_files
                or self.on_child_tool is None
                or self._child_overflow
                or parent_turn is None
                or not self.admitted_turn(parent, parent_turn)
            ):
                return []
            if saved and (self._resume_id != parent or len(saved) > _CHILD_LIMIT):
                return []
        exact_children = None
        if saved:
            exact_children = self._recover_known_children(parent, parent_turn, saved)
            if not exact_children:
                return []
        with self._state:
            candidates = [
                (child_id, child, child.sequence)
                for child_id, child in self._children.items()
                if not child.ambiguous
                and child.active is None
                and child.spawn_joined
                and (exact_children is None or child_id in exact_children)
            ]
        if not candidates:
            return []
        try:
            related = self._request(
                "thread/list", {"parentThreadId": parent, "limit": _CHILD_LIMIT + 1}
            )
        except ManagedRPCError:
            return []
        rows = related.get("data")
        if not isinstance(rows, list) or len(rows) > _CHILD_LIMIT or related.get("nextCursor"):
            return []
        listed = {
            row["id"]: row
            for row in rows
            if _thread_uuid(row.get("id")) and row.get("parentThreadId") == parent
        }
        if len(listed) != len(rows):
            return []
        participants = []
        for child_id, child, sequence in candidates:
            view = listed.get(child_id, {})
            role = view.get("agentRole")
            snapshot = self._role_files.get(role) if isinstance(role, str) else None
            if (
                snapshot is None
                or not snapshot.current()
                or (snapshot.model, snapshot.effort) != (child.spawn.model, child.spawn.effort)
                or (
                    child.prior is not None
                    and (
                        child.prior.profile != role
                        or sum(row.get("agentRole") == role for row in rows) != 1
                    )
                )
            ):
                with self._state:
                    child.participant = None
                continue
            try:
                participant = self._ready_child(
                    parent, parent_turn, child_id, child, sequence, role, snapshot
                )
            except ManagedRPCError:
                continue
            if participant is not None:
                participants.append((child, participant))
        with self._state:
            if not self.admitted_turn(parent, parent_turn):
                return []
            return [
                participant.projection()
                for child, participant in participants
                if self._child_current(child, participant) and child.active is None
            ]

    def _prior_child(self, parent, row):
        if not isinstance(row, Mapping):
            return None
        child = row.get("child")
        role = row.get("profile")
        snapshot = self._role_files.get(role) if isinstance(role, str) else None
        path = row.get("task_path")
        slot = _DIRECT_TASK.fullmatch(path) if isinstance(path, str) else None
        spawn_turn, spawn_item, boot_turn = (
            row.get(key) for key in ("spawn_turn", "spawn_item", "boot_turn")
        )
        if (
            row.get("parent") != parent
            or not _thread_uuid(child)
            or child == parent
            or slot is None
            or snapshot is None
            or not all(_identifier(value) for value in (spawn_turn, spawn_item, boot_turn))
            or spawn_turn == boot_turn
            or (row.get("model"), row.get("effort")) != (snapshot.model, snapshot.effort)
            or row.get("permission_profile") != READ_ONLY
            or row.get("approval_policy") != _APPROVAL
        ):
            return None
        spawn = _Spawn(spawn_turn, spawn_item, f"/root/{slot[1]}", snapshot.model, snapshot.effort)
        return _PriorChild(child, spawn, role, boot_turn)

    def _recover_known_children(self, parent, parent_turn, rows):
        prior = [self._prior_child(parent, row) for row in rows]
        if (
            any(child is None for child in prior)
            or len({child.child for child in prior}) != len(prior)
            or len({child.spawn.task_path for child in prior}) != len(prior)
            or len({child.profile for child in prior}) != len(prior)
        ):
            return set()
        return {
            child.child for child in prior if self._recover_known_child(parent, parent_turn, child)
        }

    def _recover_known_child(self, parent, parent_turn, known):
        with self._state:
            if not self.admitted_turn(parent, parent_turn):
                return False
            present = self._children.get(known.child)
            if present is not None:
                if (
                    present.ambiguous
                    or present.spawn != known.spawn
                    or present.prior not in (None, known)
                ):
                    return False
                if present.participant is not None:
                    if (
                        present.participant.boot_turn != known.boot_turn
                        or present.participant.profile != known.profile
                    ):
                        return False
                    present.prior = known
                    return True
                if present.prior is not None:
                    return True
        try:
            response = self._request(
                "thread/items/read",
                {
                    "threadId": parent,
                    "turnId": known.spawn.turn,
                    "itemIds": [known.spawn.item],
                },
            )
        except ManagedRPCError:
            return False
        entries = response.get("data", [])
        if not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict):
            return False
        entry = entries[0]
        if (
            entry.get("turnId") != known.spawn.turn
            or entry.get("outputDeferred") is True
            or self._spawn_evidence(parent, known.spawn.turn, entry.get("item"))
            != (known.child, known.spawn)
        ):
            return False
        with self._state:
            if not self.admitted_turn(parent, parent_turn):
                return False
            child = self._record_spawn(known.child, known.spawn, joined=True)
            if child is None or child.ambiguous or child.prior not in (None, known):
                return False
            child.prior = known
            return True

    @staticmethod
    def _child_view(thread, parent, child_id, role, model, effort, status):
        return (
            thread.get("id") == child_id
            and thread.get("parentThreadId") == parent
            and thread.get("agentRole") == role
            and thread.get("model") == model
            and thread.get("reasoningEffort") == effort
            and thread.get("status", {}).get("type") == status
        )

    def _child_idle_at_checkpoint(self, parent, parent_turn, child, sequence):
        return (
            not self._child_overflow
            and not child.ambiguous
            and child.active is None
            and child.sequence == sequence
            and self.admitted_turn(parent, parent_turn)
        )

    def _ready_child(self, parent, parent_turn, child_id, child, sequence, role, snapshot):
        expected = (parent, child_id, role, snapshot.model, snapshot.effort, "idle")
        current = self._request("thread/read", {"threadId": child_id, "includeTurns": False})
        native = current.get("thread", {})
        cold = child.prior is not None and child.participant is None
        statuses = ("idle", "notLoaded") if cold else ("idle",)
        status = native.get("status", {}).get("type")
        if status not in statuses or not self._child_view(native, *expected[:-1], status):
            with self._state:
                child.participant = None
            return None
        with self._state:
            if not self._child_idle_at_checkpoint(parent, parent_turn, child, sequence):
                return None
            if child.participant is not None:
                return child.participant if child.participant.profile == role else None
            if child.resume_attempted:
                return None
        history = self._request(
            "thread/turns/list",
            {"threadId": child_id, "limit": 1, "sortDirection": "asc", "itemsView": "full"},
        ).get("data", [])
        if len(history) != 1:
            return None
        boot = history[0]
        words = [
            item.get("text") for item in boot.get("items", []) if item.get("type") == "agentMessage"
        ]
        if (
            not _identifier(boot.get("id"))
            or boot.get("status") != "completed"
            or not words
            or not isinstance(words[-1], str)
            or words[-1].strip() != "READY"
            or (child.prior is not None and boot["id"] != child.prior.boot_turn)
        ):
            return None
        last_saved_turn = None
        if cold:
            latest = self._request(
                "thread/turns/list", {"threadId": child_id, "limit": 1, "sortDirection": "desc"}
            ).get("data", [])
            if (
                not isinstance(latest, list)
                or len(latest) != 1
                or not isinstance(latest[0], dict)
                or not _identifier(latest[0].get("id"))
                or latest[0].get("status") not in {"completed", "interrupted", "failed"}
            ):
                return None
            last_saved_turn = latest[0]["id"]
        with self._state:
            if (
                not self._child_idle_at_checkpoint(parent, parent_turn, child, sequence)
                or child.resume_attempted
            ):
                return None
            child.resume_attempted = True
            request = _Request(
                "thread/resume", {"threadId": child_id, "excludeTurns": True}, "controller"
            )
            request_id = self._submit(request)
        result = self._await_response(request, request_id, _RPC_TIMEOUT)
        if (
            not self._child_view(result.get("thread", {}), *expected)
            or result.get("model") != snapshot.model
            or result.get("reasoningEffort") != snapshot.effort
            or (result.get("activePermissionProfile") or {}).get("id") != READ_ONLY
            or (result.get("sandbox") or {}).get("type") != "readOnly"
            or result.get("approvalPolicy") != _APPROVAL
            or not snapshot.current()
        ):
            return None
        with self._state:
            if not self._child_idle_at_checkpoint(parent, parent_turn, child, sequence):
                return None
            child.remember_completed(boot["id"])
            if last_saved_turn is not None:
                child.remember_completed(last_saved_turn)
                child.history_rotated = True
            child.participant = _Participant(
                parent,
                child_id,
                child.spawn,
                role,
                boot["id"],
                self.lifetime,
            )
            return child.participant

    def permission_params(self, config):
        params = self.root_permissions.start_params(config)
        features = params["config"].get("features")
        if features is not None and self.settings:
            # A per-thread features table replaces the server's --enable settings.
            # Codex persists a child's inherited tools when the parent spawns it.
            params["config"] = {
                **params["config"],
                "features": {**features, **dict.fromkeys(self.settings, True)},
            }
        return params

    def _fixed_start(self, start_params):
        fixed = copy.deepcopy(dict(start_params))
        if (
            "sandbox" in fixed
            or fixed.get("permissions", self.root_permissions.name) != self.root_permissions.name
            or fixed.get("approvalPolicy", _APPROVAL) != _APPROVAL
            or fixed.get("ephemeral", False) is not False
            or Path(fixed.get("cwd", self.worktree)).resolve() != self.worktree
            or not _identifier(fixed.get("model"))
        ):
            raise ValueError("Managed Codex requires the selected profile and on-request worktree")
        fixed.update(
            cwd=str(self.worktree),
            approvalPolicy=_APPROVAL,
            ephemeral=False,
        )
        fixed.update(self.permission_params(fixed.get("config", {})))
        return fixed

    def _accept_start(self, reply, fixed, *, resumed=False):
        thread = reply.get("thread", {})
        if not (
            _thread_uuid(thread.get("id"))
            and Path(thread.get("cwd", "")).resolve() == self.worktree
            and Path(reply.get("cwd", "")).resolve() == self.worktree
            and self.root_permissions.matches_start(reply)
            and reply.get("approvalPolicy") == _APPROVAL
            and reply.get("model") == fixed.get("model")
            and (
                "modelProvider" not in fixed or reply.get("modelProvider") == fixed["modelProvider"]
            )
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
                    "modelProvider",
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
                        self._verify_process(self._tui)
                        self._frontend = self._daemon(self._serve_front, listener, endpoint)
                    self._tui.wait()
                    self._check()
                    if not self._started:
                        raise ManagedTransportError("Managed Codex did not enroll a native thread")
                    self._finish_usage_clock(clean=self._tui.returncode == 0)
                    return self._tui.returncode
        except OSError:
            raise ManagedTransportError("Could not run managed Codex terminal") from None
        finally:
            self._finish_usage_clock(clean=False)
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
        except ManagedTransportError as error:
            if not self._closing.is_set() and self._tui.poll() is None:
                self._fail(str(error))
        except (OSError, wire.WireError):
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

    def _usage_stamp(self):
        if (
            not self._usage_clock_closed
            and self._failure is None
            and self._usage_enabled is not None
            and self._usage_enabled()
        ):
            return time.monotonic_ns(), time.time_ns()
        return None

    def _finish_usage_clock(self, *, clean):
        with self._state:
            if not self._usage_clock_closed:
                self._usage_end = self._usage_stamp() if clean else None
                self._usage_clock_closed = True

    def usage_turn_stamp(self, thread, turn):
        """Expose the local receipt time of the joined root turn to its usage observer."""
        with self._state:
            row = self._turns.get(turn) if thread == self._thread else None
            return row.usage_stamp if row is not None else None

    def finish_usage(self, handler):
        """Offer the proved clean end after earlier queued observations, with bounded wait."""
        stamp = self._usage_end
        if stamp is None:
            return
        completed = threading.Event()

        def finish():
            try:
                handler(stamp)
            finally:
                completed.set()

        try:
            self._actions.put_nowait((finish, ()))
        except queue.Full:
            return
        completed.wait(0.5)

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

    def _startup_issue(self, reason):
        # At most one diagnostic per new terminal. The callback only receives
        # a broker-defined reason, never frontend values or native error text.
        with self._state:
            handler = self._startup_issue_handler
            self._startup_issue_handler = None
        if handler is not None:
            self._schedule(handler, reason)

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
                            "approvalsReviewer",
                            "cwd",
                            "permissions",
                            "model",
                            "config",
                            "modelProvider",
                            "runtimeWorkspaceRoots",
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
        elif method == "thread/settings/update":
            params = self._model_selection(params)
            if params is None:
                self._refuse(front, request_id)
                return
        elif method in {"turn/start", "turn/steer", "turn/interrupt"}:
            try:
                params = self._turn_params(method, params)
            except ManagedRPCError as error:
                if method == "turn/start":
                    self._startup_issue(error.refusal or "terminal grant unavailable")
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
                self._startup_issue(f"terminal policy request refused ({method})")
            self._refuse(front, request_id)
            return
        try:
            self._submit(_Request(method, params, "terminal", request_id, front))
        except ManagedRPCError:
            if method == "turn/start":
                self._startup_issue("terminal submission unavailable")
            self._refuse(front, request_id)

    def _model_selection(self, params):
        """Translate the enrolled terminal's native model picker into a scoped update."""
        if not self._started or params.get("threadId") != self._thread:
            return None
        fields = {"threadId", "model", "effort", "collaborationMode", "serviceTier"}
        if any(key not in fields and value is not None for key, value in params.items()):
            return None
        if params.get("serviceTier") not in (None, "default"):
            return None
        change = {key: params[key] for key in ("model", "effort") if params.get(key) is not None}
        if not change or not all(_identifier(value) for value in change.values()):
            return None
        mode = params.get("collaborationMode")
        if mode is not None and not self._same_collaboration(
            mode,
            model=change.get("model", self._scope.get("model")),
            effort=change.get("effort", self._scope.get("reasoningEffort")),
        ):
            return None
        return {"threadId": self._thread, **change}

    def root_settings(self, thread_id):
        """Effective settings reported by the enrolled native root."""
        with self._state:
            if thread_id and self._grants and thread_id == self._thread:
                return self._scope["model"], self._scope["reasoningEffort"]
            return None

    def _turn_params(self, method, params):
        allowed = set(_TURN_INPUT)
        # Both supported CLIs can send an explicit reasoning summary preference.
        # Thread startup does not echo this per-turn setting for comparison.
        if method == "turn/start" and params.get("summary") in (
            "auto",
            "concise",
            "detailed",
            "none",
        ):
            allowed.add("summary")
        # The OpenAI TUI can explicitly select standard treatment on ordinary
        # turns. Preserve that choice on the native request, including when
        # omission could select a different account default.
        if (
            method == "turn/start"
            and self._scope.get("modelProvider") == "openai"
            and params.get("cyberAccessProgram") == "standard"
        ):
            allowed.add("cyberAccessProgram")
        if method == "turn/steer":
            allowed.add("expectedTurnId")
        elif method == "turn/interrupt":
            allowed = {"threadId", "turnId"}
        comparable = {
            "cwd": str(self.worktree),
            "approvalPolicy": _APPROVAL,
            "approvalsReviewer": self._scope.get("approvalsReviewer"),
            "sandboxPolicy": self._scope.get("sandbox"),
            "permissions": self.root_permissions.name,
            "model": self._scope.get("model"),
            "effort": self._scope.get("reasoningEffort"),
        }
        if not self._started or self._thread is None or params.get("threadId") != self._thread:
            self._revoke()
            raise ManagedRPCError(method, {"code": -32000}, refusal="terminal thread mismatch")
        for key, value in params.items():
            if (
                key not in allowed
                and value is not None
                and not (
                    method == "turn/start"
                    and (
                        (key in comparable and value == comparable[key])
                        or (key, value) == ("turnTrigger", "user")
                        or (key, value) == ("serviceTier", "default")
                        or (
                            key == "collaborationMode"
                            and self._same_collaboration(
                                value,
                                model=self._scope.get("model"),
                                effort=self._scope.get("reasoningEffort"),
                            )
                        )
                        or (
                            key in _DEFAULT_TURN_FIELDS
                            and (value in ({}, []) or value == self._scope.get(key))
                        )
                    )
                )
            ):
                self._revoke()
                known = (
                    comparable.keys()
                    | _DEFAULT_TURN_FIELDS
                    | {"collaborationMode", "turnTrigger", "cyberAccessProgram", "summary"}
                )
                reason = (
                    f"terminal setting mismatch ({key})"
                    if key in known
                    else "unrecognized terminal field"
                )
                raise ManagedRPCError(method, {"code": -32000}, refusal=reason)
        if method != "turn/interrupt" and not self._grants:
            raise ManagedRPCError(method, {"code": -32000})
        return {key: value for key, value in params.items() if key in allowed}

    @staticmethod
    def _same_collaboration(value, *, model, effort):
        if not isinstance(value, dict) or set(value) != {"mode", "settings"}:
            return False
        settings = value["settings"]
        return (
            value["mode"] == "default"
            and isinstance(settings, dict)
            and set(settings) <= {"model", "reasoning_effort", "developer_instructions"}
            and settings.get("model") == model
            and settings.get("reasoning_effort") in (None, effort)
            and settings.get("developer_instructions") is None
        )

    def connection_healthy(self):
        """Inspect this supervisor's admitted terminal lifetime without sending native traffic."""
        with self._state:
            return bool(
                self._thread
                and self._front
                and self._grants
                and not self._closing.is_set()
                and self._failure is None
                and self._tui
                and self._tui.poll() is None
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
        if method == "turn/started" or (method is not None and _request_id(request_id)):
            with self._state:
                self._opening_effect = "uncertain"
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
            if self.on_event is not None and method == "thread/settings/updated":
                # Persist the effective pair before the terminal can exit and release its seat.
                try:
                    self.on_event(row)
                except Exception:
                    raise ManagedTransportError("Managed settings could not be recorded") from None
            elif self.on_event is not None:
                if method in _USAGE_EVENTS and self._usage_enabled is not None:
                    with self._state:
                        # False is a late event. None carries counters without a timed receipt.
                        stamp = (
                            False
                            if self._usage_clock_closed or self._failure
                            else self._usage_stamp()
                        )
                        self._schedule(self.on_event, row, stamp)
                else:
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
            if "error" in reply and request.method not in _OPENING_READS:
                self._opening_effect = "uncertain"
        delivered = True
        if request.front is not None:
            if request.method == "thread/start" and "error" in reply:
                self._startup_issue("native thread start refused")
            if request.method in {"thread/start", "thread/resume"} and "result" in reply:
                self._schedule(self._finish_start, request, reply["result"])
            else:
                delivered = self._front_send(request.front, {**reply, "id": request.frontend_id})
        with self._state:
            if request.method == "turn/start":
                self._turn_opening = None
                if request.front is not None and self._startup_issue_handler is not None:
                    if "error" in reply:
                        code = reply["error"].get("code")
                        reason = (
                            f"native refusal ({code})" if type(code) is int else "native refusal"
                        )
                        self._startup_issue(reason)
                    else:
                        self._startup_issue_handler = None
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
            self._startup_issue("native thread enrollment failed")
            self._refuse(request.front, request.frontend_id)
            return
        self._started = True
        with self._state:
            if self._opening_effect == "resuming-terminal" and request.method == "thread/resume":
                self._opening_effect = "verified-family-restore"
        self._front_send(request.front, {"id": request.frontend_id, "result": result})

    def _join(self, turn_id):
        request = self._turn_responses.get(turn_id)
        turn = self._turns.get(turn_id)
        if request is None or turn is None:
            return
        self._turn_responses.pop(turn_id)
        if turn.writer is None and turn.sequence > request.sequence and self._grants:
            turn.writer = request.writer
            turn.usage_stamp = self._usage_stamp()
            request.joined_turn = turn_id
            for child in self._children.values():
                if child.spawn.turn == turn_id:
                    child.spawn_joined = True
            self._schedule(self._admit, turn_id)
        self._state.notify_all()

    def _observe(self, method, params):
        thread_id = params.get("threadId")
        if self._thread is None:
            return
        if thread_id != self._thread:
            if self._role_files and isinstance(thread_id, str):
                self._observe_child(method, thread_id, params)
            return
        if method == "thread/settings/updated":
            settings = params.get("threadSettings")
            with self._state:
                if (
                    not isinstance(settings, dict)
                    or settings.get("cwd") != str(self.worktree)
                    or settings.get("approvalPolicy") != _APPROVAL
                    or settings.get("approvalsReviewer") != self._scope.get("approvalsReviewer")
                    or settings.get("sandboxPolicy") != self._scope.get("sandbox")
                    or not self.root_permissions.matches_profile(
                        settings.get("activePermissionProfile")
                    )
                    or settings.get("modelProvider") != self._scope.get("modelProvider")
                    or not _identifier(settings.get("model"))
                    or not _identifier(settings.get("effort"))
                ):
                    self._revoke()
                    self._startup_issue("native settings changed outside the verified scope")
                else:
                    self._scope.update(
                        model=settings["model"], reasoningEffort=settings.get("effort")
                    )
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
            if self._role_files and method == "item/completed":
                self._remember_spawn(turn_id, params.get("item", {}))
            elif method == "turn/started":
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
                self._remember_tool_item(turn, params.get("item", {}))
            self._state.notify_all()

    @staticmethod
    def _spawn_evidence(parent, turn_id, item):
        if (
            not isinstance(item, dict)
            or item.get("type") != "subAgentActivity"
            or item.get("kind") != "started"
        ):
            return None
        child_id, path = item.get("agentThreadId"), item.get("agentPath")
        item_id, model, effort = item.get("id"), item.get("model"), item.get("reasoningEffort")
        slot = _DIRECT_TASK.fullmatch(path) if isinstance(path, str) else None
        if (
            not _thread_uuid(child_id)
            or child_id == parent
            or slot is None
            or not _identifier(item_id)
            or not _identifier(model)
            or not _identifier(effort)
        ):
            return None
        return child_id, _Spawn(turn_id, item_id, f"/root/{slot[1]}", model, effort)

    def _remember_spawn(self, turn_id, item):
        observed = self._spawn_evidence(self._thread, turn_id, item)
        if observed is not None:
            self._record_spawn(*observed, joined=self.writer_for(self._thread, turn_id) is not None)

    def _record_spawn(self, child_id, spawn, *, joined):
        child = self._children.get(child_id)
        if child is not None:
            if child.spawn != spawn:
                child.ambiguous = True
                child.participant = None
            elif joined:
                child.spawn_joined = True
            return child
        if len(self._children) >= _CHILD_LIMIT:
            self._child_overflow = True
            return None
        child = self._children[child_id] = _Child(spawn, spawn_joined=joined)
        for alternate_id, alternate in self._children.items():
            if alternate_id != child_id and alternate.spawn.task_path == spawn.task_path:
                child.ambiguous = alternate.ambiguous = True
                alternate.participant = None
        return child

    @staticmethod
    def _remember_tool_item(turn, item):
        if (
            item.get("type") == "dynamicToolCall"
            and _identifier(item.get("id"))
            and "arguments" in item
        ):
            if len(turn.calls) >= 256:
                raise wire.WireError("too many dynamic tool items")
            call_id = item["id"]
            turn.calls[call_id] = _tool_identity(item) if call_id not in turn.calls else None

    def _observe_child(self, method, child_id, params):
        with self._state:
            child = self._children.get(child_id)
            if child is None or child.ambiguous:
                return
            if method in {"turn/started", "turn/completed"}:
                turn_id = params.get("turn", {}).get("id")
                if not _identifier(turn_id):
                    return
                child.sequence += 1
                if method == "turn/started":
                    if turn_id not in child.recent_completed and (
                        child.active is None or child.active[0] != turn_id
                    ):
                        if child.active is not None:
                            child.remember_completed(child.active[0])
                        child.active = (turn_id, _Turn(child.sequence))
                else:
                    child.remember_completed(turn_id)
                    if child.active is not None and child.active[0] == turn_id:
                        child.active = None
            elif method == "item/started" and (
                child.active is not None and params.get("turnId") == child.active[0]
            ):
                self._remember_tool_item(child.active[1], params.get("item", {}))
            elif method in {"thread/closed", "thread/archived"} or (
                method == "thread/status/changed"
                and params.get("status", {}).get("type") == "notLoaded"
            ):
                child.sequence += 1
                child.participant = None
                child.active = None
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
        result = refused
        if (
            params.get("threadId") == self._thread
            and self.on_tool is not None
            and self._verify_tool(params)
        ):
            self._admit(params["turnId"])
            if self.admitted_turn(params["threadId"], params["turnId"]):
                result = self._invoke_hook(refused, self.on_tool, params)
        elif self.on_child_tool is not None:
            participant = self._verify_child_tool(params)
            if participant is not None:
                result = self._invoke_hook(
                    refused, self.on_child_tool, params, participant.projection()
                )
        self._send({"id": request_id, "result": result})

    @staticmethod
    def _invoke_hook(refused, hook, *args):
        try:
            value = hook(*args)
            if (
                isinstance(value, dict)
                and type(value.get("success")) is bool
                and isinstance(value.get("contentItems"), list)
            ):
                return value
        except Exception:
            pass
        return refused

    def _allowed_tool(self, params):
        tool, namespace = params.get("tool"), params.get("namespace")
        return (
            _identifier(tool)
            and (namespace is None or _identifier(namespace))
            and (namespace, tool) in self._approved_tools
        )

    def _verify_child_tool(self, params):
        child_id, turn_id, call_id = (params.get(key) for key in ("threadId", "turnId", "callId"))
        args = params.get("arguments")
        if (
            not _thread_uuid(child_id)
            or not _identifier(turn_id)
            or not _identifier(call_id)
            or not self._allowed_tool(params)
            or not isinstance(args, dict)
        ):
            return None
        if params.get("tool") == _CHILD_MAIL:
            if args.get("action") not in ("read", "ack") or not _identifier(args.get("claim_id")):
                return None
            fields = {"action", "claim_id"} | (
                {"disposition"} if args["action"] == "ack" else set()
            )
            if args.keys() - fields or any(not isinstance(value, str) for value in args.values()):
                return None
        elif params.get("tool") == "harness_wait":
            if (
                set(args) != {"action", "cycle"}
                or args["action"] != "due"
                or not _identifier(args["cycle"])
            ):
                return None
        else:
            return None
        with self._state:
            child = self._children.get(child_id)
            if (
                child is None
                or child.participant is None
                or child.ambiguous
                or self._child_overflow
            ):
                return None
            participant = child.participant
            if turn_id == participant.boot_turn:
                return None
            deadline = time.monotonic() + _PROOF_TIMEOUT
            while self._child_current(child, participant):
                active = child.active
                if active is not None and active[0] == turn_id:
                    turn = active[1]
                    if call_id in turn.seen_calls:
                        return None
                    if call_id in turn.calls:
                        if turn.calls[call_id] != _tool_identity(params):
                            return None
                        turn.seen_calls.add(call_id)
                        break
                elif turn_id in child.recent_completed:
                    return None
                remain = deadline - time.monotonic()
                if remain <= 0:
                    return None
                self._state.wait(remain)
            else:
                return None
            history_rotated = child.history_rotated
        snapshot = self._role_files[participant.profile]
        if not snapshot.current():
            with self._state:
                child.participant = None
            return None
        try:
            current = self._request("thread/read", {"threadId": child_id, "includeTurns": False})
            if history_rotated and not self._latest_child_turn_is_active(child_id, turn_id):
                return None
        except ManagedRPCError:
            return None
        if not self._child_view(
            current.get("thread", {}),
            participant.parent,
            child_id,
            participant.profile,
            participant.spawn.model,
            participant.spawn.effort,
            "active",
        ):
            with self._state:
                child.participant = None
            return None
        with self._state:
            if self._child_current(child, participant) and child.active is active:
                return participant
        return None

    def _latest_child_turn_is_active(self, child_id, turn_id):
        latest = self._request(
            "thread/turns/list", {"threadId": child_id, "limit": 1, "sortDirection": "desc"}
        ).get("data", [])
        return (
            len(latest) == 1
            and latest[0].get("id") == turn_id
            and latest[0].get("status") == "inProgress"
        )

    def _child_current(self, child, participant):
        return (
            self._grants
            and not self._child_overflow
            and not child.ambiguous
            and child.participant is participant
            and participant.parent == self._thread
            and participant.lifetime is self.lifetime
        )

    def _verify_tool(self, params):
        thread_id, turn_id, call_id = (params.get(key) for key in ("threadId", "turnId", "callId"))
        if not all(_identifier(value) for value in (thread_id, turn_id, call_id)):
            return False
        if not self._allowed_tool(params):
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
