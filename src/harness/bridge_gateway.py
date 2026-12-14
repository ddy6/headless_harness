"""Authenticated, single-request compatibility ports. No actor identity on the wire."""

import json
import os
import socket
from contextlib import ExitStack
from dataclasses import replace

from . import named, store
from .bridge import NOTICE, PEER, Caller, _Window
from .custody import digest, require
from .custody_gateway import _encode, _peer, _receive, _send, _write


class Port:
    def __init__(self, bridge, host, binding):
        self.bridge = bridge
        self.host = host
        self.binding = binding

    def legacy(self, caller, request, *, handoff=None):
        """Original owner's reader. Claims are shared, never copied to a second queue."""
        require(
            self.binding.protocol == "legacy" and caller.binding == self.binding,
            "Use the original legacy port.",
        )
        result = self.bridge.request(self.host, caller, request, handoff=handoff)
        if request["op"] == "pickup" and "body" in result:
            result["message"] = result.pop("body")
        return result

    def managed(self, box, root, request, participant=None, *, handoff=None):
        window = _Window()
        with self.host.boundary():
            result = self._managed(box, root, request, participant, window)
        return window.release(result, handoff)

    def _managed(self, box, root, request, participant, window):
        from . import mail, peer_links, service_scope
        from .managed_delegation import binding

        pin = self.binding
        require(
            pin.protocol == "managed"
            and pin.deployment == box.deployment.id
            and (pin.lineage, pin.generation, pin.thread) == (root.lineage, root.epoch, root.thread)
            and not getattr(box.transport, "refresh_frozen", False),
            "Wrong managed owner.",
        )
        _, actor = box._peer_context(root)
        caller = Caller(pin, root.thread)
        with box.connect() as db, store.transaction(db):
            peer_links.verify_actor(db, actor)
            require(not mail.notice_blocked(db, root), "Inspect the original handle first.")
            require(isinstance(request, dict), "Require one bridge request.")
            if request.get("op") == "notify":
                require(
                    not service_scope.binding(db, root.lineage), "Use the enrolled service ledger."
                )
            if participant is not None:
                role = box.spec.get("managed_startup_roles", {}).get("copilot")
                require(
                    role and box.spec.get("family") and request.get("op") == "peer",
                    "Use the original family communicator.",
                )
                child = binding(
                    root, {**box.spec, "managed_mail_handlers": {"copilot": role}}, participant
                )
                require(
                    pin.communicator == child.child_id
                    and db.execute(
                        """SELECT 1 FROM child_bindings WHERE lineage=? AND epoch=? AND parent=?
                    AND child=? AND slot='copilot' AND ordinal=0 AND role=? AND model=? AND effort=?""",
                        (
                            pin.lineage,
                            pin.generation,
                            pin.thread,
                            pin.communicator,
                            box.spec["slots"]["copilot"]["role"],
                            participant["model"],
                            participant["effort"],
                        ),
                    ).fetchone(),
                    "Wrong original communicator.",
                )
                caller = replace(caller, thread=child.child_id)
        return self.bridge._request(self.host, caller, request, window)


def serve(sock, port, caller):
    """One original-owner-issued capability. Never infer a root from a local UID."""
    sock.settimeout(10)
    _peer(sock)
    try:
        frame = _receive(sock)
        require(
            set(frame) == {"name", "request"}
            and frame["name"] == port.binding.name
            and caller.binding == port.binding,
            "Wrong owner channel.",
        )
        request = frame["request"]
        # A managed peer needs the authenticated managed callback, even on the same host.
        require(caller.operator or port.binding.protocol == "legacy", "Use the managed mailbox.")
        with ExitStack() as handoff:
            result = (
                port.bridge.request(port.host, caller, request, handoff=handoff)
                if caller.operator
                else port.legacy(caller, request, handoff=handoff)
            )
            data = _encode({"result": result, "request": digest(frame)})
    except store.StateConflict as exc:
        data = _encode({"hold": str(exc)})
    except Exception:
        data = _encode(
            {"hold": "Check the original owner's ledger. Do not repeat an uncertain send."}
        )
    # A partial write is uncertain. Never try to send a second frame.
    _write(sock, data)


def options(parser, op):
    parser.add_argument("--owner-fd", type=int, help="Dedicated inherited original-owner socket")
    parser.add_argument("--m", metavar="TEXT")
    parser.add_argument("--id")
    parser.add_argument("--expires", type=int, metavar="UNIX_SECONDS")
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--print", action="store_true", dest="preview")
    choice.add_argument("--confirm", metavar="TICKET")
    if op == "peer":
        parser.add_argument("--to")
        parser.add_argument("--kind", choices=sorted(PEER))
        parser.add_argument("--reply-to")
        parser.add_argument("--claim")
        read = parser.add_mutually_exclusive_group()
        read.add_argument("--list", action="store_true")
        for name in ("status", "pickup", "ack"):
            read.add_argument("--" + name, metavar="ID")
    if op == "notify":
        parser.add_argument("--kind", choices=sorted(NOTICE | {"complete"}))


def dispatch(args):
    name = named.normalize(args.name)
    op = args.action
    if op == "resume":
        require(
            not args.detach and not args.foreground and not (args.confirm and args.dry_run),
            "Use exact queued resume alone.",
        )
    read = next((k for k in ("list", "status", "pickup", "ack") if getattr(args, k, None)), None)
    if read:
        require(
            not any(
                getattr(args, k, None) is not None
                for k in ("m", "id", "expires", "confirm", "to", "kind", "reply_to")
            )
            and not args.preview
            and (args.claim is not None) == (read == "ack"),
            "Use one inbox operation.",
        )
        request = dict(op=read)
        if read != "list":
            request["id"] = getattr(args, read)
        if read == "ack":
            request["claim"] = args.claim
    else:
        require(
            args.m and args.id and args.expires and not getattr(args, "claim", None),
            "Supply --m, --id and --expires to preview this exact request.",
        )
        request = dict(
            op=op,
            id=args.id,
            kind="input" if op == "resume" else args.kind,
            to=args.to if op == "peer" else name,
            body=args.m,
            expires=args.expires,
        )
        if getattr(args, "reply_to", None) is not None:
            request["reply_to"] = args.reply_to
        if args.confirm is not None:
            request["confirm"] = args.confirm
    require(
        args.owner_fd is not None and args.owner_fd >= 3, "Use an inherited original-owner channel."
    )
    frame = dict(name=name, request=request)
    try:
        with socket.socket(fileno=os.dup(args.owner_fd)) as sock:
            _peer(sock)
            sock.settimeout(30)
            _send(sock, frame)
            reply = _receive(sock)
        if "hold" in reply:
            raise store.StateConflict(reply["hold"])
        require(reply["request"] == digest(frame), "Wrong original request receipt.")
        return {"bridge": reply["result"]}
    except store.StateConflict:
        raise
    except Exception:
        raise store.StateConflict("Inspect the original intent without replay.") from None


def delegated(box, root, participant, args):
    """Use only the transport's authenticated read-only child send shape."""
    require(
        set(args) == {"action", "to", "body", "id"} and args["action"] == "send",
        "Use one bounded communicator send.",
    )
    req = json.loads(args["body"])
    require(
        isinstance(req, dict)
        and req.get("op") == "peer"
        and req.get("id") == args["id"]
        and req.get("to") == args["to"].removeprefix("bridge:"),
        "Wrong delegated assignment or destination.",
    )
    return managed_request(box, root, {"op": "bridge", "request": req}, participant)


def managed_request(box, root, request, participant=None, *, handoff=None):
    require(
        getattr(box, "bridge_port", None)
        and isinstance(request, dict)
        and set(request) == {"op", "request"}
        and request["op"] == "bridge"
        and isinstance(request["request"], dict),
        "No enrolled bridge operation.",
    )
    return box.bridge_port.managed(box, root, request["request"], participant, handoff=handoff)
