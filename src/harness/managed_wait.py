"""Resolve a running shell handle on the original managed turn."""

import json
import time

from . import mail, return_clock, store, waits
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
                del self.items[handle]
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
        cls, connect, sessions, transport, *, root, child, turn, handle, due, clock, cutoff=None
    ):
        result = sessions.running(transport, root.thread, turn, handle)
        with connect() as db:
            endpoint = _endpoint(db, root)
            if not transport.admitted_turn(root.thread, turn):
                raise store.StateConflict("Original parent turn ended during WAIT preparation.")
            packet = waits.prepare(
                db,
                root,
                child,
                result,
                clock=clock.clock_source,
                boot=clock.boot_id,
                deadline=due,
                expires=cutoff,
            )
            return cls(root, child, turn, endpoint, transport, packet)

    def due(self, connect, transport, *, caller, cycle, assignment_receipt, read_clock):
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
            stamp = read_clock()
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
        "Send the resulting cycle once to the named reviewer using direct native followup_task and end the turn. "
        "Only that reviewer may call due after its assigned time. Withdraw ends automatic eligibility. "
        "After polling the original handle first, the returned root can report its observed status."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["prepare", "due", "withdraw", "report"]},
            "handle": {"type": "string"},
            "cycle": {"type": "string"},
            "status": {"type": "string", "enum": ["running", "completed", "failed", "cancelled"]},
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

    def clock(self):
        if self.boot is None:
            import subprocess
            from uuid import UUID

            # Managed native enrollment is currently qualified only on macOS.
            value = subprocess.check_output(
                ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"], text=True, timeout=3
            ).strip()
            self.boot = str(UUID(value))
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
            or set(args) - {"action", "handle", "due_in_seconds", "latest_dispatch_in_seconds"}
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
        clock = self.clock()

        def after(seconds):
            return clock.monotonic_ns + seconds * return_clock.SECOND_NS

        self.grant = ManagedReturn.prepare(
            box.connect,
            self.sessions,
            box.transport,
            root=root,
            child=child,
            turn=turn,
            handle=args.get("handle"),
            due=after(delay),
            clock=clock,
            cutoff=after(cutoff) if cutoff is not None else None,
        )
        self.reviewer = reviewer
        self.assignment_item = None
        self.ambiguous = False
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
        }

    def report(self, root, turn, args):
        if set(args) != {"action", "cycle", "handle", "status"} or not all(
            isinstance(value, str) and 0 < len(value) <= 256 for value in args.values()
        ):
            raise ValueError("Supply the WAIT cycle, original handle and observed status.")
        box = self.mailbox
        with box.connect() as db:
            if (
                _endpoint(db, root) != box.endpoint
                or not box.transport.admitted_turn(root.thread, turn)
                or box.transport.writer_for(root.thread, turn) != "controller"
            ):
                raise store.StateConflict("The report requires the original managed return turn.")
            result = waits.OwnedResult(root.thread, "session", args["handle"], args["status"])
            return waits.reported(db, root, args["cycle"], result, turn=turn)

    def child_due(self, params, participant):
        args = params.get("arguments")
        if (
            not self.grant
            or participant != self.reviewer
            or params.get("threadId") != self.grant.child
            or params.get("turnId") == participant.get("boot_turn")
            or self.ambiguous
            or not self.assignment_item
            or args != {"action": "due", "cycle": self.grant.cycle}
        ):
            raise store.StateConflict(
                "This reviewer callback has no matching direct WAIT assignment."
            )
        result = self.grant.due(
            self.mailbox.connect,
            self.mailbox.transport,
            caller=participant["child"],
            cycle=self.grant.cycle,
            assignment_receipt=self.assignment_item,
            read_clock=self.clock,
        )
        return {"cycle": self.grant.cycle, "disposition": result.disposition.value}
