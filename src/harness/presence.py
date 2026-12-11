"""A read-only, same-user supervisor identity check; no native or ledger operations."""

import hashlib
import json
import os
import socket
import stat
from pathlib import Path


def proof(deployment, alias, lineage, epoch, thread, worktree):
    identity = [deployment, alias, lineage, epoch, thread, str(worktree)]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=True).encode()).hexdigest().encode()


def writer_connected(deployment, row):
    expected = proof(
        deployment,
        row["alias"],
        row["lineage"],
        row["epoch"],
        row["native_thread"],
        row["worktree"],
    )
    return connected(row["endpoint"], expected)


def answer(listener, mailbox):
    connection, _ = listener.accept()
    with connection:
        try:
            connection.setblocking(False)
            root = mailbox.root
            if root is not None and mailbox.transport.connection_healthy():
                connection.sendall(
                    proof(
                        mailbox.deployment.id,
                        mailbox.alias,
                        root.lineage,
                        root.epoch,
                        root.thread,
                        mailbox.worktree,
                    )
                )
        except OSError:
            pass


def connected(endpoint, expected):
    prefix = "managed-mail:"
    if not (endpoint or "").startswith(prefix):
        return False
    inbox = Path(endpoint[len(prefix) :])
    if (
        inbox.name != "inbox"
        or inbox.parent.parent != Path("/tmp")
        or not inbox.parent.name.startswith("harness-mail-")
    ):
        return False
    try:
        parent = inbox.parent.lstat()
        path = inbox.with_name("presence")
        node = path.lstat()
        if not (
            stat.S_ISDIR(parent.st_mode)
            and parent.st_uid == os.getuid()
            and not parent.st_mode & 0o077
            and stat.S_ISSOCK(node.st_mode)
            and node.st_uid == os.getuid()
        ):
            return False
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(0.15)
            client.connect(str(path))
            with client.makefile("rb") as stream:
                return stream.read(len(expected) + 1) == expected
    except (ValueError, OSError):
        return False
