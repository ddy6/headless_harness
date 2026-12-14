"""One local operator request to a cooperating original launcher. Never raw RPC."""

import json
import os
import socket
import stat
import struct
import sys
from pathlib import Path

from . import discovery, graph, named, store
from .custody import require

ACTIONS = ("prepare", "adopt", "cancel", "restore", "resume", "recover")


def _peer(sock):
    require(sock.family == socket.AF_UNIX, "Require a local owner socket.")
    if sys.platform == "darwin":
        import ctypes

        uid, gid = ctypes.c_uint(), ctypes.c_uint()
        result = ctypes.CDLL(None).getpeereid(sock.fileno(), ctypes.byref(uid), ctypes.byref(gid))
        ok = result == 0 and uid.value == os.getuid()
    elif sys.platform == "linux":
        value = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
        ok = struct.unpack("iII", value)[1] == os.getuid()
    else:
        ok = False
    require(ok, "Cannot verify the original local user.")


def _encode(value):
    data = json.dumps(value, allow_nan=False).encode("ascii")
    require(len(data) <= 65536, "Oversized custody frame.")
    return data


def _write(sock, data):
    sock.sendall(data)
    sock.shutdown(socket.SHUT_WR)


def _send(sock, value):
    _write(sock, _encode(value))


def _receive(sock):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), "Ambiguous custody frame.")
        return result

    with sock.makefile("rb") as stream:
        data = stream.read(65537)
    require(0 < len(data) <= 65536, "Missing or oversized custody frame.")
    return json.loads(data, object_pairs_hook=unique)


def serve(sock, registry, host):
    """Handle one accepted connection inside the owner's private listener."""
    sock.settimeout(10)
    _peer(sock)
    try:
        request = _receive(sock)
        require(
            isinstance(request, dict)
            and set(request) == {"name", "action", "ticket"}
            and request["action"] in ("preview", "status", *ACTIONS)
            and (
                isinstance(request["ticket"], str)
                if request["action"] in ACTIONS
                else request["ticket"] is None
            ),
            "Unsupported custody operation.",
        )
        result = registry.request(host, **request)
        reply = {"result": result}
    except store.StateConflict as exc:
        reply = {"hold": str(exc)}
    except Exception:
        reply = {"hold": "Unknown custody result. Inspect status with the original owner."}
    _send(sock, reply)


def _endpoint(path):
    require(
        path
        and path.is_absolute()
        and graph.require_private_path(path) == path
        and discovery._private_node(path.parent, directory=True),
        "No verified owner gateway. Keep the original route.",
    )
    node = path.lstat()
    require(
        stat.S_ISSOCK(node.st_mode) and node.st_uid == os.getuid() and not node.st_mode & 0o077,
        "Require an owner-only gateway socket.",
    )
    return node.st_dev, node.st_ino


def dispatch(args):
    name = named.normalize(args.name)
    action = next(
        (k for k in ACTIONS if getattr(args, k) is not None), "status" if args.status else "preview"
    )
    path = args.gateway
    try:
        inherited = args.owner_fd
        if inherited is None:
            pin = _endpoint(path)
            connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        else:
            require(inherited >= 3, "Use the dedicated owner channel.")
            connection = socket.socket(fileno=os.dup(inherited))
        with connection as sock:
            sock.settimeout(30)
            if path:
                sock.connect(str(path))
            _peer(sock)
            require(not path or _endpoint(path) == pin, "Owner endpoint changed.")
            _send(
                sock,
                dict(
                    name=name,
                    action=action,
                    ticket=getattr(args, action, None) if action in ACTIONS else None,
                ),
            )
            if action == "resume":
                sock.settimeout(None)  # The owner joins the foreground terminal.
            reply = _receive(sock)
            require(
                not path or _endpoint(path) == pin,
                "Endpoint changed. Inspect status without replay.",
            )
            if "hold" in reply:
                raise store.StateConflict(reply["hold"])
            require(reply["result"]["name"] == name, "Mismatched custody receipt.")
            return {"custody": reply["result"]}
    except store.StateConflict:
        raise
    except Exception:
        raise store.StateConflict(
            "Gateway unavailable or response uncertain. Check custody status before any other action."
        ) from None


class StdioOwner:
    """Bridge for a cooperating owner of private, already-connected app-server pipes.

    The embedding launcher keeps the original registration and policy checks.
    No process is started or stopped here. Hold its admission mutex for both
    launch paths and every endpoint that can change family state.
    """

    def __init__(self, registry, process, request, observe, interact, boundary):
        from . import wake

        self.registry = registry
        self.process = process
        self._request = request
        self._observe = observe
        self.interact = interact
        self.boundary = boundary
        self._build = None
        self.owners = lambda thread: wake.lock_owners(registry.path.parent, thread)

    def observe(self, name):
        from .codex_compat import verify_entry

        proc = self.process
        actual = self._observe(name)
        require(
            proc.poll() is None
            and proc.pid == actual.server_pid
            and proc.stdin
            and not proc.stdin.closed
            and proc.stdout
            and not proc.stdout.closed
            and isinstance(proc.args, (list, tuple))
            and proc.args[1] == "app-server"
            and list(proc.args).count("--listen") == 1
            and proc.args[proc.args.index("--listen") + 1] == "stdio://"
            and not any(str(k).startswith("--listen=") for k in proc.args)
            and all(stat.S_ISFIFO(os.fstat(f.fileno()).st_mode) for f in (proc.stdin, proc.stdout)),
            "Original private app-server connection required.",
        )
        entry = Path(proc.args[0])
        info = entry.stat()
        build = (entry, info.st_dev, info.st_ino, info.st_ctime_ns, actual.server_build)
        if self._build is None:
            verify_entry({"entry": str(entry), "entry_sha256": actual.server_build})
            self._build = build
        require(build == self._build, "Original server build changed. Verify the new host.")
        return actual

    def rpc(self, method, params):
        require(
            method
            in (
                "thread/loaded/list",
                "thread/read",
                "thread/turns/list",
                "thread/resume",
                "thread/list",
            ),
            "Unsupported custody method.",
        )
        return self._request(method, params)
