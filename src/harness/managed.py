"""Root mailbox operations on a launcher-owned Codex terminal connection."""

import fcntl
import json
import os
import re
import selectors
import socket
import sqlite3
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

from . import dispatch, domains, mail, store, terminal_settings
from .actor import ActorUnavailable
from .managed_policy import RootPermissions, runtime_controls

TOOL = "harness_mail"
MODE = "managed-root-mail"
ENDPOINT_PREFIX = "managed-mail:"
DISCONNECTED = "managed-mail:disconnected"
WRITABLE_HANDLER_LIMIT = (
    "Codex children inherit a writable root's filesystem access. "
    "Launch the writable root without --delegate-mail and delegate on a read-only peer."
)
_FIELDS = {
    "list": (set(), set()),
    "coordinate": ({"body"}, set()),
    "send": ({"to", "body", "id"}, {"kind", "reply_to", "expires"}),
    "claim": ({"id"}, set()),
    "pickup": ({"id"}, set()),
    "read": ({"claim_id"}, set()),
    "ack": ({"claim_id"}, {"disposition"}),
    "checkpoint": (set(), set()),
}
TOOL_SPEC = {
    "type": "function",
    "name": TOOL,
    "description": (
        "Use your root's durable peer mailbox. Send text with to, body and a stable unique id. "
        "Use pickup with an id to claim and read its body in one call. Ack its claim_id after handling. "
        "A reply uses send with reply_to set to the original message id. "
        "Local expires is a Unix second string. Enrolled bridge requests use coordinate. "
        "Use link:<grant UUID> for linked teams or seat:<alias> for explicit logical mail. "
        'For enrolled lanes use coordinate with a JSON body, starting with {"op":"status"}.'
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [action for action in _FIELDS if action != "checkpoint"],
            },
            **{
                name: {"type": "string"}
                for name in (
                    "to",
                    "body",
                    "id",
                    "kind",
                    "reply_to",
                    "claim_id",
                    "disposition",
                    "expires",
                )
            },
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}


def availability(report):
    if not report["native_launch_available"]:
        return report.get("launch_problem") or "Codex unavailable"
    if sys.platform != "darwin":
        return "Managed Codex requires macOS kernel peer identity."
    if not re.fullmatch(
        r"\d+\.\d+\.\d+(?:[-+.][A-Za-z0-9.-]+)?", report.get("cli_version") or ""
    ) or not report.get("cli_path"):
        return "Managed Codex requires an identified installed executable."
    return None


def _arguments(args):
    if not isinstance(args, dict) or not all(isinstance(v, str) for v in args.values()):
        raise ValueError("Mailbox arguments must be text fields.")
    action = args.get("action")
    if action not in _FIELDS:
        raise ValueError("Choose a supported mailbox action.")
    required, optional = _FIELDS[action]
    provided = args.keys() - {"action"}
    if required - provided or provided - (required | optional):
        raise ValueError(f"Unexpected or missing fields for mailbox {action}.")
    if "expires" in args and (
        not re.fullmatch("[1-9][0-9]{0,11}", args["expires"]) or args["to"].startswith("link:")
    ):
        raise ValueError("Supply local Unix seconds or use the original link expiry.")
    return action


def _signal(db, envelope, window=None):
    """Send an untrusted hint after publication. Only a ledger-backed ID is actionable."""
    if envelope["status"] != "pending":
        return
    window = window or mail.MailWindow()
    row = db.execute(
        "SELECT endpoint FROM generations WHERE lineage=? AND epoch=? AND phase='active'",
        (envelope["recipient"], envelope["recipient_epoch"]),
    ).fetchone()
    if row:
        window.limit(envelope.get("expires"), envelope.get("created"))
        signal_endpoint(row["endpoint"], envelope["id"])


def signal_endpoint(endpoint, hint):
    if not (endpoint or "").startswith(ENDPOINT_PREFIX):
        return
    path = Path(endpoint[len(ENDPOINT_PREFIX) :])
    if (
        path.name != "inbox"
        or not path.parent.name.startswith("harness-mail-")
        or path.parent.parent != Path("/tmp")
    ):
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
            sender.setblocking(False)
            sender.sendto(hint.encode("ascii"), os.fspath(path))
    except OSError:
        pass  # A disconnected or backlogged peer can pick up the durable envelope.


class ManagedMailbox:
    def __init__(
        self,
        deployment,
        reservation,
        alias,
        worktree,
        spec,
        endpoint,
        previous=None,
        *,
        start_settings=None,
        permissions=None,
        on_writer=None,
    ):
        self.deployment = deployment
        self.reservation = reservation
        self.replacement = None
        self.rollover = None
        self.controllers = {}
        self.bridge_port = None
        self.boundary = None
        self.alias = alias
        self.worktree = worktree
        self.spec = spec
        self.permissions = permissions or RootPermissions.for_generation(
            worktree, reservation, spec
        )
        self.start_settings = start_settings or (spec.get("model"), spec.get("effort"))
        self.endpoint = endpoint
        self.previous = previous
        self.resolving_limitation = None
        self.selected_root = self.permissions
        self.connection_receipt = None
        self.refused_domain_revision = None
        self.preference_refusal = None
        self.startup_children = []
        self.on_writer = on_writer
        self.transport = None
        self.root = None
        self.thread = None
        self.active_turn = None
        self.peer_notice_deferred = False
        self.turn_started = None
        self.usage = None
        self._resume_usage = None
        self.lock = threading.RLock()
        self.job_returns = None
        if spec.get("managed_wait_reviewer"):
            from .managed_wait import WaitEnrollment

            self.job_returns = WaitEnrollment(self)
        self.graph = None
        if spec.get("managed_graph") is True:
            from .managed_graph import ManagedGraph

            self.graph = ManagedGraph(self)

    def connect(self):
        return store.connect(self.deployment.directory, self.deployment.id)

    @contextmanager
    def opening_dispatch(self):
        """Order native work on an opening writer against operator domain confirmations."""
        if self.root is not None:
            yield
            return
        from .managed_transport import ManagedTransportError

        # Operator saves take the exclusive deployment lock. Hold its shared side
        # through the native write, never through the reply or a human input wait.
        with ExitStack() as stack:
            try:
                db = stack.enter_context(
                    store.connect(self.deployment.directory, self.deployment.id, readonly=True)
                )
                revision = domains.desired(db)["revision"]
                access = self.connection_receipt.get("repository_access")
                if access and access["revision"] and not self.previous:
                    from .repository_access import selected

                    if (
                        selected(db, access["configuration"], self.alias)["revision"]
                        != access["revision"]
                    ):
                        raise ManagedTransportError(
                            "Seat repository access changed before first admission."
                        )
            except (OSError, sqlite3.Error, ValueError, store.UnresolvedEffect) as error:
                raise ManagedTransportError(
                    "Cannot verify team domains before native work."
                ) from error
            if self.root is None and revision != self.connection_receipt["domain_revision"]:
                self.refused_domain_revision = revision
                raise ManagedTransportError("Team domains changed before native work. Reconnect.")
            yield

    def startup_issue(self, reason):
        lineage, epoch = self.reservation["lineage"], self.reservation["epoch"]
        try:
            with self.connect() as db, store.transaction(db):
                pending = db.execute(
                    """SELECT 1 FROM launch_intents WHERE id=? AND lineage=? AND epoch=?
                    AND phase='attempted'""",
                    (self.reservation["intent"], lineage, epoch),
                ).fetchone()
                if pending:
                    store.event(db, "managed-startup-refused", lineage, epoch, {"reason": reason})
        except (OSError, ValueError, sqlite3.Error):
            # Diagnostics do not decide enrollment or release a reservation.
            return

    def started(self, result):
        thread = result.get("thread") or {}
        if (
            self.thread is not None
            or not isinstance(thread.get("id"), str)
            or not thread["id"]
            or self.previous
            and self.previous.thread != thread["id"]
            or thread.get("parentThreadId")
            or thread.get("cwd") != str(self.worktree)
            or (result.get("model"), result.get("reasoningEffort")) != self.start_settings
            or not self.selected_root.matches_start(result)
            or result.get("approvalPolicy") != "on-request"
        ):
            raise ActorUnavailable("Codex did not attest the requested managed root and policy.")
        self.thread = thread["id"]

    def _bind_writer(self, db, thread, policy):
        with store.transaction(db):
            if self.previous:
                mail._actor(db, self.previous)
                changed = db.execute(
                    """UPDATE generations SET endpoint=?,policy=? WHERE lineage=? AND epoch=?
                    AND native_thread=? AND endpoint LIKE 'managed-mail:%'""",
                    (
                        self.endpoint,
                        store.encoded(policy),
                        self.previous.lineage,
                        self.previous.epoch,
                        thread,
                    ),
                ).rowcount
                if changed != 1:
                    raise store.StateConflict("This generation lost its managed enrollment.")
                store.event(
                    db,
                    "managed-reconnected",
                    self.previous.lineage,
                    self.previous.epoch,
                    {},
                )
                root = self.previous
            else:
                if self.replacement:
                    from . import managed_refresh

                    managed_refresh.activate(db, self, policy)
                else:
                    store.bind_in_transaction(
                        db,
                        self.reservation,
                        parent=thread,
                        endpoint=self.endpoint,
                        policy=policy,
                        children=self.startup_children,
                    )
                root = mail.Root(self.reservation["lineage"], self.reservation["epoch"], thread)
            if self.connection_receipt is not None:
                requested = self.connection_receipt.get("domain_revision", 0)
                access = self.connection_receipt.get("repository_access")
                if access and access["revision"] and not self.previous:
                    from .repository_access import selected

                    if (
                        selected(db, access["configuration"], self.alias)["revision"]
                        != access["revision"]
                    ):
                        raise store.StateConflict("The seat access changed during first admission.")
                if requested != domains.desired(db)["revision"]:
                    raise store.StateConflict(
                        "Team domains changed during writer admission. Reconnect."
                    )
                if requested or self.connection_receipt.get("repository_access"):
                    self.connection_receipt["domain_profiles"] = {
                        **self.transport.domain_profiles,
                        thread: ":read-only"
                        if self.selected_root.narrowed
                        else self.selected_root.name,
                    }
                store.event(
                    db,
                    "codex-writer-admitted",
                    root.lineage,
                    root.epoch,
                    {
                        **self.connection_receipt,
                        "thread": thread,
                        "endpoint": self.endpoint,
                    },
                )
        return root

    def admitted(self, thread, turn):
        with self.lock:
            if thread != self.thread:
                raise ActorUnavailable("Unrecognized managed thread.")
            first = self.root is None
            if first:
                if self.transport.writer_for(thread, turn) != (
                    "refresh" if self.replacement else "terminal"
                ):
                    raise ActorUnavailable("The original interactive turn has not been verified.")
                policy = {
                    **self.permissions.binding(),
                    "approval": "on-request",
                    "actor_mode": MODE,
                }
                with self.connect() as db:
                    self.root = self._bind_writer(db, thread, policy)
                binding = {
                    "lineage": self.root.lineage,
                    "epoch": self.root.epoch,
                    "thread": self.root.thread,
                    "endpoint": self.endpoint,
                }
                self._record_root_settings(thread)
                if self.resolving_limitation:
                    self.preference(
                        "limitation",
                        {
                            "state": "resolved",
                            "operation": "model/list",
                            "prior_revision": self.resolving_limitation["revision"],
                            "requested": self.resolving_limitation["requested"],
                            "confirmed": {
                                "model": self.start_settings[0],
                                "effort": self.start_settings[1],
                                **self.transport.tier_choice(),
                            },
                            "reason": "Receiving root verified the effective choice on its first admitted turn.",
                        },
                    )
                with self.connect() as db:
                    permission = terminal_settings.latest(
                        db, self.root.lineage, self.root.epoch, thread, "permission"
                    )
                if permission:
                    self.preference(
                        "permission",
                        {
                            **{k: permission[k] for k in ("mode", "scope")},
                            "requested": ":read-only"
                            if self.selected_root.narrowed
                            else self.selected_root.name,
                            "state": "verified",
                            "effective": ":read-only"
                            if self.selected_root.narrowed
                            else self.selected_root.name,
                            "native_profile": self.selected_root.name,
                            "domain_revision": self.permissions.domain_revision,
                        },
                    )
                from .managed_usage import ManagedUsage

                try:
                    self.usage = ManagedUsage.open(
                        self.deployment.directory,
                        self.alias,
                        self.root,
                        fresh=self.previous is None,
                    )
                    if self.usage is not None and self._resume_usage is not None:
                        self.usage.recorder.observe(thread, None, self._resume_usage)
                except (ValueError, OSError, sqlite3.Error):
                    self._close_usage()
                finally:
                    self._resume_usage = None
            if self.job_returns is not None:
                self.job_returns.sessions.admitted(turn)
            self.active_turn = turn
            self.turn_started = time.monotonic()
            if first and self.previous is not None:
                from . import peer_links

                if peer_links.configured(self.deployment):
                    signal_endpoint(self.endpoint, "@peer-mail")
            if self.usage is not None:
                try:
                    stamp = None if first else self.transport.usage_turn_stamp(thread, turn)
                    if first or stamp is not None:
                        self.usage.turn_started(turn, stamp=stamp)
                except (ValueError, OSError, sqlite3.Error):
                    self._close_usage()

        # The native reader processes settings notifications under this mailbox's
        # lock. It must be free to deliver them before the name/readback replies.
        if first and self.on_writer is not None:
            self.on_writer(binding)

    def _record_root_settings(self, thread):
        root = self.root
        if root is None or thread != root.thread:
            return
        settings = self.transport.root_settings(thread)
        if not settings or not all(isinstance(value, str) and value for value in settings):
            return
        with self.connect() as db, store.transaction(db):
            owned = db.execute(
                """SELECT o.model,o.effort FROM lineages l JOIN generations g
                ON g.lineage=l.id AND g.epoch=l.epoch LEFT JOIN observed_settings o
                ON o.lineage=g.lineage AND o.epoch=g.epoch
                WHERE l.id=? AND l.retired=0 AND g.epoch=? AND g.native_thread=?
                AND g.phase='active' AND g.endpoint=?""",
                (root.lineage, root.epoch, root.thread, self.endpoint),
            ).fetchone()
            if owned is None:
                return
            if hasattr(self.transport, "tier_choice"):
                value = {
                    "scope": "thread",
                    "launch_model": self.spec.get("model"),
                    "launch_effort": self.spec.get("effort"),
                    "state": "verified",
                    "model": settings[0],
                    "effort": settings[1],
                    **self.transport.tier_choice(),
                    **self.preference_origin(),
                }
                prior = terminal_settings.latest(db, root.lineage, root.epoch, thread, "thread")
                if any(prior.get(k) != v or k not in prior for k, v in value.items()):
                    terminal_settings.record(db, root, "thread", value)
            recorded = (
                tuple(owned)
                if owned["model"] is not None
                else (self.spec.get("model"), self.spec.get("effort"))
            )
            if settings == recorded:
                return
            db.execute(
                """INSERT INTO observed_settings VALUES(?,?,?,?,?) ON CONFLICT(lineage,epoch)
                DO UPDATE SET model=excluded.model,effort=excluded.effort,receipt=excluded.receipt""",
                (root.lineage, root.epoch, *settings, store.new_id()),
            )
            store.event(
                db,
                "model-observed",
                root.lineage,
                root.epoch,
                {"model": settings[0], "effort": settings[1]},
            )

    def preference(self, kind, detail):
        # The original seat lock outlives this transport. A late callback must
        # still match the bound endpoint before it can change a preference.
        with self.lock:
            root = self.root
            if root is None or root.thread != self.thread:
                raise ActorUnavailable(
                    "Complete initial root enrollment before saving preferences."
                )
            with self.connect() as db, store.transaction(db):
                owned = db.execute(
                    "SELECT 1 FROM generations WHERE lineage=? AND epoch=? AND native_thread=? AND endpoint=? AND phase='active'",
                    (root.lineage, root.epoch, root.thread, self.endpoint),
                ).fetchone()
                if not owned:
                    raise ActorUnavailable("The preference belongs to a disconnected writer.")
                terminal_settings.record(db, root, kind, {**detail, **self.preference_origin()})

    def preference_origin(self):
        receipt = self.connection_receipt or {}
        return {
            "attempt": receipt.get("attempt"),
            "worker_sha256": (receipt.get("build") or {}).get("entry_sha256"),
        }

    def _close_usage(self, stamp=None):
        with self.lock:
            monitor, self.usage = self.usage, None
        if monitor is not None:
            try:
                monitor.close(clean=stamp is not None, stamp=stamp)
            except (ValueError, OSError, sqlite3.Error):
                pass

    def _usage_timing_open(self):
        monitor = self.usage
        return monitor is not None and monitor.recorder.timing_open

    def disconnected(self):
        self._close_usage()
        if self.rollover:
            return
        if self.root is None:
            stopped = getattr(self.transport, "stopped_frontend", lambda: None)()
            if not isinstance(stopped, dict):
                stopped = None
            if stopped and self.connection_receipt:
                with self.connect() as db, store.transaction(db):
                    store.event(
                        db,
                        "codex-frontend-stopped",
                        self.reservation["lineage"],
                        self.reservation["epoch"],
                        {
                            "attempt": self.connection_receipt["attempt"],
                            "build": self.connection_receipt["build"],
                            "thread": self.previous.thread if self.previous else self.thread,
                            "writer_pid": os.getpid(),
                            "frontend": stopped,
                            "opening_proof": self.transport.stopped_opening_proof(),
                        },
                    )
            if (
                self.previous
                and self.transport
                and (self.refused_domain_revision is not None or self.preference_refusal or stopped)
            ):
                self._record_refused_opening(stopped)
            return
        with self.connect() as db, store.transaction(db):
            changed = db.execute(
                "UPDATE generations SET endpoint=? WHERE lineage=? AND epoch=? AND endpoint=?",
                (DISCONNECTED, self.root.lineage, self.root.epoch, self.endpoint),
            ).rowcount
            if changed:
                store.event(db, "managed-disconnected", self.root.lineage, self.root.epoch, {})

    def _record_refused_opening(self, stopped=None):
        # ExitStack has closed the transport and still holds the original lineage lock.
        proof = self.transport.stopped_opening_proof()
        if proof not in ("no-protected-write", "verified-family-restore") or (
            self.preference_refusal and proof != "no-protected-write"
        ):
            return
        detail = {
            "attempt": self.connection_receipt["attempt"],
            "thread": self.previous.thread,
            "desired_revision": self.refused_domain_revision,
            "selected_revision": self.connection_receipt["domain_revision"],
            "proof": proof,
        }
        if stopped:
            detail.update(
                frontend_stop=stopped,
                build=self.connection_receipt["build"],
                writer_pid=os.getpid(),
            )
        if self.preference_refusal:
            detail["preference_refusal"] = self.preference_refusal
        if proof == "verified-family-restore":
            detail["domain_profiles"] = dict(self.transport.domain_profiles)
        with self.connect() as db, store.transaction(db):
            store.event(
                db,
                "codex-writer-opening-refused",
                self.previous.lineage,
                self.previous.epoch,
                detail,
            )

    def event(self, row, stamp=None):
        if (
            self.root is not None
            and self.connection_receipt
            and (
                self.connection_receipt.get("domain_revision")
                or self.connection_receipt.get("repository_access")
            )
        ):
            domains.observe_actor(self, row)
        if self.job_returns is not None:
            self.job_returns.observe(row)
        params = row.get("params") or {}
        if (
            self.previous is not None
            and self.root is None
            and row.get("method") == "thread/tokenUsage/updated"
            and params.get("threadId") == self.previous.thread
        ):
            # A cold server can replay the old counter before the interactive writer is joined.
            # Retain only numeric fields in memory until the original root is verified.
            from .usage import TOKEN_FIELDS

            snapshot = (params.get("tokenUsage") or {}).get("total")
            if isinstance(snapshot, dict):
                self._resume_usage = {
                    k: snapshot[k] for k in TOKEN_FIELDS if type(snapshot.get(k)) is int
                }
        monitor = self.usage
        if monitor is not None and stamp is not False:
            try:
                monitor.event(
                    row.get("method"), params, self.transport, stamp=stamp, timed=stamp is not None
                )
            except (ValueError, OSError, sqlite3.Error):
                # An incomplete observation ends this interval. The next attach baselines anew.
                self._close_usage()
        if params.get("threadId") != self.thread:
            return
        if row.get("method") in ("thread/settings/updated", "harness/root-tier-confirmed"):
            with self.lock:
                self._record_root_settings(self.thread)
        elif row.get("method") == "turn/completed":
            turn = params.get("turn") or {}
            if not self.active_turn:
                from .wake import startup_boundary

                if startup_boundary(self, turn):
                    self.boundary = turn["id"]
                    if self.graph is not None:
                        self.graph.finished_turn(turn)
                return
            with self.lock:
                if turn.get("id") != self.active_turn:
                    return
                self.active_turn = None
                self.turn_started = None
                if self.peer_notice_deferred:
                    signal_endpoint(self.endpoint, "@peer-mail")
                if self.usage is not None and stamp is not False:
                    try:
                        self.usage.turn_completed(turn["id"], stamp=stamp, timed=stamp is not None)
                    except (ValueError, OSError, sqlite3.Error):
                        self._close_usage()
            self.boundary = turn["id"] if turn.get("status") == "completed" else None
            if getattr(self.transport, "refresh_frozen", False):
                signal_endpoint(self.endpoint, "@refresh")
            else:
                if (
                    self.graph is not None
                    and self.transport.writer_for(self.thread, turn["id"]) != "completion"
                ):
                    self.graph.finished_turn(turn)
                if self.spec.get("managed_startup_roles"):
                    signal_endpoint(self.endpoint, "@refresh")

    def tool(self, params):
        try:
            with self.lock:
                root = self.root
            if (
                root is None
                or getattr(self.transport, "refresh_frozen", False)
                or params.get("threadId") != root.thread
                or params.get("namespace") not in (None, "functions")
                or not self.transport.admitted_turn(root.thread, params.get("turnId"))
            ):
                raise ActorUnavailable("Mailbox access requires this root's current managed turn.")
            if self.job_returns and self.spec.get("wait_policy"):
                from . import waits

                with self.connect() as db:
                    pending = waits.open_for(db, root)
                action = (
                    (params.get("arguments") or {}).get("action")
                    if isinstance(params.get("arguments"), dict)
                    else None
                )
                if pending and params.get("tool") != "harness_wait":
                    raise ActorUnavailable("Inspect the original WAIT before other work.")
                if self.transport.writer_for(root.thread, params["turnId"]) == "completion" and (
                    params.get("tool") != "harness_wait"
                    or not (
                        action == "report"
                        and pending
                        or action == "prepare"
                        and not pending
                        and self.job_returns.reconciled
                        == (params["turnId"], params["arguments"].get("handle"))
                    )
                ):
                    raise ActorUnavailable(
                        "Completion turns are reserved for original job inspection."
                    )
            if params.get("tool") == "harness_family" and self.spec.get("family"):
                from . import managed_family

                result = managed_family.operate(self, root, params)
            elif params.get("tool") == TOOL:
                window = mail.MailWindow()
                with window.release(), ExitStack() as handoff:
                    result = self.operate(
                        root, params.get("arguments"), window=window, handoff=handoff
                    )
                    return {
                        "success": True,
                        "contentItems": [{"type": "inputText", "text": store.encoded(result)}],
                    }
            elif self.job_returns is not None and params.get("tool") == "harness_wait":
                args = params.get("arguments")
                if (
                    isinstance(args, dict)
                    and set(args) == {"action", "cycle"}
                    and args["action"] == "withdraw"
                ):
                    from .waits import withdraw

                    with self.connect() as db:
                        row = withdraw(db, root, args["cycle"])
                    self.job_returns.stop_timer(args["cycle"])
                    result = {
                        "cycle": row["id"],
                        "phase": row["phase"],
                        "attempt_reserved": bool(row["pushed"]),
                    }
                elif isinstance(args, dict) and args.get("action") in ("report", "close"):
                    result = self.job_returns.report(root, params["turnId"], args)
                else:
                    result = self.job_returns.prepare(root, params["turnId"], args)
            elif self.graph is not None and params.get("tool") == "harness_graph":
                result = self.graph.finish(root, params["turnId"], params.get("arguments"))
            else:
                raise ActorUnavailable("This tool is unavailable to the current managed root.")
            return {
                "success": True,
                "contentItems": [{"type": "inputText", "text": store.encoded(result)}],
            }
        except (ValueError, ActorUnavailable, store.UnresolvedEffect) as exc:
            return {"success": False, "contentItems": [{"type": "inputText", "text": str(exc)}]}

    def operate(self, root, args, *, window=None, handoff=None):
        action = _arguments(args)
        if action == "send" and getattr(self, "bridge_port", None):
            raise store.StateConflict("Use the enrolled bridge for peer messages.")
        if action == "coordinate":
            from . import lanes

            try:
                context = self._peer_context(root)
                request = json.loads(args["body"])
                if isinstance(request, dict) and request.get("op") == "bridge":
                    from .bridge_gateway import managed_request

                    return managed_request(self, root, request, handoff=handoff)
                if isinstance(request, dict) and request.get("op") in (
                    "process-register",
                    "process-status",
                ):
                    from . import process_lease

                    return process_lease.operate(self, context[1], request)
                if (
                    isinstance(request, dict)
                    and request.get("op") == "service"
                    and getattr(self, "bridge_port", None)
                ):
                    from . import peer_links, services

                    with self.connect() as db:
                        peer_links.verify_actor(db, context[1])
                        return services.operate(db, context[1], request, require_enrollment=True)
                if getattr(self, "bridge_port", None) and self.bridge_port.binding.sidecar:
                    raise store.StateConflict("Independent sidecars do not join lane coordination.")
                if isinstance(request, dict) and request.get("op") == "delegate":
                    return lanes.prepare_delegate(self, root, request)
                return lanes.operate(*context, request)
            except (OSError, KeyError, TypeError, OverflowError, sqlite3.Error):
                raise store.StateConflict(
                    "Check coordination scope, authentication and original receipts before proceeding."
                ) from None
        if action == "list":
            with self.connect() as db, store.transaction(db):
                mail._actor(db, root)
                local = mail.inbox(db, self.alias)
            from . import peer_links

            if not peer_links.configured(self.deployment):
                return local
            from . import peer_mail

            external = peer_mail.inbox(*self._peer_context(root))
            return sorted(local + external, key=lambda item: item["created"], reverse=True)[:100]
        if action == "send" and args["to"].startswith("link:"):
            from . import peer_mail

            return peer_mail.publish(
                *self._peer_context(root),
                args["to"].removeprefix("link:"),
                message_id=args["id"],
                body=args["body"],
                kind=args.get("kind", "message"),
                reply_to=args.get("reply_to"),
                signal=signal_endpoint,
            )
        if (action in {"claim", "pickup"} and args["id"].startswith("peer:")) or (
            action in {"read", "ack"} and args["claim_id"].startswith("peer-claim:")
        ):
            from . import peer_mail

            return peer_mail.operate(*self._peer_context(root), args)
        window = window or mail.MailWindow()
        with window.release(), self.connect() as db:
            if action == "checkpoint":
                if not self.spec.get("managed_mail_handlers") or self.turn_started is None:
                    raise store.StateConflict("This terminal has no active delegated mail grant.")
                from .managed_delegation import checkpoint

                return checkpoint(
                    db,
                    root,
                    self.spec,
                    time.monotonic() - self.turn_started,
                    self.transport,
                    reconnected=self.previous is not None,
                )
            if action == "send":
                result = mail.publish(
                    db,
                    self.deployment.directory,
                    root,
                    to=args["to"]
                    if args["to"].startswith(("seat:", "generation:"))
                    else "generation:" + args["to"],
                    kind=args.get("kind", "message"),
                    body=args["body"],
                    message_id=args["id"],
                    reply_to=args.get("reply_to"),
                    expires=int(args["expires"]) if "expires" in args else None,
                    window=window,
                )
                _signal(db, result, window)
                return result
            if action in {"claim", "pickup"}:
                claim = mail.claim(
                    db,
                    root,
                    args["id"],
                    resume_owned=True,
                    read_from=self.deployment.directory if action == "pickup" else None,
                    window=window,
                )
                if claim is None:
                    raise store.StateConflict(
                        "This item has no available claim for the current root."
                    )
                result = {"id": claim["message"], "claim_id": claim["claim"]}
                if action == "pickup":
                    result["body"] = claim["body"]
                return result
            if action == "read":
                return {
                    "body": mail.read_claim(
                        db,
                        self.deployment.directory,
                        root,
                        root.thread,
                        args["claim_id"],
                        window=window,
                    )
                }
            return mail.acknowledge(
                db,
                root,
                root.thread,
                args["claim_id"],
                disposition=args.get("disposition", "handled"),
                window=window,
            )

    def _peer_context(self, root):
        from . import discovery, peer_links

        repo = discovery.for_seat(discovery.discover(self.worktree), self.alias)
        if discovery.deployment_for(repo) != self.deployment:
            raise store.StateConflict("This worktree no longer belongs to the calling deployment.")
        return repo, peer_links.Actor(root.lineage, root.epoch, root.thread, self.endpoint)

    def child_tool(self, params, participant):
        from .managed_delegation import binding, child_guard

        try:
            root = self.root
            if (
                self.job_returns is not None
                and root is not None
                and params.get("tool") == "harness_wait"
            ):
                result = self.job_returns.child_due(params, participant)
                return {
                    "success": True,
                    "contentItems": [{"type": "inputText", "text": store.encoded(result)}],
                }
            if (
                root is None
                or params.get("threadId") != participant.get("child")
                or params.get("tool") != TOOL
            ):
                raise ActorUnavailable("The child is outside this managed mailbox.")
            args = params.get("arguments")
            action = _arguments(args)
            if action == "send" and args["to"].startswith("bridge:"):
                from .bridge_gateway import delegated

                result = delegated(self, root, participant, args)
                return {
                    "success": True,
                    "contentItems": [{"type": "inputText", "text": store.encoded(result)}],
                }
            if action == "send":
                from . import lanes

                if getattr(self, "bridge_port", None):
                    raise store.StateConflict("Use the original bridge assignment.")
                result = lanes.delegated(self, root, participant, args)
                return {
                    "success": True,
                    "contentItems": [{"type": "inputText", "text": store.encoded(result)}],
                }
            if action not in ("read", "ack"):
                raise ActorUnavailable(
                    "This child can read or acknowledge its own assigned claims."
                )
            child = binding(root, self.spec, participant)

            def verify(db):
                child_guard(
                    db, root, child, open_claim_id=args["claim_id"] if action == "read" else None
                )

            window = mail.MailWindow()
            with window.release(), self.connect() as db:
                if action == "read":
                    result = {
                        "body": mail.read_claim(
                            db,
                            self.deployment.directory,
                            root,
                            child.child_id,
                            args["claim_id"],
                            verify_owner=verify,
                            window=window,
                        )
                    }
                else:
                    result = mail.acknowledge(
                        db,
                        root,
                        child.child_id,
                        args["claim_id"],
                        disposition=args.get("disposition", "handled"),
                        verify_owner=verify,
                        window=window,
                    )
            with window.release():
                return {
                    "success": True,
                    "contentItems": [{"type": "inputText", "text": store.encoded(result)}],
                }
        except (ValueError, ActorUnavailable, store.UnresolvedEffect) as exc:
            return {"success": False, "contentItems": [{"type": "inputText", "text": str(exc)}]}

    def receive(self, message_id):
        if message_id == "@refresh":
            from .managed_refresh import handle

            handle(self)
            return
        if getattr(self.transport, "refresh_frozen", False):
            return
        if message_id == "@graph" and self.graph is not None:
            self.graph.check()
            return
        with self.lock:
            root, turn = self.root, self.active_turn
        if root is not None and (message_id.startswith("peer:") or message_id == "@peer-mail"):
            from . import peer_notice

            repo, actor = self._peer_context(root)
            scan = message_id == "@peer-mail"
            candidates = peer_notice.pending(self.deployment, actor) if scan else (message_id,)
            for candidate in candidates:
                try:
                    result = peer_notice.receive(
                        repo, actor, candidate, turn, self.request_notice, inbox_first=True
                    )
                except (ValueError, OSError, store.UnresolvedEffect, sqlite3.Error):
                    if scan:
                        continue  # A stale source must not hide a different sender.
                    raise
                if result.reservation is not None or result.outcome == dispatch.NoticeOutcome.HELD:
                    with self.lock:
                        self.peer_notice_deferred = True
                    return
            if scan:
                with self.lock:
                    self.peer_notice_deferred = False
            return
        if root is None or not mail.TOKEN.fullmatch(message_id):
            return
        with self.connect() as db:
            row = db.execute(
                """SELECT m.sender,m.sender_epoch,g.native_thread FROM messages m
                JOIN generations g ON g.lineage=m.sender AND g.epoch=m.sender_epoch
                WHERE m.id=? AND m.recipient=? AND m.status='pending'""",
                (message_id, root.lineage),
            ).fetchone()
        if row is None or not row["native_thread"]:
            return
        origin = mail.Root(row["sender"], row["sender_epoch"], row["native_thread"])
        state = dispatch.EndpointState.BUSY if turn is not None else dispatch.EndpointState.IDLE
        endpoint = dispatch.NoticeEndpoint(root.thread, root.epoch, state, turn)
        channel = dispatch.PeerChannel(endpoint, self.request_notice)
        mail.attempt_notice(self.connect, origin, message_id, endpoint, sender=channel.send)

    def request_notice(self, method, params):
        from .managed_transport import ManagedRPCError

        try:
            return self.transport.request(method, params, timeout=5)
        except ManagedRPCError as exc:
            if exc.stale_turn:
                raise dispatch.PeerInputRefused() from exc
            raise


def _listen(mailbox, listener, stop, presence=None):
    with selectors.DefaultSelector() as events:
        events.register(listener, selectors.EVENT_READ)
        events.register(stop, selectors.EVENT_READ)
        if presence is not None:
            events.register(presence, selectors.EVENT_READ)
        while True:
            ready = events.select()
            if any(key.fileobj is stop for key, _ in ready):
                return
            if presence is not None and any(key.fileobj is presence for key, _ in ready):
                from .presence import answer

                answer(presence, mailbox)
                if not any(key.fileobj is listener for key, _ in ready):
                    continue
            data = listener.recv(512)
            if len(data) > 128 or not data.isascii():
                continue
            try:
                mailbox.receive(data.decode("ascii"))
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                # The durable item survives a racing change of owner or an uncertain native receipt.
                continue


def run(
    deployment,
    reservation,
    alias,
    worktree,
    spec,
    argv,
    *,
    previous=None,
    on_writer=None,
    permission_pin=None,
    controllers=None,
    bridge_port=None,
):
    from .managed_transport import ManagedTransportError

    try:
        result = _run_session(
            deployment,
            reservation,
            alias,
            worktree,
            spec,
            argv,
            previous,
            on_writer,
            permission_pin,
            **({"controllers": controllers} if controllers else {}),
            **({"bridge_port": bridge_port} if bridge_port else {}),
        )
        while isinstance(result, ManagedMailbox):
            from . import managed_refresh

            owner = result
            try:
                op, spec = managed_refresh.released(owner)
                result = _run_session(
                    deployment,
                    op["reservation"],
                    alias,
                    worktree,
                    spec,
                    [spec["provider_build"]["entry"]],
                    None,
                    on_writer,
                    replacement=op,
                    controllers=owner.controllers,
                )
            except Exception as error:
                managed_refresh.failure(owner, error)
                raise
        return result
    except ManagedTransportError as error:
        raise store.UnresolvedEffect(f"Managed terminal connection stopped: {error}") from error


def _resume_settings(deployment, previous, defaults, *, binding, permission_grant=None):
    """Resolve the original generation after taking its managed seat lock."""
    with store.connect(deployment.directory, deployment.id, readonly=True) as db:
        row = db.execute(
            """SELECT g.endpoint,g.policy,o.model,o.effort FROM lineages l JOIN generations g
            ON g.lineage=l.id AND g.epoch=l.epoch LEFT JOIN observed_settings o
            ON o.lineage=g.lineage AND o.epoch=g.epoch
            WHERE l.id=? AND l.retired=0 AND g.epoch=? AND g.native_thread=? AND g.phase='active'""",
            (previous.lineage, previous.epoch, previous.thread),
        ).fetchone()
    if row is None or not (row["endpoint"] or "").startswith(ENDPOINT_PREFIX):
        raise store.StateConflict("This seat has no current managed generation to resume.")
    policy = json.loads(row["policy"] or "{}")
    authorized_change = (
        permission_grant is not None
        and row["endpoint"] == DISCONNECTED
        and permission_grant["thread"] == previous.thread
        and permission_grant["from"] == policy
        and permission_grant["to"] == binding
    )
    if not authorized_change and (
        not isinstance(policy, dict) or any(policy.get(k) != v for k, v in binding.items())
    ):
        raise store.StateConflict(
            "The managed permission profile differs from the original binding."
        )
    return (row["model"], row["effort"]) if row["model"] is not None else defaults


@contextmanager
def seat_lock(directory, lineage):
    store.private_dir(directory)
    fd = os.open(
        directory / f"managed-{lineage}.lock", os.O_NOFOLLOW | os.O_RDWR | os.O_CREAT, 0o600
    )
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise store.StateConflict(
                "The original managed terminal still owns this seat."
            ) from error
        yield
    finally:
        os.close(fd)


def _run_session(
    deployment,
    reservation,
    alias,
    worktree,
    spec,
    argv,
    previous,
    on_writer,
    permission_pin=None,
    *,
    replacement=None,
    controllers=None,
    bridge_port=None,
):
    from . import codex_compat, development, host
    from .managed_transport import ManagedTransport

    control_dirs = ()
    if spec.get("managed_workspace_write") is True:
        if spec.get("managed_mail_handlers"):
            raise store.StateConflict(WRITABLE_HANDLER_LIMIT)
        from .discovery import discover

        repo = discover(worktree)

    with ExitStack() as stack:
        stack.enter_context(seat_lock(deployment.directory, reservation["lineage"]))
        if replacement:
            from . import managed_refresh

            managed_refresh.validate_name(replacement)
            with store.connect(deployment.directory, deployment.id, readonly=True) as db:
                from . import lifecycle, refresh

                lifecycle._candidate(db, refresh.root_of(replacement["proof"]), reservation)
                if (
                    refresh.latest(db, reservation["lineage"]) != replacement
                    or domains.desired(db) != replacement["pin"]["domains"]
                ):
                    raise store.StateConflict("Refresh or domain choice changed after release.")
        grant = None
        dev_mode = spec.get("managed_development") is True
        if previous and spec.get("managed_workspace_write") is True:
            with store.connect(deployment.directory, deployment.id, readonly=True) as db:
                grant = development.latest(db, previous.lineage, previous.epoch)
                selection = terminal_settings.latest(
                    db, previous.lineage, previous.epoch, previous.thread, "permission"
                )
            if permission_pin is not None and permission_pin != store.fingerprint(
                store.encoded([grant, selection["revision"]] if selection else grant)
            ):
                raise store.StateConflict(
                    "The confirmed permission request changed before reconnect."
                )
            if grant:
                if (
                    grant["worktree"] != development.target_identity(repo)
                    or grant["thread"] != previous.thread
                ):
                    raise store.StateConflict("The development permission target changed.")
                dev_mode = grant["mode"] == "development"
                if "repository_access" in grant:
                    spec = {**spec, "repository_access": grant["repository_access"]}
        prior = retained = reason = None
        if previous:
            from .launch import resume_hosts

            build, retained, reason = resume_hosts(deployment, reservation)
            if reason != spec.get("_retained_reason"):
                raise store.StateConflict("Codex availability changed before reconnect.")
        else:
            report = host.host_report()
            build = host.codex_build(report)
        expected = spec.get("_connection_build", spec.get("provider_build"))
        if expected and build != expected:
            raise store.StateConflict("The selected Codex executable changed before startup.")
        if previous:
            from .managed_bootstrap import verify_saved_roles

            verify_saved_roles(deployment.directory, spec)
            prior = codex_compat.resume_origin(deployment, previous, spec)
            if "_fallback_build" in spec and spec["_fallback_build"] != retained:
                raise store.StateConflict("The retained option changed after the terminal preview.")
        with store.connect(deployment.directory, deployment.id, readonly=True) as db:
            domain_policy = domains.desired(db)
            prefs = (
                terminal_settings.report(db, previous.lineage, previous.epoch, previous.thread)
                if previous
                else {}
            )
        try:
            build, compatibility, fallback = codex_compat.choose(
                deployment.directory,
                build,
                spec,
                previous,
                prior,
                development=dev_mode,
                allowed_fallback=retained,
                retained_reason=reason,
                **(
                    {"network_domains": True}
                    if (
                        domain_policy["domains"]
                        or (spec.get("repository_access") or {}).get("domains")
                    )
                    and spec.get("managed_workspace_write")
                    else {}
                ),
            )
        except codex_compat.Incompatible as error:
            from .launch import LaunchUnavailable

            raise LaunchUnavailable(codex_compat.explain(error, retained or prior)) from error
        if fallback:
            print(f"Using retained Codex {build['version']}: {fallback}", file=sys.stderr)
        argv = [build["entry"], *argv[1:]]
        if spec.get("managed_workspace_write") is True:
            control_dirs = runtime_controls(worktree, argv[0], repo.common_dir)
        if dev_mode:
            if deployment.directory.resolve().is_relative_to(worktree):
                raise store.StateConflict(
                    "Keep private deployment state outside the development checkout."
                )
        permissions = RootPermissions.for_generation(
            worktree, reservation, spec, control_dirs=control_dirs, development=dev_mode
        )
        if domain_policy["revision"] or spec.get("repository_access"):
            if deployment.directory.resolve().is_relative_to(worktree):
                raise store.StateConflict("Team network state must be outside the writer worktree.")
            if permissions.name != ":read-only":
                with store.connect(deployment.directory, deployment.id, readonly=True) as db:
                    prior_profiles = domains.prior_profiles(db, reservation)
                permissions = permissions.with_domains(
                    domain_policy["revision"], domain_policy["domains"], prior_profiles
                )
        permissions = permissions.for_seat(spec.get("repository_access"))
        if spec.get("repository_access") and previous and permissions.name != ":read-only":
            from dataclasses import replace

            if grant and "repository_access" in grant and grant.get("from", {}).get("profile"):
                prior_profiles.add((previous.thread, grant["from"]["profile"]))
            permissions = replace(permissions, prior_actor_profiles=tuple(prior_profiles))
        if replacement:
            from dataclasses import replace

            # The native profile name changes with the epoch. Compare the full
            # workspace policy under the old identity before any native launch.
            old = replacement["pin"]["policy"]
            normalized = replace(permissions, name=old["profile"], base_name=None)
            if {
                "approval": "on-request",
                "actor_mode": MODE,
                **normalized.binding(),
            } != old or build != replacement["pin"]["build"]:
                raise store.StateConflict("The saved refresh permission scope or host changed.")
        if grant and grant["to"] != permissions.binding():
            raise store.StateConflict("The authorized permission scope changed before reconnect.")
        resume_id = previous.thread if previous else None
        if spec.get("fork") and previous is None:
            from .forks import claim_adoption

            with store.connect(deployment.directory, deployment.id) as db:
                reservation, resume_id = claim_adoption(db, reservation)
            argv = [argv[0], "resume", *argv[1:-2], resume_id, "--", argv[-1]]
        settings = spec["model"], spec["effort"]
        if previous:
            settings = _resume_settings(
                deployment,
                previous,
                settings,
                binding=permissions.binding(),
                permission_grant=grant,
            )
        restore_settings = settings
        thread_choice = replacement["pin"]["settings"] if replacement else prefs.get("thread", {})
        tier = thread_choice.get("serviceTier")
        if not previous and not resume_id and "serviceTier" not in thread_choice:
            tier = spec.get("service_tier")
        substitute = spec.get("_substitute")
        if substitute:
            if not previous or prefs.get("limitation", {}).get("state") != "unavailable":
                raise store.StateConflict(
                    "Use the root terminal picker unless a receiving worker reported an unavailable choice."
                )
            settings = substitute.get("model", settings[0]), substitute.get("effort", settings[1])
            tier = substitute.get("serviceTier", tier)
            if tier == "inherit":
                tier = None
            if (
                not terminal_settings.model_id(settings[0])
                or settings[1] not in terminal_settings.EFFORTS
                or tier not in terminal_settings.TIERS
            ):
                raise ValueError("Invalid managed preference substitution.")
        if previous:
            argv = [
                *argv[:2],
                "--model",
                settings[0],
                "--config",
                f"model_reasoning_effort={json.dumps(settings[1])}",
                *argv[2:],
            ]
        directory = stack.enter_context(
            tempfile.TemporaryDirectory(prefix="harness-mail-", dir="/tmp")
        )
        path = Path(directory) / "inbox"
        listener = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
        listener.bind(str(path))

        def bound_writer(binding):
            # Called after the writer is bound, with the lineage lock still held.
            from .host import title_current_tty

            display = on_writer(binding) if on_writer is not None else None
            if display is None:
                try:
                    display = "requested" if title_current_tty(spec["role"]) else "unverified"
                except OSError:
                    display = "unverified"
            try:
                renamed = transport.name_bound_thread(binding["thread"], spec["role"])
            except (OSError, RuntimeError, ValueError):
                renamed = False
            with store.connect(deployment.directory, deployment.id) as db, store.transaction(db):
                store.event(
                    db,
                    "managed-role-title",
                    binding["lineage"],
                    binding["epoch"],
                    {
                        "thread": binding["thread"],
                        "role": spec["role"],
                        "terminal": display or "unverified",
                        "native_name": "verified" if renamed else "unverified",
                    },
                )

        mailbox = ManagedMailbox(
            deployment,
            reservation,
            alias,
            worktree,
            spec,
            ENDPOINT_PREFIX + str(path),
            previous,
            start_settings=settings,
            permissions=permissions,
            on_writer=bound_writer,
        )
        mailbox.replacement = replacement
        mailbox.bridge_port = (
            bridge_port  # Re-enroll after refresh. Never inherit a predecessor's port.
        )
        # Only an in-process host adapter can supply a qualified job controller.
        # Never import controller code from a project or a client request.
        mailbox.controllers = {
            k: v
            for k, v in (controllers or {}).items()
            if v.controller_id == k
            and v.confined is True
            and v.fenced is True
            and callable(getattr(v, "fence", None))
            and callable(getattr(v, "inspect", None))
        }
        if previous and not controllers:
            from . import process_lease

            with store.connect(deployment.directory, deployment.id, readonly=True) as db:
                lease = process_lease.load(db, previous.lineage)
                if lease:
                    mailbox.controllers[lease.controller_id] = lease
        stack.callback(mailbox.disconnected)
        options = {}
        spec_tool = TOOL_SPEC
        if (
            spec.get("managed_startup_roles")
            or spec.get("managed_mail_handlers")
            or mailbox.job_returns is not None
        ):
            import copy

            from .managed_delegation import role_files

            options = {
                "settings": ("multi_agent_v2", "multi_agent_v2_dynamic_tools"),
                "role_files": role_files(deployment.directory, directory, spec),
                "on_child_tool": mailbox.child_tool,
            }
        if spec.get("wait_policy") == "auto":
            options["single_level"] = True
        if spec.get("managed_mail_handlers"):
            spec_tool = copy.deepcopy(TOOL_SPEC)
            spec_tool["inputSchema"]["properties"]["action"]["enum"].append("checkpoint")
            spec_tool["description"] += (
                " At an existing work boundary, a root can checkpoint to assign due mail to an "
                "available enrolled handler. Use the returned slot for a native follow-up carrying "
                "the claim IDs. A child can only read or acknowledge its assigned claims."
            )
        attempt = {
            "attempt": store.new_id(),
            "build": build,
            "compatibility": compatibility,
            "refresh_v1": True,
            "refresh_controllers": sorted(mailbox.controllers),
        }
        attempt.update(
            domain_revision=domain_policy["revision"],
            writer_pid=os.getpid(),
            thread=previous.thread if previous else None,
        )
        if spec.get("repository_access"):
            access = spec["repository_access"]
            attempt.update(repository_access_revision=access["revision"], repository_access=access)
        if fallback:
            attempt["fallback_reason"] = fallback
        with store.connect(deployment.directory, deployment.id) as db, store.transaction(db):
            store.event(
                db, "codex-writer-opening", reservation["lineage"], reservation["epoch"], attempt
            )
        mailbox.connection_receipt = attempt
        transport_type = ManagedTransport
        if spec.get("managed_startup_roles"):
            from . import managed_bootstrap as bootstrap

            transport_type = bootstrap.FamilyTransport
        transport = stack.enter_context(
            transport_type(
                argv[0],
                worktree,
                on_event=mailbox.event,
                on_tool=mailbox.tool,
                on_admitted=mailbox.admitted,
                opening_dispatch=mailbox.opening_dispatch,
                root_permissions=mailbox.permissions,
                restore_profile=bool(previous or spec.get("managed_startup_roles")),
                executable_digest=build["entry_sha256"],
                usage_enabled=mailbox._usage_timing_open,
                on_startup_issue=mailbox.startup_issue
                if not previous and not spec.get("fork")
                else None,
                **options,
            )
        )
        mailbox.transport = transport
        subscription = None
        from . import wake

        if spec.get("wait_policy"):
            transport.wake_options = wake.options(transport, spec)
            if previous and transport.wake_options:
                # A READY proof cannot be carried across a private writer restart.
                transport.wake_options = {wake.OVERRIDE: False}
        if replacement or (not resume_id and tier is not None):
            terminal_settings.verify_available(transport, settings, tier)
        if previous:
            try:
                terminal_settings.verify_available(transport, settings, tier)
            except terminal_settings.Unavailable as failure:
                mailbox.preference_refusal = "model/list"
                with mailbox.connect() as db, store.transaction(db):
                    terminal_settings.record(
                        db,
                        previous,
                        "limitation",
                        {
                            "state": "unavailable",
                            "reason": str(failure),
                            "operation": "model/list",
                            "requested": {
                                "model": settings[0],
                                "effort": settings[1],
                                "serviceTier": tier,
                            },
                            **mailbox.preference_origin(),
                        },
                    )
                raise store.StateConflict(str(failure)) from failure
        if spec.get("fork") and previous is None:
            from . import fork_native

            origin = spec["fork"]
            try:
                fork_native.verify_destination(
                    transport, origin["thread"], origin["turn"], origin["tag"], spec, resume_id
                )
            except fork_native.NativeForkError as error:
                raise store.UnresolvedEffect(
                    f"First adoption requires the unused fork at the saved cutoff. {error}"
                ) from error
        if previous:
            transport.receiving_settings = restore_settings
            if prefs.get("limitation", {}).get("state") == "unavailable":
                mailbox.resolving_limitation = prefs["limitation"]
        transport.on_preference = mailbox.preference
        transport.preference_ready = lambda: mailbox.root is not None
        selection = prefs.get("permission", {})
        selected_root = None
        if selection:
            if selection.get("mode") == "read-only":
                selected_root = permissions.read_only_root()
                if not transport.narrow_attested:
                    mailbox.preference_refusal = "permissions"
                    raise store.StateConflict(
                        "The receiver cannot verify the read-only profile and its protected paths."
                    )
            elif selection.get("mode") == "enrolled":
                selected_root = permissions
            else:
                raise store.StateConflict("Unverified previous permission selection.")
            mailbox.selected_root = selected_root
        tools = [spec_tool]
        if spec.get("family"):
            from . import managed_family

            tools.append(managed_family.TOOL_SPEC)
        if mailbox.job_returns is not None:
            from .managed_wait import TOOL_SPEC as wait_tool

            tools.append(wait_tool)
        if mailbox.graph is not None:
            from .managed_graph import TOOL_SPEC as graph_tool

            tools.append(graph_tool)
        start_params = {
            "cwd": str(worktree),
            "model": settings[0],
            "config": {"model_reasoning_effort": settings[1]},
            "ephemeral": False,
            "approvalPolicy": "on-request",
            "dynamicTools": tools,
        }
        if (
            tier is not None
            or "serviceTier" in thread_choice
            or (substitute and "serviceTier" in substitute)
        ):
            start_params["serviceTier"] = tier
        if spec.get("managed_startup_roles"):
            demand = []
            if previous:
                with mailbox.connect() as db:
                    demand = bootstrap.demand_children(db, previous)
                    saved = db.execute(
                        """SELECT detail FROM events WHERE lineage=? AND epoch=?
                        AND kind='managed-family-progress' ORDER BY seq DESC LIMIT 1""",
                        (previous.lineage, previous.epoch),
                    ).fetchone()
                receipt = json.loads(saved["detail"]) if saved else {}
                if receipt.get("stage") != "verified" or receipt.get("root") != resume_id:
                    raise store.UnresolvedEffect("Reconcile the original managed startup family.")
                mailbox.startup_children = receipt["children"]
                if spec.get("wait_policy"):
                    wake.exclusive(
                        transport,
                        [resume_id, *(r["child"] for r in mailbox.startup_children + demand)],
                    )
            else:
                if resume_id:
                    raise store.StateConflict(
                        "A fork requires independent original-family evidence."
                    )
                role = spec["role"]
                instructions = (
                    deployment.directory / "role-snapshots" / spec["role_revision"] / (role + ".md")
                )
                text = instructions.read_text()
                if store.fingerprint(text) != spec["instruction_digests"][role]:
                    raise store.StateConflict("The root instruction snapshot changed.")

                def record(stage, detail):
                    bootstrap.journal(
                        deployment.directory, deployment.id, reservation, stage, detail
                    )

                if spec.get("wait_policy") in {"auto", "open"}:
                    from . import hybrid

                    text += "\n" + hybrid.guidance() + " " + hybrid.ASSIGN
                with bootstrap.SetupTransport(
                    argv[0],
                    worktree,
                    target=permissions,
                    opening_dispatch=mailbox.opening_dispatch,
                    role_files=options["role_files"],
                    executable_digest=build["entry_sha256"],
                ) as setup:
                    resume_id, mailbox.startup_children = bootstrap.family(
                        setup, spec, record, start_params, permissions, text
                    )
                argv = [argv[0], "resume", "--cd", str(worktree), resume_id]
            bootstrap.verify(
                transport,
                resume_id,
                {**spec, "model": restore_settings[0], "effort": restore_settings[1]},
                mailbox.startup_children,
                permissions,
                receiving=True,
                demand=demand,
                **({"selected_root": selected_root} if selected_root is not None else {}),
                **(
                    {"verify_prior_revision": True}
                    if previous and (permissions.domain_revision or spec.get("repository_access"))
                    else {}
                ),
            )
        elif previous:
            from .managed_bootstrap import verify_legacy_children

            if (
                spec.get("wait_policy") in {"auto", "open"}
                and transport.wake_options == {wake.OVERRIDE: False}
                and spec.get("managed_wait_reviewer")
                and [s for s, slot in spec["slots"].items() if slot["activation"] == "startup"]
                == ["reviewer"]
            ):
                subscription = wake.ReceivingSubscription(
                    mailbox, stack, path, build["entry_sha256"]
                )
            observed = verify_legacy_children(
                transport,
                previous,
                spec,
                deployment.directory,
                deployment.id,
                permissions,
                root_settings=restore_settings,
                **({"subscription": subscription} if subscription else {}),
                **({"selected_root": selected_root} if selected_root is not None else {}),
            )
            attempt["observed_startup_children"] = observed
            if spec.get("managed_wait_reviewer"):
                # The receiving transport reauthenticates this exact spawn and boot turn
                # at WAIT preparation, before binding a child or reserving a return.
                mailbox.startup_children = [row for row in observed if row["slot"] == "reviewer"]
        if selected_root is not None:
            transport.root_permissions = selected_root
        if previous:
            transport.family_restored()
        if replacement:
            # Native restoration selects the attested mixed profiles before any
            # frontend can attach. Only verification may start the first turn.
            transport.refresh_frozen = True
            transport.on_refresh_start = lambda: signal_endpoint(mailbox.endpoint, "@refresh")
        reader, closer = socket.socketpair()
        stack.enter_context(reader)
        stack.enter_context(closer)
        presence = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        presence.bind(str(path.with_name("presence")))
        presence.listen(4)
        worker = threading.Thread(
            target=_listen, args=(mailbox, listener, reader, presence), daemon=True
        )
        worker.start()
        try:
            extra = {"resume_thread_id": resume_id} if resume_id else {}
            code = transport.run_new_tui(
                argv=argv,
                start_params=start_params,
                on_started=subscription.started if subscription else mailbox.started,
                **extra,
            )
            if code == 0 and mailbox.root is not None:
                transport.finish_usage(mailbox._close_usage)
        finally:
            closer.sendall(b"x")
            worker.join()
        if mailbox.rollover:
            return mailbox
        if code or mailbox.root is None:
            raise store.UnresolvedEffect(
                "Managed terminal stopped before a verified clean exit. Inspect harness status."
            )
    return {
        "alias": alias,
        "actor_mode": MODE,
        "wake_mode": "guarded-dispatch"
        if mailbox.job_returns is not None and not spec.get("wait_policy")
        else "manual",
        "terminal_exit": code,
    }
