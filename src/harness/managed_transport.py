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
from . import terminal_settings as preferences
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


class GraphPermissionPending(GraphTurnBusy):
    """A root permission transition fenced the graph request before its native write."""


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
_REFRESH_WRITES = {
    "turn/start",
    "turn/steer",
    "thread/settings/update",
    "config/batchWrite",
    "config/value/write",
}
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
    default_values: dict | None = None


@dataclass
class _Turn:
    sequence: int
    origin: str | None = None
    spontaneous: bool = False
    ready_boundary: bool = False
    writer: str | None = None
    admitted: bool = False
    submitted_tier: dict = field(default_factory=dict)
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
        single_level=False,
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
        self.family_permissions = self.root_permissions
        self.narrow_policy = self.family_permissions.read_only_root()
        self.narrow_attested = not self.narrow_policy.narrowed
        self.permission_pending = None
        self.permission_acknowledged = self.permission_observed = False
        self.receiving_settings = None
        self.on_preference = None
        self.preference_ready = lambda: True
        self.offered_profiles = set()
        self._selected_tier = {}
        self.refresh_frozen = False
        self.refresh_stop = False
        self.on_refresh_start = None
        self._requested_tier = {}
        self._tier_observation = False
        self._tier_ack = False
        self._terminal_tier = False
        self._tier_attempt = 0
        self._verified_default = None
        if self.root_permissions.worktree != self.worktree:
            raise ValueError("Managed root permissions must match the selected worktree")
        self.server_profile = None
        self.domain_profiles = {}
        if (
            restore_profile
            or self.root_permissions.domain_revision
            or self.root_permissions.child_scope
        ):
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
        self.single_level = single_level
        self.wake_options = {}
        self.wake_proof = None
        self._timer = threading.Lock()
        self._sleeper = None
        self._unclaimed = 0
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
        self.frontend_stop = None
        self._frontend_connected = False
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
        if self.narrow_policy.narrowed:
            if self.server_profile is None:
                args.extend(("-c", 'default_permissions=":read-only"'))
            args.extend(
                (
                    "-c",
                    self.narrow_policy.server_profile_argument(
                        self.narrow_policy.narrow_declaration()
                    ),
                )
            )
        child = self.family_permissions.child_scope
        if child:
            profile = child.start_params({})["config"]["permissions"][child.name]
            args.extend(("-c", child.server_profile_argument(profile)))
        for setting in self.settings:
            args.extend(("--enable", setting))
        if any(k.startswith("harness_task_") for k in self._role_files):
            args.extend(("-c", "agents.max_depth=1", "-c", "agents.max_threads=4"))
        elif self.single_level:
            args.extend(("-c", "agents.max_depth=1"))
        for role, snapshot in self._role_files.items():
            if not snapshot.current():
                raise ManagedTransportError("Managed native role snapshot changed before launch")
            args.extend(
                (
                    "-c",
                    f'agents.{role}.description="Managed Harness scoped task"'
                    if role.startswith("harness_task_")
                    else f'agents.{role}.description="Managed Harness peer-mail role"',
                    "-c",
                    f"agents.{role}.config_file={json.dumps(str(snapshot.path), ensure_ascii=False)}",
                )
            )
        return args

    def _development_config_matches(self, config, requirements):
        child = self.family_permissions.child_scope
        if child:
            from .managed_policy import _declared_profile_matches

            declared = (config.get("config", {}).get("permissions") or {}).get(child.name)
            if not _declared_profile_matches(
                declared, child.start_params({})["config"]["permissions"][child.name]
            ):
                return False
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
            if (
                self.root_permissions.development
                or self.server_profile is not None
                or self.narrow_policy.narrowed
            ):
                config = self._request("config/read", {"cwd": str(self.worktree)})
                requirements = self._request("configRequirements/read", {})
                if self.narrow_policy.narrowed:
                    self.narrow_attested = self.narrow_policy.narrow_config_matches(config)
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

    def timer_interrupted(self, stop, delay):
        with self._state:
            if not self._grants or self._closing.is_set() or self._sleeper is not None:
                return True
            self._sleeper = stop
        try:
            return stop.wait(delay)
        finally:
            with self._state:
                self._sleeper = None

    def _fail(self, message):
        with self._state:
            if self._sleeper is not None:
                self._sleeper.set()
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

    def stopped_frontend(self):
        if (
            self.frontend_stop
            and not self._frontend_connected
            and self._tui is not None
            and self._tui.poll() is not None
            and self._server is not None
            and self._server.poll() is not None
        ):
            return {
                "reason": self.frontend_stop,
                "pid": self._tui.pid,
                "exit_code": self._tui.returncode,
                "server_pid": self._server.pid,
            }
        return None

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
                and not self._requests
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
            if (
                self.refresh_frozen
                and request.writer != "refresh"
                and request.method in _REFRESH_WRITES
            ):
                raise ManagedRPCError(
                    request.method, {"code": -32000}, refusal="Finish or cancel the named refresh."
                )
            if len(self._requests) >= 128:
                raise ManagedTransportError("Managed Codex has too many in-flight requests")
            if request.method in {"turn/start", "turn/steer", "thread/settings/update"} and (
                not self._grants or request.params.get("threadId") != self._thread
            ):
                raise ManagedRPCError(request.method, {"code": -32000})
            if self.permission_pending and request.method in {"turn/start", "turn/steer"}:
                raise ManagedRPCError(
                    request.method,
                    {"code": -32000},
                    refusal="permission change pending; reconnect the original thread",
                )
            if request.method == "thread/settings/update" and self._requested_tier:
                raise ManagedRPCError(
                    request.method,
                    {"code": -32000},
                    refusal="Await the previous native tier update",
                )
            if request.method == "turn/start":
                if self._turn_opening is not None or self._turn_responses:
                    raise ManagedRPCError(request.method, {"code": -32000})
                self._turn_opening = request
            if request.method == "thread/settings/update" and "serviceTier" in request.params:
                self._tier_attempt += 1
                self._terminal_tier = request.front is not None
                self._requested_tier = {"serviceTier": request.params["serviceTier"]}
                self._tier_ack = self._tier_observation = False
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
                and self.permission_pending is None
                and self._thread == thread
                and turn
                and turn.completed
                and ((turn.admitted and turn.writer) or turn.ready_boundary)
                # An enabled startup is not yet a safe dispatch point. Its reviewer
                # can still cause a native turn while a controller write is in flight.
                and not (
                    self.wake_options.get("features.wake_on_agent_messages")
                    and len(self._turns) == 1
                    and turn.writer == "terminal"
                    and any(c.spawn.turn == boundary for c in self._children.values())
                )
                and not self._server_requests
                and next(reversed(self._turns)) == boundary
                and self._active_turn is None
                and self._turn_opening is None
                and not self._turn_responses
            )

    def freeze_refresh(self, thread, boundary):
        with self._state:
            if not (
                self.connection_healthy()
                and self.idle_after(thread, boundary)
                and not self._requested_tier
                and not self._server_requests
                and not any(r.method in _REFRESH_WRITES for r in self._requests.values())
            ):
                return False
            self.refresh_frozen = True
            return True

    def refresh_turn(self, thread, operation, prompt, *, tier=None):
        params = {
            "threadId": thread,
            "clientUserMessageId": operation,
            "input": [{"type": "text", "text": prompt}],
        }
        # Mirror the original native turn treatment without saving a new
        # thread preference or guessing that an absent observation is Default.
        if tier is not None:
            if tier not in preferences.TIERS:
                raise ManagedTransportError("Unsupported original service tier.")
            params["serviceTier"] = tier
        if not self.refresh_frozen or not self.connection_healthy():
            raise ManagedTransportError("Refresh lost its verified terminal.")
        request = _Request("turn/start", self._turn_params("turn/start", params), "refresh")
        return self.finish_idle_turn(request, self._submit(request))["turn"]["id"]

    def stop_for_refresh(self, thread, boundary):
        with self._state:
            if not self.refresh_frozen or not self.freeze_refresh(thread, boundary):
                raise ManagedTransportError("Refresh lost its idle owner.")
            self.refresh_stop = True
            self._grants = False
        _stop_process(self._tui)

    def refresh_release(self):
        if not (
            self.refresh_stop
            and self._closing.is_set()
            and all(p and p.poll() is not None for p in (self._server, self._tui))
            and all(t and not t.is_alive() for t in (self._frontend, self._reader, self._worker))
        ):
            raise ManagedTransportError(
                "Uncertain original writer shutdown. Inspect the same reservation."
            )
        return {"frontend": self._tui.pid, "server": self._server.pid, "stopped": True}

    def begin_idle_turn(self, boundary, params, *, eligible=None):
        """Serialize the final idle-boundary check and write, without waiting on a native reply."""
        with self._state:
            if self.permission_pending is not None:
                raise GraphPermissionPending()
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
        child = self.root_permissions.child_scope
        if child:
            # A per-thread permissions table replaces the process table. The bootstrap
            # root selects the copilot's grant before switching to its own seat grant.
            params["config"]["permissions"].update(child.start_params({})["config"]["permissions"])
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
                "serviceTier" not in fixed
                or ("serviceTier" in reply and fixed["serviceTier"] in (None, reply["serviceTier"]))
            )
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
            if "serviceTier" in fixed:
                self._selected_tier = {"serviceTier": fixed["serviceTier"]}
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
                if key != "serviceTier" or key in reply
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
        self._start_params["config"].update(self.wake_options)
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
                    with self._state:
                        if not self._frontend_connected and self._failure is None:
                            self.frontend_stop = "exit-before-connect"
                    if self.refresh_stop:
                        return 0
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

    def _interactive_frontend_waiting(self):
        if self.executable_digest is None or not os.isatty(0) or self._tui.poll() is not None:
            return False
        try:
            return os.getsid(self._tui.pid) == os.getsid(0) and os.tcgetpgrp(0) == os.getpgid(
                self._tui.pid
            )
        except OSError:
            return False

    def _serve_front(self, listener, endpoint):
        deadline = time.monotonic() + _FRONT_CONNECT_TIMEOUT
        try:
            while not self._closing.is_set() and self._tui.poll() is None:
                if time.monotonic() >= deadline:
                    if self._interactive_frontend_waiting():
                        # The identified stock process owns input (e.g. an updater prompt).
                        # The peer-PID check and bounded handshake still follow accept().
                        deadline = time.monotonic() + _FRONT_CONNECT_TIMEOUT
                        continue
                    self.frontend_stop = "timeout-before-connect"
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
                    with self._state:
                        self._frontend_connected = True
                        self.frontend_stop = None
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
    def _refuse(front, request_id, message="Operation unavailable in this managed Codex terminal"):
        front.send(
            {
                "id": request_id,
                "error": {
                    "code": -32000,
                    "message": message,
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
        if self.refresh_frozen and method in _REFRESH_WRITES:
            self._refuse(front, request_id, "Finish or cancel the named refresh first.")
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
                            "serviceTier",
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
        elif method == "permissionProfile/list":
            if (
                not self._started
                or not self._grants
                or set(params) - {"cursor", "cwd", "limit"}
                or params.get("cwd") not in (None, str(self.worktree))
            ):
                self._refuse(front, request_id)
                return
            params = {**params, "cwd": str(self.worktree)}
        elif method in {"config/batchWrite", "config/value/write"}:
            values = preferences.default_edit(method, params, preferences.user_config(self.env))
            if not self._started or not self._grants or values is None:
                self._refuse(front, request_id)
                return
            if not self.preference_ready():
                if (
                    method == "config/batchWrite"
                    and values == {"service_tier": "default"}
                    and self._resume_id
                    and self._resume_id == self._thread
                    and self._terminal_tier
                    and (self._requested_tier or self._selected_tier) == {"serviceTier": "default"}
                ):
                    self._schedule(
                        self._verify_default,
                        front,
                        request_id,
                        params,
                        self._tier_attempt,
                        self._thread,
                    )
                    return
                self._refuse(front, request_id)
                return
            request = _Request(method, params, "terminal", request_id, front, default_values=values)
            self._submit(request)
            return
        elif method == "thread/settings/update" and params.get("permissions") is not None:
            self._select_permission(front, request_id, params)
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
                self._refuse(front, request_id, error.refusal or "Terminal grant unavailable")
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
        if (
            not self._started
            or params.get("threadId") != self._thread
            or self.permission_pending
            or self._requested_tier
        ):
            return None
        fields = {"threadId", "model", "effort", "collaborationMode", "serviceTier"}
        if any(key not in fields and value is not None for key, value in params.items()):
            return None
        if params.get("serviceTier") not in preferences.TIERS:
            return None
        change = {key: params[key] for key in ("model", "effort") if params.get(key) is not None}
        if "model" in change and not preferences.model_id(change["model"]):
            return None
        if "effort" in change and change["effort"] not in preferences.EFFORTS:
            return None
        if "serviceTier" in params:
            change["serviceTier"] = params["serviceTier"]
        if not change:
            return None
        mode = params.get("collaborationMode")
        if mode is not None and not self._same_collaboration(
            mode,
            model=change.get("model", self._scope.get("model")),
            effort=change.get("effort", self._scope.get("reasoningEffort")),
        ):
            return None
        return {"threadId": self._thread, **change}

    def _select_permission(self, front, request_id, params):
        selected = params["permissions"]
        allowed = {"threadId", "permissions", "approvalPolicy", "approvalsReviewer"}
        # The stock picker includes the preset's review preference. Select only its
        # offered profile and independently preserve the authenticated reviewer.
        reviewer = self._scope.get("approvalsReviewer")
        preset = (
            params.get("approvalPolicy") == _APPROVAL and params.get("approvalsReviewer") == "user"
        )
        if (
            not self._started
            or not self._grants
            or not self.on_preference
            or not self.preference_ready()
            or params.get("threadId") != self._thread
            or not isinstance(selected, str)
            or params.get("approvalPolicy") not in (None, _APPROVAL)
            or (not preset and params.get("approvalsReviewer") not in (None, reviewer))
            or selected not in self.offered_profiles
            or any(v is not None and k not in allowed for k, v in params.items())
        ):
            reason = "The requested root permission is unavailable under the enrolled policy."
            self._refuse_permission(front, request_id, params, reason)
            return
        narrowing = selected == self.narrow_policy.name
        target = self.narrow_policy if narrowing else self.family_permissions
        with self._state:
            busy = (
                self.permission_pending
                or self._active_turn
                or self._turn_opening
                or self._turn_responses
                or self._requested_tier
                or any(r.method == "thread/settings/update" for r in self._requests.values())
            )
            if not busy:
                self.permission_pending = target
                self.permission_acknowledged = self.permission_observed = False
        if busy:
            self._refuse_permission(
                front,
                request_id,
                params,
                "Wait for the current turn or settings change before selecting permissions.",
            )
            return
        try:
            self.on_preference(
                "permission",
                {
                    "state": "pending",
                    "requested": READ_ONLY if narrowing else selected,
                    "mode": "read-only" if narrowing else "enrolled",
                    "effective": READ_ONLY
                    if self.root_permissions.narrowed
                    else self.root_permissions.name,
                    "scope": "root",
                    "domain_revision": self.family_permissions.domain_revision,
                },
            )
        except Exception:
            self._revoke()
            raise
        if not narrowing:
            self._refuse(
                front,
                request_id,
                "Permission choice saved. Reconnect this same root to verify its enrolled write scope.",
            )
            return
        self._submit(
            _Request(
                "thread/settings/update",
                {
                    "threadId": self._thread,
                    "permissions": target.name,
                    **({"approvalsReviewer": reviewer} if reviewer else {}),
                },
                "terminal",
                request_id,
                front,
            )
        )

    def _refuse_permission(self, front, request_id, params, reason):
        selected = params["permissions"]
        if (
            self._started
            and self._grants
            and self.on_preference
            and self.preference_ready()
            and params.get("threadId") == self._thread
            and selected in (READ_ONLY, self.narrow_policy.name, self.family_permissions.name)
        ):
            self.on_preference(
                "limitation",
                {
                    "state": "refused",
                    "operation": "permission selection",
                    "requested": {"permissions": selected},
                    "reason": reason,
                    "effective": READ_ONLY
                    if self.root_permissions.narrowed
                    else self.root_permissions.name,
                    "domain_revision": self.family_permissions.domain_revision,
                },
            )
        self._refuse(front, request_id, reason)

    def _confirm_permission(self):
        # Both the native success reply and the observed profile belong to this
        # live selection. Keep work fenced until its receipt is durable.
        if not (
            self.permission_acknowledged
            and self.permission_observed
            and self.permission_pending == self.narrow_policy
            and self.root_permissions == self.narrow_policy
            and self._grants
        ):
            return
        self.on_preference(
            "permission",
            {
                "scope": "root",
                "state": "verified",
                "mode": "read-only",
                "requested": READ_ONLY,
                "effective": READ_ONLY,
                "native_profile": self.root_permissions.name,
                "domain_revision": self.family_permissions.domain_revision,
            },
        )
        with self._state:
            self.permission_pending = None

    def _confirm_tier(self):
        if (
            self._requested_tier
            and self._tier_ack
            and (self._tier_observation or self._requested_tier["serviceTier"] is None)
        ):
            # A reset may retain the very same effective value from the user or project layer.
            self._selected_tier, self._requested_tier = self._requested_tier, {}
            return True
        return False

    def tier_choice(self):
        with self._state:
            return (
                {
                    **self._selected_tier,
                    **(
                        {"observedTier": self._scope["serviceTier"]}
                        if "serviceTier" in self._scope
                        else {}
                    ),
                }
                if self._grants
                else {}
            )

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
        if method == "turn/start":
            for key in ("serviceTier", "serviceTierForTurn"):
                if key in params and params[key] in preferences.TIERS:
                    allowed.add(key)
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
        if method != "turn/interrupt" and self.permission_pending:
            raise ManagedRPCError(
                method, {"code": -32000}, refusal="Root permission change awaits verified adoption."
            )
        for key, value in params.items():
            if (
                key not in allowed
                and value is not None
                and not (
                    method == "turn/start"
                    and (
                        (key in comparable and value == comparable[key])
                        or (
                            key == "permissions"
                            and self.root_permissions.narrowed
                            and value == READ_ONLY
                        )
                        or (
                            key == "approvalsReviewer"
                            and value == "user"
                            and params.get("permissions") == READ_ONLY
                            and self.root_permissions.narrowed
                            and comparable["approvalsReviewer"] == "auto_review"
                        )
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
        if request.front is not None and request.method == "permissionProfile/list":
            result = reply.get("result")
            if isinstance(result, dict):
                rows = []
                for row in result.get("data", []):
                    if not isinstance(row, dict) or row.get("allowed") is not True:
                        continue
                    if row.get("id") == self.narrow_policy.name and self.narrow_attested:
                        # The stock terminal joins the picker result to its native
                        # settings event by profile ID. Keep the generated identity.
                        rows.append({**row, "description": "Read Only (enrolled root)"})
                    elif row.get("id") == self.family_permissions.name:
                        rows.append(row)
                if not request.params.get("cursor"):
                    self.offered_profiles.clear()
                self.offered_profiles.update(row["id"] for row in rows)
                reply = {**reply, "result": {**result, "data": rows}}
        if request.default_values is not None and self.on_preference:
            receipt = preferences.default_receipt(
                preferences.user_config(self.env), reply, request.default_values
            )
            self._schedule(self._finish_default, request, reply, receipt)
            return
        if (
            request.front is not None
            and request.method == "thread/settings/update"
            and request.params.get("permissions") == self.narrow_policy.name
            and "result" in reply
        ):
            self.permission_acknowledged = True
            self._confirm_permission()
        if request.method == "thread/settings/update" and "error" in reply:
            if "serviceTier" in request.params:
                self._requested_tier = {}
            if self.on_preference and self.preference_ready():
                self.on_preference(
                    "limitation",
                    {
                        "state": "refused",
                        "operation": request.method,
                        "code": reply["error"].get("code"),
                        "requested": {
                            k: v
                            for k, v in request.params.items()
                            if k in ("model", "effort", "serviceTier", "permissions")
                        },
                    },
                )
        if (
            request.method == "thread/settings/update"
            and "result" in reply
            and "serviceTier" in request.params
        ):
            with self._state:
                self._tier_ack = True
                confirmed = self._confirm_tier()
                self._state.notify_all()
            if confirmed and self.on_event:
                self.on_event(
                    {"method": "harness/root-tier-confirmed", "params": {"threadId": self._thread}}
                )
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

    def _resumed_default(self, front, thread):
        with self._state:
            return bool(
                self._grants
                and self._started
                and self._thread
                and self._resume_id == self._thread == thread
                and self._front is front
                and not self._closing.is_set()
                and self._terminal_tier
                and self._tier_ack
                and self._tier_observation
                and not self._requested_tier
                and self._selected_tier == {"serviceTier": "default"}
                and self._scope.get("serviceTier") == "default"
            )

    def _verify_default(self, front, request_id, params, attempt, thread):
        # Stock clients can submit the save between the update reply and its
        # settings notification. Join only that same acknowledged selection.
        with self._state:
            self._state.wait_for(
                lambda: (
                    not self._grants or self._tier_attempt != attempt or not self._requested_tier
                ),
                timeout=_PROOF_TIMEOUT,
            )
            valid = self._tier_attempt == attempt and self._resumed_default(front, thread)
        if not valid:
            self._refuse(front, request_id)
            return
        # Before the first joined turn, only acknowledge an existing value.
        # No config mutation, reload, or speculative writer admission.
        try:
            layers = self._read_default_layers()
        except (ManagedTransportError, OSError):
            layers = None
        result = preferences.verified_standard(
            preferences.user_config(self.env), layers, params.get("expectedVersion")
        )
        with self._state:
            if (
                result
                and attempt == self._tier_attempt
                and self._resumed_default(front, thread)
                and not self.preference_ready()
            ):
                reply, self._verified_default = result
            else:
                reply = None
        if reply:
            self._front_send(front, {"id": request_id, **reply})
        else:
            self._refuse(front, request_id)

    def _read_default_layers(self):
        read = _Request(
            "config/read", {"cwd": str(self.worktree), "includeLayers": True}, "controller"
        )
        request_id = self._submit(read)
        if not read.ready.wait(_PROOF_TIMEOUT):
            # An optional readback can expire without invalidating a completed save.
            with self._state:
                self._requests.pop(request_id, None)
            return None
        return (read.reply or {}).get("result")

    def _finish_default(self, request, reply, receipt):
        if "saved" in receipt:
            try:
                readback = self._read_default_layers()
            except (ManagedTransportError, OSError):
                readback = None
            preferences.observe_default(receipt, readback, preferences.user_config(self.env))
        self.on_preference("default", receipt)
        self._front_send(request.front, {**reply, "id": request.frontend_id})
        request.ready.set()

    def _restore_terminal_choice(self, result, fixed):
        """A loaded native root can return its old settings on a second resume."""
        model = fixed["model"]
        effort = fixed["config"]["model_reasoning_effort"]
        tier = {k: fixed[k] for k in ("serviceTier",) if k in fixed}
        actual = result.get("model"), result.get("reasoningEffort")
        if actual not in (self.receiving_settings, (model, effort)):
            raise ManagedTransportError(
                "Receiving root settings do not match its original receipt."
            )
        if actual == (model, effort) and all(
            k in result and (v is None or result[k] == v) for k, v in tier.items()
        ):
            return result
        # Validate identity, grant, provider and old model/effort before addressing
        # this root. A resume reply alone cannot prove the replacement choice.
        prior = {
            **fixed,
            "model": actual[0],
            "config": {**fixed["config"], "model_reasoning_effort": actual[1]},
        }
        prior.pop("serviceTier", None)
        self._accept_start(result, prior, resumed=True)
        self._request(
            "thread/settings/update",
            {"threadId": self._thread, "model": model, "effort": effort, **tier},
        )
        with self._state:

            def observed():
                return (
                    not self._grants
                    or (self._scope.get("model"), self._scope.get("reasoningEffort"))
                    == (model, effort)
                    and (not tier or self._selected_tier == tier and not self._requested_tier)
                )

            if not self._state.wait_for(observed, timeout=_RPC_TIMEOUT) or not self._grants:
                raise ManagedTransportError(
                    "Receiving root did not attest the selected substitute."
                )
            return {
                **result,
                **{
                    k: self._scope[k]
                    for k in ("model", "reasoningEffort", "serviceTier")
                    if k in self._scope
                },
            }

    def _finish_start(self, request, result):
        try:
            if request.method == "thread/resume" and self.receiving_settings is not None:
                result = self._restore_terminal_choice(result, request.params)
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
        if self.on_refresh_start:
            self.on_refresh_start()

    def _join(self, turn_id):
        request = self._turn_responses.get(turn_id)
        turn = self._turns.get(turn_id)
        if request is None or turn is None:
            return
        self._turn_responses.pop(turn_id)
        if turn.writer is None and turn.sequence > request.sequence and self._grants:
            turn.submitted_tier = {
                k: request.params[k]
                for k in ("serviceTier", "serviceTierForTurn")
                if k in request.params
            }
            turn.writer = request.writer
            self._unclaimed = 0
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
                narrower = (
                    isinstance(settings, dict)
                    and self.permission_pending is not None
                    and self.permission_pending == self.narrow_policy
                    and self.permission_pending.matches_start(
                        {**settings, "sandbox": settings.get("sandboxPolicy")}
                    )
                )
                policy = self.permission_pending if narrower else self.root_permissions
                if (
                    not isinstance(settings, dict)
                    or settings.get("cwd") != str(self.worktree)
                    or settings.get("approvalPolicy") != _APPROVAL
                    or settings.get("approvalsReviewer") != self._scope.get("approvalsReviewer")
                    or (
                        not narrower and settings.get("sandboxPolicy") != self._scope.get("sandbox")
                    )
                    or not policy.matches_profile(settings.get("activePermissionProfile"))
                    or settings.get("modelProvider") != self._scope.get("modelProvider")
                    or not _identifier(settings.get("model"))
                    or not _identifier(settings.get("effort"))
                ):
                    self._revoke()
                    self._startup_issue("native settings changed outside the verified scope")
                else:
                    if "serviceTier" in settings:
                        self._scope["serviceTier"] = settings["serviceTier"]
                        if self._requested_tier:
                            self._tier_observation = self._requested_tier["serviceTier"] in (
                                settings["serviceTier"],
                                None,
                            )
                            self._confirm_tier()
                    if narrower:
                        self.permission_observed = True
                        self.root_permissions = policy
                        self._scope["sandbox"] = settings["sandboxPolicy"]
                    self._scope.update(
                        model=settings["model"], reasoningEffort=settings.get("effort")
                    )
                    self._state.notify_all()
            if narrower:
                self._confirm_permission()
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
                current = _Turn(self._sequence)
                self._turns[turn_id] = current
                current.origin = params["turn"].get("rootTurnId") or turn_id
                current.spontaneous = bool(
                    self.wake_options.get("features.wake_on_agent_messages")
                    and self._grants
                    and self._front
                    and not self.refresh_frozen
                    and self._active_turn is None
                    and self._turn_opening is None
                    and not self._turn_responses
                    and current.origin != turn_id
                )
                if current.spontaneous:
                    self._unclaimed += 1
                    if self._unclaimed > 1:
                        raise wire.WireError("Unrelated automatic turns. Hold this private writer.")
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
            verified, self._verified_default = self._verified_default, None
        if verified and self.on_preference and self.preference_ready():
            self.on_preference("default", verified)
        if self.on_preference and self.preference_ready() and turn.submitted_tier:
            self.on_preference(
                "turn",
                {"scope": "turn", "turn": turn_id, "writer": turn.writer, **turn.submitted_tier},
            )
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
            if (
                participant is not None
                and params.get("tool") == "harness_wait"
                and params["arguments"].get("action") == "timer"
            ):
                if self._timer.acquire(blocking=False):

                    def finish():
                        try:
                            answer = self._invoke_hook(
                                refused, self.on_child_tool, params, participant.projection()
                            )
                            if not self._closing.is_set():
                                self._send({"id": request_id, "result": answer})
                        except (OSError, ManagedTransportError):
                            self._fail("Uncertain timer response. Do not replay.")
                        finally:
                            self._timer.release()

                    self._daemon(finish)
                    return
            elif participant is not None:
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
            if args.get("action") == "send":
                if set(args) != {"action", "id", "to", "body"}:
                    return None
            elif args.get("action") not in ("read", "ack") or not _identifier(args.get("claim_id")):
                return None
            fields = (
                {"action", "id", "to", "body"}
                if args.get("action") == "send"
                else {"action", "claim_id"}
                | ({"disposition"} if args["action"] == "ack" else set())
            )
            if args.keys() - fields or any(not isinstance(value, str) for value in args.values()):
                return None
        elif params.get("tool") == "harness_wait":
            if (
                set(args) != {"action", "cycle"}
                or args["action"] not in {"due", "offer", "accept", "timer"}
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

    def startup_completion(self, parent, prior, turn_id, profile):
        """Observe the original idle READY. This turn can never submit work."""
        with self._state:
            if not (
                self._grants
                and self._thread == parent
                and profile in self._role_files
                and not self._resume_id
                and self.permission_pending is None
                and not self._child_overflow
                and self._unclaimed == 1
                and len(self._children) == 1
                and list(self._turns) == [prior, turn_id]
                and self.wake_observed(prior, turn_id)
                and self._turns[prior].writer == "terminal"
                and not self._turns[turn_id].ready_boundary
                and self._active_turn is None
                and not self._turn_opening
                and not self._turn_responses
            ):
                return None
            ident, child = next(iter(self._children.items()))
            spawn = child.spawn
            snapshot = self._role_files[profile]
            if (
                child.ambiguous
                or child.active
                or not child.spawn_joined
                or spawn.turn != prior
                or spawn.task_path != "/root/reviewer"
                or (snapshot.model, snapshot.effort) != (spawn.model, spawn.effort)
                or not snapshot.current()
            ):
                return None
            return (ident, child.sequence)

    def certify_startup(self, parent, prior, turn_id, profile, observed):
        with self._state:
            if not observed or self.startup_completion(parent, prior, turn_id, profile) != observed:
                return False
            self._turns[turn_id].ready_boundary = True
            return True

    def consumed_completion(self, turn):
        with self._state:
            if self.writer_for(self._thread, turn) == "completion" and self._active_turn == turn:
                self._unclaimed = 0

    def return_origin(self, turn):
        with self._state:
            if not self.admitted_turn(self._thread, turn):
                raise ManagedTransportError("Original writer changed.")
            return self._turns[turn].origin

    def wake_observed(self, original, resumed):
        with self._state:
            start = self._turns.get(original)
            end = self._turns.get(resumed)
            return bool(
                start
                and start.admitted
                and start.completed
                and end
                and end.completed
                and end.spontaneous
                and end.writer is None
                and end.origin == original
                and start.sequence < end.sequence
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
                    if (
                        turn.writer is None
                        and turn.spontaneous
                        and self._turn_opening is None
                        and not self._turn_responses
                        and params.get("tool") == "harness_wait"
                        and isinstance(params.get("arguments"), dict)
                        and params["arguments"].get("action") == "report"
                        and call_id in turn.calls
                        and turn.calls[call_id] == _tool_identity(params)
                    ):
                        # Only a report can enter this restricted turn. The mailbox authenticates
                        # native history and first inspection before granting any further work.
                        turn.writer = "completion"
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
