"""Continue an explicitly applied private graph on the original managed root."""

import json
import sqlite3
import threading

from . import graph, mail, store, waits
from .managed_transport import GraphPermissionPending, GraphTurnBusy, ManagedTransportError

TOOL = "harness_graph"
HINT = "@graph"
TOOL_SPEC = {
    "type": "function",
    "name": TOOL,
    "description": (
        "Record the outcome of the graph occurrence assigned to this turn. Use done for work, "
        "repeat for a declared work loop, approve or changes for review, or block when work "
        "cannot proceed. Include evidence."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "token": {"type": "string"},
            "outcome": {
                "type": "string",
                "enum": ["done", "repeat", "approve", "changes", "block"],
            },
            "evidence": {"type": "string"},
        },
        "required": ["token", "outcome", "evidence"],
        "additionalProperties": False,
    },
}


def _signal_seat(db, seat):
    from .managed import signal_endpoint

    row = db.execute(
        """SELECT g.endpoint FROM generations g JOIN lineages l
        ON l.id=g.lineage AND l.epoch=g.epoch
        JOIN launch_intents i ON i.lineage=g.lineage AND i.epoch=g.epoch
        JOIN launch_specs s ON s.intent=i.id
        WHERE l.retired=0 AND l.alias=? AND g.phase='active'
        AND json_extract(s.spec,'$.managed_graph')=1""",
        (seat,),
    ).fetchone()
    if row:
        signal_endpoint(row["endpoint"], HINT)


def notify_ready(deployment, status):
    """Hint the eligible seat after a durable operator action, including an idle resume."""
    current = status.get("current")
    if not current or status["paused"] or status["blocked"] or current["phase"] != "queued":
        return
    try:
        with store.connect(deployment.directory, deployment.id, readonly=True) as db:
            _signal_seat(db, current["seat"])
    except (OSError, ValueError, sqlite3.Error):
        pass  # The original occurrence is still pending for its next verified boundary.


class ManagedGraph:
    def __init__(self, mailbox):
        self.box = mailbox
        self.directory = mailbox.deployment.directory
        graph.require_private_path(self.directory)
        self.lock = threading.Lock()
        self.boundary = None
        self.pending = None

    def finished_turn(self, turn):
        with self.lock:
            if self.pending and self.pending[1] == turn.get("id"):
                token, turn_id = self.pending
                self.pending = None
                root = self.box.root
                try:
                    with self.box.connect() as db, store.transaction(db):
                        mail._actor(db, root)
                        graph.end_turn(
                            self.directory,
                            token=token,
                            native_turn=turn_id,
                            lineage=root.lineage,
                            epoch=root.epoch,
                            status=turn.get("status"),
                        )
                except (ValueError, OSError, sqlite3.Error):
                    self.boundary = None
                    return
        if turn.get("status") != "completed":
            self.boundary = None
            return
        self.boundary = turn["id"]
        self.check(notify_peer=True)

    def check(self, *, notify_peer=False):
        # The inbox socket carries only a hint. Re-resolve the private graph and
        # generation locally before reserving any work.
        try:
            with self.lock:
                self._check(notify_peer)
        except (ValueError, OSError, sqlite3.Error, ManagedTransportError):
            # Preserve durable reservations across uncertain submissions and disconnects.
            return

    def _check(self, notify_peer):
        root, boundary = self.box.root, self.boundary
        if root is None or not boundary:
            return
        status = graph.cursor(self.directory)
        node = status.get("current")
        if not node or status["paused"] or status["blocked"] or node["phase"] != "queued":
            return
        with self.box.connect() as db, store.transaction(db):
            mail._actor(db, root)
            if node["seat"] != self.box.alias:
                if notify_peer:
                    _signal_seat(db, node["seat"])
                return
            if waits.open_for(db, root) or not self.box.transport.idle_after(root.thread, boundary):
                return
            claim = graph.reserve(
                self.directory,
                seat=self.box.alias,
                lineage=root.lineage,
                epoch=root.epoch,
                boundary=boundary,
                enrollment_pin=getattr(self.box, "spec", {}).get("graph_enrollment"),
            )
        if claim is None:
            return
        step = claim["node"]
        evidence = (
            ("Previous step report: " + json.dumps(claim["handoff"], ensure_ascii=False) + "\n")
            if claim.get("handoff")
            else ""
        )
        execution = claim.get("execution")
        link = f"Execution {execution['id']} at {execution['revision']}.\n" if execution else ""
        prompt = (
            f"Harness graph assignment {claim['token']}.\n"
            f"Slice {claim['slice']}, {step['kind']} step {step['id']}.\n"
            f"{link}{step['task']}\n{evidence}"
            "Use harness_graph in this turn with the assignment token, outcome and evidence. "
            "If this work needs a manual return or has an unresolved effect, record block. "
            "End this turn after reporting so Harness can release the next eligible step."
        )
        turn = None
        try:
            response = self.box.transport.start_graph_turn(
                boundary,
                {
                    "threadId": root.thread,
                    "clientUserMessageId": claim["token"],
                    "input": [{"type": "text", "text": prompt}],
                },
            )
            receipt = (response.get("turn") or {}).get("id")
            turn = receipt if isinstance(receipt, str) and receipt else None
            disposition = "delivered" if turn else "unknown"
        except GraphPermissionPending:
            graph.defer_unsubmitted(self.directory, token=claim["token"], permission_pending=True)
            return
        except GraphTurnBusy:
            graph.defer_unsubmitted(self.directory, token=claim["token"])
            return
        except (ManagedTransportError, OSError):
            disposition = "unknown"
        graph.delivery(
            self.directory,
            token=claim["token"],
            disposition=disposition,
            native_turn=turn,
            compact=True,
        )

    def finish(self, root, turn, args):
        if not isinstance(args, dict) or set(args) != {"token", "outcome", "evidence"}:
            raise ValueError("Provide the assignment token, outcome and evidence.")
        with self.lock, self.box.connect() as db:
            mail._actor(db, root)
            if waits.open_for(db, root):
                raise store.StateConflict("Inspect the outstanding job return before graph work.")
            graph.complete(
                self.directory,
                **args,
                seat=self.box.alias,
                lineage=root.lineage,
                epoch=root.epoch,
                native_turn=turn,
                compact=True,
            )
            self.pending = (args["token"], turn)
        return {"recorded": True, "phase": "awaiting-turn"}
