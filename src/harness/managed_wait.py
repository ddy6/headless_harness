"""Resolve a running shell handle on the original managed turn."""

import json
import threading
import time

from . import hybrid, mail, native_return, return_clock, store, waits
from .managed_transport import GraphTurnBusy


class ParentSessions:
    """Keep only original-turn identifiers while an opted-in root can assign a WAIT."""

    def __init__(self):
        self.turn = None
        self.items = {}

    def admitted(self, turn):
        if self.turn != turn:
            self.turn = turn
            self.items.clear()

    def observe(self, thread, row):
        params = row.get("params") or {}
        if params.get("threadId") != thread or self.turn is None:
            return
        method = row.get("method")
        if method == "turn/completed" and (params.get("turn") or {}).get("id") == self.turn:
            self.turn = None
            self.items.clear()
            return
        if params.get("turnId") != self.turn or method not in {"item/started", "item/completed"}:
            return
        item = params.get("item") or {}
        if item.get("type") != "commandExecution":
            return
        handle, item_id = item.get("processId"), item.get("id")
        if not (
            isinstance(handle, str)
            and handle.isascii()
            and handle.isdecimal()
            and len(handle) <= 32
            and isinstance(item_id, str)
            and 0 < len(item_id) <= 256
        ):
            return
        if method == "item/completed":
            # A duplicate or reused handle stays ambiguous for the rest of the turn.
            if self.items.get(handle) == item_id:
                self.items[handle] = None
        elif handle in self.items and self.items[handle] != item_id:
            self.items[handle] = None
        elif len(self.items) < 256:
            self.items[handle] = item_id

    def running(self, transport, parent, turn, handle):
        if not isinstance(handle, str) or self.turn != turn or not self.items.get(handle):
            raise store.StateConflict("This handle was not observed on the original managed turn.")
        item = self.items[handle]
        if not transport.admitted_turn(parent, turn):
            raise store.StateConflict("The original managed turn has ended.")
        params = {"threadId": parent}
        cursors = set()
        while True:
            page = transport.request("thread/backgroundTerminals/list", params)
            rows = page.get("data") if isinstance(page, dict) else None
            if not isinstance(rows, list):
                raise store.StateConflict("Missing native background session evidence.")
            found = [
                row for row in rows if isinstance(row, dict) and row.get("processId") == handle
            ]
            if found:
                if (
                    len(found) == 1
                    and found[0].get("itemId") == item
                    and self.turn == turn
                    and self.items.get(handle) == item
                    and transport.admitted_turn(parent, turn)
                ):
                    return waits.OwnedResult(parent, "session", handle, "running")
                break
            cursor = page.get("nextCursor")
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                break
            cursors.add(cursor)
            params = {"threadId": parent, "cursor": cursor}
        raise store.StateConflict("Cannot match this handle to its original live command.")


def _endpoint(db, root):
    mail._actor(db, root)
    return db.execute(
        "SELECT endpoint FROM generations WHERE lineage=? AND epoch=? AND native_thread=?",
        (root.lineage, root.epoch, root.thread),
    ).fetchone()["endpoint"]


class ManagedReturn:
    """One newly assigned WAIT on its original managed connection."""

    def __init__(self, root, child, boundary, endpoint, transport, packet):
        self.root, self.child, self.boundary = root, child, boundary
        self.endpoint, self.lifetime = endpoint, transport.lifetime
        self.cycle, self.handle = packet["id"], packet["job"]

    @classmethod
    def prepare(
        cls,
        connect,
        sessions,
        transport,
        *,
        root,
        child,
        turn,
        handle,
        due,
        clock,
        cutoff=None,
        deployment=None,
        continuation=None,
        mode=hybrid.GUARDED,
        origin=None,
    ):
        result = sessions.running(transport, root.thread, turn, handle)
        with connect() as db:
            endpoint = _endpoint(db, root)
            if not transport.admitted_turn(root.thread, turn):
                raise store.StateConflict("Original parent turn ended during WAIT preparation.")
            if deployment is not None:
                from . import peer_notice

                attempt = peer_notice.unsettled(deployment, root, endpoint)
                if attempt is not None:
                    raise store.UnresolvedEffect(
                        f"Cross-team notice {attempt} has no settled delivery result for this parent."
                    )
            packet = waits.prepare(
                db,
                root,
                child,
                result,
                clock=clock.clock_source,
                boot=clock.boot_id,
                deadline=due,
                expires=cutoff,
                continuation=continuation,
                delivery=native_return.delivery(
                    mode, turn, sessions.items[handle], clock.monotonic_ns
                )
                if mode in (hybrid.OPEN, hybrid.NATIVE)
                else None,
            )
            grant = cls(root, child, turn, endpoint, transport, packet)
            grant.mode = mode
            if mode in (hybrid.NATIVE, hybrid.OPEN):
                grant.origin, grant.start = origin, clock.monotonic_ns
                grant.timer_turn = None
                grant.stop = threading.Event()
                grant.seal = native_return.sealed(packet)
            return grant

    def due(self, connect, transport, *, caller, cycle, assignment_receipt, read_clock):
        if getattr(self, "mode", hybrid.GUARDED) != hybrid.GUARDED:
            raise store.StateConflict("This cycle cannot dispatch a guarded turn.")
        if (caller, cycle) != (self.child, self.cycle) or transport.lifetime is not self.lifetime:
            raise store.StateConflict("This callback does not own the original WAIT.")
        with connect() as db:
            row = waits._bound(db, self.root, self.cycle)
            if row["assignment"] is None:
                waits.assigned(db, self.root, self.cycle, self.child, assignment_receipt)
                row = waits.packet(db, self.cycle)
            if row["assignment"] != assignment_receipt:
                raise store.StateConflict("Reconcile the original WAIT assignment receipt.")
            if row["phase"] in {"withdrawn", "closed"}:
                return return_clock.ReturnResult(return_clock.ReturnDisposition.CLOSED)
            if row["phase"] != "armed":
                raise store.StateConflict("Reconcile the original WAIT and receipt.")
            try:
                stamp = read_clock()
                if (
                    not isinstance(stamp, return_clock.ClockReading)
                    or type(stamp.monotonic_ns) is not int
                    or stamp.monotonic_ns < 0
                ):
                    raise ValueError("Missing clock")
            except Exception:
                outcome = return_clock.ReturnDisposition.CLOCK_UNAVAILABLE
                waits.finish(db, self.root, self.cycle, caller, outcome)
                return return_clock.ReturnResult(outcome)
            if (stamp.clock_source, stamp.boot_id) != (row["clock"], row["boot"]):
                outcome = return_clock.ReturnDisposition.CLOCK_CHANGED
                waits.finish(db, self.root, self.cycle, caller, outcome)
                return return_clock.ReturnResult(outcome)
            if (stamp.clock_source, stamp.boot_id) == (
                row["clock"],
                row["boot"],
            ) and stamp.monotonic_ns < row["deadline"]:
                raise store.StateConflict("The original reviewer check is not due yet.")

        def observed(cycle, *, timeout_ms):
            with connect() as db:
                endpoint = _endpoint(db, self.root)
            if endpoint != self.endpoint:
                state = return_clock.ParentState.STALE
            elif transport.idle_after(self.root.thread, self.boundary):
                state = return_clock.ParentState.IDLE
            else:
                state = return_clock.ParentState.BUSY
            return return_clock.ParentCheck(
                self.root.thread, self.root.lineage, self.root.epoch, state, endpoint
            )

        def submit(cycle, observation):
            with connect() as db:
                endpoint = _endpoint(db, self.root)
                current = waits._bound(db, self.root, self.cycle)
                if (
                    endpoint != self.endpoint
                    or observation.endpoint != self.endpoint
                    or current["phase"] != "push-unknown"
                    or current["owner"] != self.child
                    or current["job"] != self.handle
                    or current["turn"]
                    or current["pushed"] != 1
                ):
                    return return_clock.PushReceipt(return_clock.PushState.STALE)

                def eligible():
                    stamp = read_clock()
                    return waits._due(
                        current, self.child, stamp.clock_source, stamp.boot_id, stamp.monotonic_ns
                    )

                prompt = (
                    f"Return for WAIT {self.cycle}. Inspect your original shell session {self.handle} "
                    "as your first tool action using write_stdin with empty input. Then call harness_wait "
                    f"with action report, cycle {self.cycle}, handle {self.handle} as a string, "
                    "and the observed status (running, completed, failed or cancelled)."
                )
                if waits._current(db, self.root).get("family"):
                    from .native_poll import source

                    prompt += " Use exactly this functions.exec body for that poll. " + source(
                        self.handle
                    )
                try:
                    ticket = transport.begin_idle_turn(
                        self.boundary,
                        {
                            "threadId": self.root.thread,
                            "clientUserMessageId": self.cycle,
                            "input": [{"type": "text", "text": prompt}],
                        },
                        eligible=eligible,
                    )
                except GraphTurnBusy:
                    return return_clock.PushReceipt(return_clock.PushState.BUSY)
                if ticket is None:
                    return return_clock.PushReceipt(return_clock.PushState.STALE)
            # A missing response remains a consumed, unknown effect. No replay on timeout.
            result = transport.finish_idle_turn(*ticket)
            turn = result["turn"]["id"]
            return return_clock.PushReceipt(
                return_clock.PushState.DELIVERED, turn, native_turn=turn
            )

        return waits.run_cycle(
            connect,
            self.root,
            self.cycle,
            self.child,
            read_clock=read_clock,
            sleep=self._early_clock,
            check_parent=observed,
            send_guarded=submit,
        )

    @staticmethod
    def _early_clock(_):
        # The assigned reviewer owns its timer. A regressed clock cannot start a broker timer.
        raise store.StateConflict("The reviewer's previously due clock changed.")


TOOL = "harness_wait"
TOOL_SPEC = {
    "type": "function",
    "name": TOOL,
    "description": (
        "For a running shell returned by this root, prepare with its handle and due_in_seconds. "
        "For an enrolled lane producer include lane and use 120, 300 then 600 seconds, reconciling each return first. "
        "Use only the returned route. For a timer give its exact assignment once via followup_task, "
        "end the native turn or wait_agent once for open mode. The reviewer calls timer once and returns its final text. "
        "For guarded mode assign due once and end the turn. "
        "Only the assigned owner may call due after its assigned time. Withdraw ends automatic eligibility. "
        "When an explicit sibling is available and due returns parent-busy without a push, the reviewer may offer once, "
        "then send one native followup_task to that sibling to accept before due. Never retry or reroute an attempted send. "
        "For approved families, close a withdrawn unsent return after first polling the original handle. "
        "After polling the original handle first, the returned root can report its observed status."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "prepare",
                    "timer",
                    "due",
                    "withdraw",
                    "report",
                    "offer",
                    "accept",
                    "close",
                ],
            },
            "handle": {"type": "string"},
            "cycle": {"type": "string"},
            "status": {"type": "string", "enum": ["running", "completed", "failed", "cancelled"]},
            "lane": {"type": "string"},
            "due_in_seconds": {"type": "integer", "minimum": 0},
            "latest_dispatch_in_seconds": {"type": "integer", "minimum": 0},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}


class WaitEnrollment:
    def __init__(self, mailbox):
        self.mailbox = mailbox
        self.sessions = ParentSessions()
        self.grant = None
        self.reviewer = None
        self.assignment_item = None
        self.ambiguous = False
        self.boot = None
        self.reconciled = None
        self.communicator = None
        self.offer_turn = None

    def clock(self):
        if (
            self.boot is None
            or getattr(self.mailbox, "spec", {}).get("family")
            or getattr(self.mailbox, "spec", {}).get("wait_policy")
        ):
            import subprocess
            from uuid import UUID

            # Managed native enrollment is currently qualified only on macOS.
            try:
                value = subprocess.check_output(
                    ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"], text=True, timeout=3
                ).strip()
                self.boot = str(UUID(value))
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                raise store.StateConflict(
                    "No verified boot clock. Keep the job with the original parent."
                ) from exc
        return return_clock.ClockReading("monotonic_ns", self.boot, time.monotonic_ns())

    def observe(self, row):
        thread = self.mailbox.thread
        self.sessions.observe(thread, row)
        p = row.get("params") or {}
        if not self.grant or p.get("threadId") != thread or p.get("turnId") != self.grant.boundary:
            return
        item = p.get("item") or {}
        if (
            row.get("method") in {"item/started", "item/completed"}
            and item.get("type") == "subAgentActivity"
            and item.get("kind") == "interacted"
            and item.get("agentThreadId") == self.grant.child
        ):
            ident = item.get("id")
            if (
                not isinstance(ident, str)
                or not ident
                or len(ident) > 256
                or self.assignment_item not in (None, ident)
            ):
                self.ambiguous = True
            else:
                self.assignment_item = ident

    def prepare(self, root, turn, args):
        from .managed_delegation import _bind_ready, binding

        if (
            not isinstance(args, dict)
            or args.get("action") != "prepare"
            or set(args)
            - {"action", "handle", "due_in_seconds", "latest_dispatch_in_seconds", "lane"}
        ):
            raise ValueError("Invalid original-job assignment.")
        delay, cutoff = args.get("due_in_seconds"), args.get("latest_dispatch_in_seconds")
        if (
            type(delay) is not int
            or delay < 0
            or (cutoff is not None and (type(cutoff) is not int or cutoff <= delay))
        ):
            raise ValueError(
                "Supply a nonnegative due time and any later optional dispatch cutoff."
            )
        box = self.mailbox
        spec = box.spec
        profile = spec["managed_wait_reviewer"]
        original = [r for r in getattr(box, "startup_children", ()) if r["slot"] == "reviewer"]
        if box.previous is not None and len(original) != 1:
            raise store.StateConflict(
                "The original enrolled reviewer has no unique startup receipt."
            )
        policy = spec.get("family", {})
        if policy:
            if cutoff is None:
                cutoff = delay + 120
            if policy["transfer"]:
                original += [r for r in box.startup_children if r["slot"] == "copilot"]
        if "lane" in args and getattr(box, "bridge_port", None) and box.bridge_port.binding.sidecar:
            raise store.StateConflict("A sidecar has no lane producer.")
        observations = (
            box.transport.ready_participants(original)
            if original
            else box.transport.ready_participants()
        )
        candidates = [
            p
            for p in observations
            if p.get("profile") == profile
            and (not original or p.get("child") == original[0]["child"])
        ]
        if len(candidates) != 1:
            raise store.StateConflict("The pinned original reviewer has not reported READY.")
        communicator = None
        if policy.get("transfer"):
            matches = [
                p
                for p in observations
                if p["profile"] == spec["managed_startup_roles"]["copilot"]
                and any(r["child"] == p["child"] and r["slot"] == "copilot" for r in original)
            ]
            if len(matches) != 1 or matches[0]["child"] == candidates[0]["child"]:
                raise store.StateConflict(
                    "The original read-only communicator route is not verified."
                )
            communicator = matches[0]
        reviewer = candidates[0]
        verified = binding(root, spec, reviewer, wait_reviewer=True)
        child = verified.child_id
        with box.connect() as db:
            if waits.open_for(db, root):
                raise store.StateConflict("Inspect the outstanding WAIT before assigning another.")
            if spec.get("managed_mail_handlers", {}).get("reviewer") == profile:
                _bind_ready(db, root, spec, [reviewer])
            with store.transaction(db):
                actor = mail._actor(db, root)
                if json.loads(actor["spec"]).get("managed_wait_reviewer") != profile:
                    raise store.StateConflict(
                        "The original generation did not enroll this reviewer."
                    )
                slot = spec["slots"]["reviewer"]
                current = db.execute(
                    "SELECT * FROM child_bindings WHERE lineage=? AND epoch=? AND slot='reviewer' AND ordinal=0",
                    (root.lineage, root.epoch),
                ).fetchone()
                if current is None:
                    store.bind_child_in_transaction(
                        db,
                        root.lineage,
                        root.epoch,
                        root.thread,
                        {
                            "parent": root.thread,
                            "child": child,
                            "slot": "reviewer",
                            "ordinal": 0,
                            **{k: slot[k] for k in ("role", "model", "effort")},
                            "duties": ["wait-owner"],
                        },
                    )
                elif (
                    current["parent"] != root.thread
                    or current["child"] != child
                    or any(current[k] != slot[k] for k in ("role", "model", "effort"))
                ):
                    raise store.StateConflict("The original reviewer binding has changed.")
                else:
                    db.execute(
                        "INSERT OR IGNORE INTO child_duties VALUES(?,?)", (child, "wait-owner")
                    )
        from . import wake

        mode = wake.route(box, reviewer)
        origin = None
        if mode != hybrid.GUARDED:
            hybrid.record(box, mode)
            if mode == hybrid.MANUAL:
                raise store.StateConflict(
                    "No qualified return. Keep the handle for manual inspection."
                )
            if mode == hybrid.OPEN and delay > 3300:
                raise store.StateConflict("Open wait exceeds its bound. Use manual inspection.")
            cutoff = cutoff if cutoff is not None else delay + 120
            if cutoff > 86400 or mode == hybrid.OPEN and cutoff > 3600:
                raise store.StateConflict("Timer exceeds its bound. Use manual inspection.")
            origin = box.transport.return_origin(turn)
        clock = self.clock()

        def after(seconds):
            return clock.monotonic_ns + seconds * return_clock.SECOND_NS

        continuation = None
        if "lane" in args:
            from . import lanes

            lanes.require(
                policy and isinstance(args.get("handle"), str),
                "An enrolled family and original handle are required.",
            )
            lane = lanes.token(args["lane"])
            with box.connect() as db:
                s = lanes.load(db)
                seat = mail._actor(db, root)["alias"]
                lanes.require(s and lane in s["cursors"], "Unknown coordination lane.")
                chain = s["cursors"][lane].get("cycles", {}).get(seat, [])
                if chain:
                    prior = waits._bound(db, root, chain[-1]["cycle"])
                    if (
                        prior["job"] == args["handle"]
                        and prior["phase"] == "closed"
                        and json.loads(prior["inspection"] or "{}").get("turn") == turn
                    ):
                        import copy

                        sessions = copy.copy(self.sessions)
                        sessions.items = {args["handle"]: chain[-1]["item"]}
                    else:
                        raise store.StateConflict("Reconcile the original running handle.")
                else:
                    sessions = self.sessions
                continuation = dict(
                    lane=lane,
                    turn=turn,
                    item=sessions.items.get(args["handle"]),
                    delay=delay,
                    cutoff=cutoff,
                )
        else:
            sessions = self.sessions
            if self.reconciled == (turn, args.get("handle")):
                import copy

                from . import lanes

                with box.connect() as db:
                    prior = native_return.current(db, self)
                    if (
                        not lanes._running_return(prior, turn)
                        or prior["original_child"] != child
                        or (prior["clock"], prior["boot"]) != (clock.clock_source, clock.boot_id)
                    ):
                        raise store.StateConflict("Inspect the original running handle first.")
                    sessions = copy.copy(self.sessions)
                    sessions.items = {prior["job"]: json.loads(prior["check_result"])["item"]}
        self.grant = ManagedReturn.prepare(
            box.connect,
            sessions,
            box.transport,
            root=root,
            child=child,
            turn=turn,
            handle=args.get("handle"),
            due=after(delay),
            clock=clock,
            cutoff=after(cutoff) if cutoff is not None else None,
            deployment=box.deployment,
            continuation=continuation,
            mode=mode,
            origin=origin,
        )
        self.reconciled = None
        self.reviewer = reviewer
        self.communicator = communicator
        self.offer_turn = None
        self.assignment_item = None
        self.ambiguous = False
        if mode in (hybrid.NATIVE, hybrid.OPEN):
            return {
                "mode": mode,
                "cycle": self.grant.cycle,
                "reviewer": reviewer["task_path"],
                "assignment": native_return.assignment(self.grant.cycle),
                "poll": self._poll_source(self.grant.handle),
                "allowance": 1,
                "due_ns": after(delay),
                "latest_dispatch_ns": after(cutoff),
                "next": "End turn immediately after followup_task."
                if mode == hybrid.NATIVE
                else "Use one interruptible wait_agent. Inspect only after matching final.",
                **(
                    {"timeout_ms": min(3600000, max(10000, cutoff * 1000))}
                    if mode == hybrid.OPEN
                    else {}
                ),
            }
        return {
            "cycle": self.grant.cycle,
            "reviewer": reviewer["task_path"],
            "original_handle": self.grant.handle,
            "parent": root.thread,
            "epoch": root.epoch,
            "clock": clock.clock_source,
            "boot": clock.boot_id,
            "due_ns": after(delay),
            "latest_dispatch_ns": after(cutoff) if cutoff is not None else None,
            "allowance": 1,
            **({"closeout_poll": self._poll_source(self.grant.handle)} if policy else {}),
            **({"sibling": self.communicator["task_path"]} if self.communicator else {}),
        }

    @staticmethod
    def _poll_source(handle):
        from .native_poll import source

        return source(handle)

    def report(self, root, turn, args):
        if set(args) != {"action", "cycle", "handle", "status"} or not all(
            isinstance(value, str) and 0 < len(value) <= 256 for value in args.values()
        ):
            raise ValueError("Supply the WAIT cycle, original handle and observed status.")
        box = self.mailbox
        if (
            args["action"] == "report"
            and self.grant
            and getattr(self.grant, "mode", hybrid.GUARDED) in {hybrid.NATIVE, hybrid.OPEN}
        ):
            result = native_return.close(self, turn, args)
            if args["status"] == "running":
                self.reconciled = (turn, args["handle"])
            if self.grant.mode == hybrid.NATIVE:
                box.transport.consumed_completion(turn)
            return result
        with box.connect() as db:
            close = args["action"] == "close"
            if (
                _endpoint(db, root) != box.endpoint
                or not box.transport.admitted_turn(root.thread, turn)
                or not close
                and box.transport.writer_for(root.thread, turn) != "controller"
            ):
                raise store.StateConflict("The report requires the original managed return turn.")
            result = waits.OwnedResult(root.thread, "session", args["handle"], args["status"])
            witness = None
            if box.spec.get("family") or box.spec.get("wait_policy"):
                from . import native_poll

                try:
                    witness = native_poll.verify(
                        root.thread, turn, result.reference, result.status, report=args
                    )
                except (OSError, KeyError, TypeError, ValueError) as exc:
                    raise store.StateConflict(
                        "Hold the original WAIT. First poll not verified."
                    ) from exc
            if close:
                with store.transaction(db):
                    row = waits._bound(db, root, args["cycle"])
                    if (
                        not witness
                        or box.spec.get("wait_policy")
                        and (
                            not self.grant
                            or self.grant.lifetime is not box.transport.lifetime
                            or self.grant.cycle != args["cycle"]
                            or box.transport.writer_for(root.thread, turn) != "terminal"
                            or native_return.sealed(row) != self.grant.seal
                        )
                        or row["pushed"]
                        or row["turn"]
                        or row["job"] != result.reference
                        or row["phase"] not in {"withdrawn", "awaiting-inspection"}
                    ):
                        raise store.StateConflict(
                            "Withdraw the unattempted return and inspect its own handle first."
                        )
                    return waits._close_inspection(db, root, row, result, turn, witness=witness)
            return waits.reported(db, root, args["cycle"], result, turn=turn, witness=witness)

    def stop_timer(self, cycle):
        if (
            self.grant
            and self.grant.cycle == cycle
            and self.grant.mode in (hybrid.OPEN, hybrid.NATIVE)
        ):
            self.grant.stop.set()

    def transfer(self, params, participant, action):
        box = self.mailbox
        grant = self.grant
        if (
            not grant
            or not self.communicator
            or self.ambiguous
            or not self.assignment_item
            or not box.spec.get("family", {}).get("transfer")
            or grant.lifetime is not box.transport.lifetime
            or params["arguments"] != {"action": action, "cycle": grant.cycle}
            or params["threadId"] != participant["child"]
            or params["turnId"] == participant["boot_turn"]
            or not all(
                isinstance(params.get(k), str) and 0 < len(params[k]) <= 256
                for k in ("turnId", "callId")
            )
        ):
            raise store.StateConflict("No verified original sibling route.")
        target = self.communicator["child"]
        with box.connect() as db:
            if _endpoint(db, grant.root) != grant.endpoint:
                raise store.StateConflict("Original writer changed.")
            row = waits._bound(db, grant.root, grant.cycle)
            stamp = self.clock()
            if (
                row["assignment"] != self.assignment_item
                or row["expires"] is None
                or not waits._due(
                    row, grant.child, stamp.clock_source, stamp.boot_id, stamp.monotonic_ns
                )
            ):
                raise store.StateConflict("No unexpired original return.")
            if action == "offer" and participant == self.reviewer:
                waits.offer_transfer(db, grant.root, grant.cycle, grant.child, target)
                self.offer_turn = params["turnId"]
                self.offer_call = params["callId"]
                return {
                    "cycle": grant.cycle,
                    "offer": self.communicator["task_path"],
                    "next": "Send this sibling one native follow-up to accept. Do not dispatch or repeat.",
                }
            if action == "accept" and participant == self.communicator and self.offer_turn:
                from .managed_transport import ManagedTransportError

                # An uncertain native acknowledgment cannot be tried a second time.
                offer_turn, self.offer_turn = self.offer_turn, None
                try:
                    history = box.transport._request(
                        "thread/read", {"threadId": grant.child, "includeTurns": True}
                    )["thread"]
                    (turn,) = [t for t in history["turns"] if t["id"] == offer_turn]
                    items = turn["items"]
                    (offer,) = [i for i in items if i.get("id") == self.offer_call]
                    (handoff,) = [
                        i
                        for i in items
                        if i["type"] == "subAgentActivity" and i.get("kind") == "interacted"
                    ]
                    if (
                        history["id"] != grant.child
                        or offer["type"] != "dynamicToolCall"
                        or offer.get("namespace") not in (None, "functions")
                        or offer["tool"] != "harness_wait"
                        or offer["arguments"] != {"action": "offer", "cycle": grant.cycle}
                        or offer.get("success") is not True
                        or offer.get("status", "completed") != "completed"
                        or offer.get("error") is not None
                        or handoff.get("error") is not None
                        or handoff.get("success", True) is not True
                        or handoff.get("status", "completed") != "completed"
                        or items.index(offer) >= items.index(handoff)
                        or handoff["agentThreadId"] != target
                        or not isinstance(handoff["id"], str)
                        or not handoff["id"]
                        or len({self.offer_call, handoff["id"], params["callId"]}) != 3
                        or sum(i.get("id") == handoff["id"] for i in items) != 1
                    ):
                        raise store.StateConflict(
                            "Unconfirmed original sibling handoff. Inspect with the parent."
                        )
                except (
                    KeyError,
                    TypeError,
                    ValueError,
                    AttributeError,
                    ManagedTransportError,
                ) as e:
                    raise store.StateConflict(
                        "Sibling handoff unresolved. Both senders held."
                    ) from e
                stamp = self.clock()
                waits.accept_transfer(
                    db,
                    grant.root,
                    grant.cycle,
                    target,
                    clock=stamp.clock_source,
                    boot=stamp.boot_id,
                    now=stamp.monotonic_ns,
                    receipt={
                        "item": handoff["id"],
                        "offer": self.offer_call,
                        "offer_turn": offer_turn,
                        "ack_turn": params["turnId"],
                        "ack": params["callId"],
                    },
                )
                grant.child = target
                self.reviewer = participant
                self.offer_turn = None
                return {
                    "cycle": grant.cycle,
                    "owner": target,
                    "next": "Call due once before original expiry.",
                }
        raise store.StateConflict("Wrong sibling or spent transfer.")

    def child_due(self, params, participant):
        args = params.get("arguments")
        if isinstance(args, dict) and args.get("action") in ("offer", "accept"):
            return self.transfer(params, participant, args["action"])
        if (
            not self.grant
            or participant != self.reviewer
            or params.get("threadId") != self.grant.child
            or params.get("turnId") == participant.get("boot_turn")
            or self.ambiguous
            or not self.assignment_item
            or args
            != {
                "action": "due"
                if getattr(self.grant, "mode", hybrid.GUARDED) == hybrid.GUARDED
                else "timer",
                "cycle": self.grant.cycle,
            }
        ):
            raise store.StateConflict(
                "This reviewer callback has no matching direct WAIT assignment."
            )
        if args["action"] == "timer":
            return native_return.timer(self, params)
        result = self.grant.due(
            self.mailbox.connect,
            self.mailbox.transport,
            caller=participant["child"],
            cycle=self.grant.cycle,
            assignment_receipt=self.assignment_item,
            read_clock=self.clock,
        )
        return {"cycle": self.grant.cycle, "disposition": result.disposition.value}
