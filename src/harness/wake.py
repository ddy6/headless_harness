"""Bound native completion to one private writer. Never select a different running server."""

import os
import stat
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from . import hybrid, store
from .family import check
from .managed_transport import ManagedTransportError, _thread_uuid

FLAG = "wake_on_agent_messages"
OVERRIDE = "features." + FLAG
_PAGE_SIZE = 250
_MAX_PAGES = 16


def flags(rpc, thread=None):
    """Read one complete feature list in its original global or loaded thread scope."""
    params = {"limit": _PAGE_SIZE}
    if thread is not None:
        params["threadId"] = thread
    cursors = set()
    result = {}
    for _ in range(_MAX_PAGES):
        page = rpc("experimentalFeature/list", params)
        entries = page.get("data") if isinstance(page, dict) else None
        check(isinstance(entries, list) and len(entries) <= _PAGE_SIZE, "Invalid feature page.")
        for entry in entries:
            name = entry.get("name") if isinstance(entry, dict) else None
            check(
                isinstance(name, str)
                and name
                and name not in result
                and type(entry.get("enabled")) is bool,
                "Invalid or conflicting native capability.",
            )
            result[name] = entry["enabled"]
        cursor = page.get("nextCursor")
        if cursor is None:
            return result
        check(
            isinstance(cursor, str) and 0 < len(cursor) <= 4096 and cursor not in cursors,
            "Invalid feature cursor.",
        )
        cursors.add(cursor)
        params = {**params, "cursor": cursor}
    raise store.StateConflict("Incomplete feature list.")


def options(transport, spec):
    """Only probe a private single-reviewer writer. No process-wide feature changes."""
    if spec.get("wait_policy") not in ("auto", "open", "manual"):
        return {}
    try:
        available = flags(transport._request)
    except (ManagedTransportError, OSError, store.StateConflict, ValueError, KeyError, TypeError):
        return {}
    if FLAG not in available:
        return {}
    startup = [name for name, slot in spec["slots"].items() if slot["activation"] == "startup"]
    enabled = (
        spec["wait_policy"] == "auto"
        and startup == ["reviewer"]
        and not spec.get("managed_mail_handlers")
        and not spec.get("managed_startup_roles")
        and not spec.get("fork")
        and bool(transport.executable_digest)
        and available.get("multi_agent_v2")
        and available.get("multi_agent_v2_dynamic_tools")
    )
    return {OVERRIDE: bool(enabled)}


def owns(transport):
    if not transport.connection_healthy() or not transport.executable_digest:
        return False
    for process in (transport._server, transport._tui):
        if not process or process.poll() is not None:
            return False
        transport._verify_process(process)
    return True


def _capability(box, reviewer):
    t = box.transport
    if box.spec.get("wait_policy") not in (hybrid.AUTO, hybrid.OPEN):
        return hybrid.GUARDED
    root, child = box.thread, reviewer["child"]
    try:
        if not owns(t) or OVERRIDE not in t.wake_options:
            return hybrid.MANUAL
        parent = flags(t._request, root)
        helper = flags(t._request, child)
        if (
            FLAG not in parent
            or FLAG not in helper
            or not parent.get("multi_agent_v2")
            or not parent.get("multi_agent_v2_dynamic_tools")
            or not helper.get("multi_agent_v2_dynamic_tools")
            # Some hosts inherit a thread override in direct children. Only a
            # pinned single-level writer with no peers may use this topology.
            or helper.get(FLAG) is True
            and not (t.single_level and parent.get(FLAG))
        ):
            return hybrid.MANUAL
        if parent[FLAG] is False:
            return hybrid.OPEN
        if box.spec["wait_policy"] != hybrid.AUTO or t.wake_options != {OVERRIDE: True}:
            return hybrid.MANUAL
        if not t._scope.get("modelProvider"):
            return hybrid.MANUAL
        threads = t._request("thread/loaded/list", {})
        if (
            threads.get("nextCursor")
            or len(threads["data"]) != 2
            or set(threads["data"]) != {root, child}
        ):
            return hybrid.MANUAL
        return hybrid.NATIVE
    except (KeyError, ValueError, TypeError, ManagedTransportError, OSError, store.StateConflict):
        return hybrid.MANUAL


def route(box, reviewer):
    """A later job must never mint proof from history after a failed startup."""
    mode = _capability(box, reviewer)
    if mode == hybrid.NATIVE:
        t = box.transport
        proof = (box.thread, reviewer["child"], reviewer["boot_turn"], t.lifetime)
        if t.wake_proof != proof:
            return hybrid.MANUAL
    return mode


def _ready_return(t, root, child, boot, prior, ack):
    page = t._request("thread/turns/list", {"threadId": root, "limit": 3, "itemsView": "full"})
    newer, original = page["data"]
    messages = [i for i in newer["items"] if i["type"] != "reasoning"]
    completions = [
        i
        for i in original["items"]
        if i["type"] == "subAgentActivity" and i.get("kind") == "completed"
    ]
    return (
        not page.get("nextCursor")
        and all(
            row.get("itemsView") == "full" and row.get("error") is None for row in (original, newer)
        )
        and len({ack, prior, boot["id"]}) == 3
        and newer["id"] == ack
        and original["id"] == prior
        and newer["status"] == original["status"] == "completed"
        and newer.get("rootTurnId") == prior
        and newer.get("clientTurnId") is None
        and len(messages) == 1
        and messages[0]["type"] == "agentMessage"
        and isinstance(messages[0].get("text"), str)
        and bool(messages[0]["text"].strip())
        and len(completions) == 1
        and completions[0].get("agentThreadId") == child
        and completions[0].get("agentPath") == "/root/reviewer"
        and completions[0]["id"] == "subagent-completed-" + boot["id"]
        and t.wake_observed(prior, ack)
    )


def startup_boundary(box, turn):
    """Recognize only the initial, tool-free READY completion on the original writer."""
    if (
        box.spec.get("wait_policy") != hybrid.AUTO
        or not box.boundary
        or turn.get("status") != "completed"
        or not turn.get("id")
        or not box.root
    ):
        return False
    t, root, prior = box.transport, box.thread, box.boundary
    profile = box.spec.get("managed_wait_reviewer")
    args = (root, prior, turn["id"], profile)
    try:
        observed = t.startup_completion(*args)
        if not observed:
            return False
        child, _ = observed
        view = t._request("thread/read", {"threadId": child, "includeTurns": False})["thread"]
        slot = box.spec["slots"]["reviewer"]
        if not t._child_view(view, root, child, profile, slot["model"], slot["effort"], "idle"):
            return False
        page = t._request("thread/turns/list", {"threadId": child, "limit": 2, "itemsView": "full"})
        (boot,) = page["data"]
        from .managed_bootstrap import delayed_reviewer_ready, message

        if (
            page.get("nextCursor")
            or boot.get("rootTurnId") != prior
            or boot.get("itemsView") != "full"
            or boot.get("error") is not None
            or boot.get("clientTurnId") is not None
            or any(i.get("type") == "userMessage" for i in boot["items"])
            or not (message(boot, "READY") or delayed_reviewer_ready(t, child, boot, prior))
            or not _ready_return(t, root, child, boot, prior, turn["id"])
        ):
            return False
        reviewer = dict(child=child, spawn_turn=prior, boot_turn=boot["id"])
        if _capability(box, reviewer) != hybrid.NATIVE or not t.certify_startup(*args, observed):
            return False
        hybrid.record(box, hybrid.NATIVE)
        t.wake_proof = (root, child, boot["id"], t.lifetime)
        return True
    except (KeyError, ValueError, TypeError, AttributeError, ManagedTransportError, OSError):
        return False


def lock_owners(home, thread):
    check(_thread_uuid(thread), "Invalid native actor.")
    path = home / "thread-writer-locks" / (thread + ".lock")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return set()
    check(
        stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and path.resolve() == path,
        "Unverified native writer lock.",
    )
    result = subprocess.run(
        ["/usr/sbin/lsof", "-nP", "-Fp", str(path)], capture_output=True, text=True, timeout=5
    )
    check(
        result.returncode in (0, 1)
        and not result.stderr
        and (not result.returncode or not result.stdout),
        "Unknown native lock owner.",
    )
    return {int(line[1:]) for line in result.stdout.splitlines() if line.startswith("p")}


def exclusive(transport, threads):
    """A detached generation cannot be moved out of another live writer."""
    if not transport.executable_digest:
        return
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve(strict=True)
    for thread in threads:
        if lock_owners(home, thread) - {transport._server.pid}:
            raise store.StateConflict(
                "Original actor still loaded. Reattach through its own writer, or wait for release."
            )


@contextmanager
def shared_resume(
    rpc,
    identity,
    owners,
    *,
    root,
    child,
    worktree,
    generation,
    timeout=150,
    enabled=True,
    restore=None,
):
    """A subscribing RPC lease, held by the caller through actual terminal attachment.

    identity re-reads (server pid, endpoint device/inode, server and client build, generation).
    Only use with an authenticated owner transport, never a terminal-supplied endpoint.
    """
    pin = identity()
    pid, device, inode, server, client, original = pin
    check(
        type(pid) is int
        and pid > 0
        and device is not None
        and inode
        and server
        and server == client
        and generation == original
        and root != child
        and _thread_uuid(root)
        and _thread_uuid(child),
        "Match the original writer, generation and client first.",
    )

    def verify():
        check(identity() == pin, "Writer or endpoint changed. Reconcile without another resume.")
        page = rpc("thread/loaded/list", {})
        check(not page.get("nextCursor"), "Incomplete loaded family.")
        loaded = page["data"]
        for thread, parent in ((root, None), (child, root)):
            row = rpc("thread/read", {"threadId": thread, "includeTurns": False})["thread"]
            active = thread in loaded
            check(
                row["id"] == thread
                and row.get("parentThreadId") == parent
                and row["cwd"] == str(worktree)
                and row["status"]["type"] == ("idle" if active else "notLoaded")
                and owners(thread) == ({pid} if active else set()),
                "Unverified or busy original family.",
            )
        check(identity() == pin, "Writer rotated during inspection.")
        return root in loaded

    until = time.monotonic() + min(150, timeout)
    while verify():
        check(time.monotonic() < until, "Close other clients and await original parent unload.")
        time.sleep(min(1, max(0, until - time.monotonic())))
    child_owners = owners(child)
    check(child_owners in ({pid}, set()) and identity() == pin, "Child ownership changed.")
    check(identity() == pin and not owners(root), "Original parent became occupied.")
    result = (
        restore()
        if restore
        else rpc(
            "thread/resume", {"threadId": root, "excludeTurns": True, "config": {OVERRIDE: enabled}}
        )
    )
    check(
        result["thread"]["id"] == root and verify() and flags(rpc, root).get(FLAG) is enabled,
        "Original subscription missing. Do not retry.",
    )

    confirmed = False

    def attached():
        nonlocal confirmed
        check(
            identity() == pin
            and (not restore or verify())
            and owners(root) == {pid}
            and owners(child) == ({pid} if restore else child_owners)
            and flags(rpc, root).get(FLAG) is enabled
            and identity() == pin,
            "Attachment changed. Inspect the original writer.",
        )

        confirmed = True

    yield attached
    check(confirmed, "Terminal attachment was not confirmed. Inspect the original writer.")


class ReceivingSubscription:
    """Keep the broker's original stdio RPC alive through the terminal's resume."""

    def __init__(self, box, stack, path, client_digest):
        self.client_digest = client_digest
        self.box, self.stack, self.path = box, stack, path
        self.server = box.transport._server
        self.attached = None

    def identity(self):
        from .managed_wait import _endpoint

        box, proc = self.box, self.server
        transport, original = box.transport, box.previous
        check(
            transport._server is proc
            and proc.poll() is None
            and not proc.stdin.closed
            and not proc.stdout.closed,
            "Original writer unavailable. Inspect before reconnect.",
        )
        transport._verify_process(proc)
        if transport._tui is not None:
            check(transport._tui.poll() is None, "Original terminal closed.")
            transport._verify_process(transport._tui)
        with box.connect() as db:
            endpoint = _endpoint(db, original)
        info = self.path.lstat()
        check(
            stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid(), "Managed endpoint changed."
        )
        return (
            proc.pid,
            info.st_dev,
            info.st_ino,
            transport.executable_digest,
            self.client_digest,
            (original.lineage, original.epoch, original.thread, endpoint),
        )

    def restore(self, child, params):
        transport = self.box.transport
        root = self.box.previous.thread
        check(
            self.attached is None
            and params.get("threadId") == root
            and params.get("config") == {OVERRIDE: False},
            "Expected one exact cold restoration with wake disabled.",
        )
        env = os.environ if transport.env is None else transport.env
        home = Path(env.get("CODEX_HOME") or Path(env["HOME"]) / ".codex").resolve(strict=True)

        def resume():
            nonlocal reply
            reply = transport._request("thread/resume", params)
            return reply

        reply = None
        self.attached = self.stack.enter_context(
            shared_resume(
                transport._request,
                self.identity,
                lambda who: lock_owners(home, who),
                root=root,
                child=child,
                worktree=self.box.worktree,
                generation=self.identity()[-1],
                enabled=False,
                restore=resume,
            )
        )
        return reply

    def started(self, result):
        check(
            self.attached is not None and self.box.transport._tui is not None,
            "Exact terminal subscription missing.",
        )
        self.attached()
        self.box.started(result)
