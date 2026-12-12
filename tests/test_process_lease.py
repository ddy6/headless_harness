"""Local authenticated socket and ledger. Actors and controller responses are controlled."""

import hashlib
import hmac
import json
import os
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from types import SimpleNamespace

import pytest
import test_jobs

from harness import jobs, peer_links, process_lease, store

team = test_jobs.team


@pytest.mark.parametrize("channel", ["private", "pair"])
def test_observe_and_transfer_once(team, tmp_path, monkeypatch, channel):
    if channel == "pair":
        import queue

        pending = queue.Queue()

        class Stream:
            def __init__(self, *args):
                self.client, self.server = socket.socketpair()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.client.close()
                self.server.close()

            def settimeout(self, n):
                self.client.settimeout(n)

            def accept(self):
                return pending.get(timeout=4), None

            def connect(self, address):
                pending.put(self.server.dup())

            def bind(self, path):
                from pathlib import Path

                Path(path).touch(mode=0o600)

            def listen(self):
                pass

            def sendall(self, data):
                self.client.sendall(data)

            def makefile(self, mode):
                return self.client.makefile(mode)

        monkeypatch.setattr(
            process_lease,
            "socket",
            SimpleNamespace(socket=Stream, AF_UNIX=socket.AF_UNIX, SOCK_STREAM=socket.SOCK_STREAM),
        )
        monkeypatch.setattr(process_lease, "stat", SimpleNamespace(S_ISSOCK=lambda m: True))

    home = tmp_path.resolve() / "lease"
    home.mkdir(mode=0o700)
    key = os.urandom(32)
    file = home / "key"
    file.write_bytes(key)
    file.chmod(0o600)
    path = home / "s"
    # macOS has a small sockaddr_un. Pytest paths can exceed the limit.
    if len(os.fsencode(path)) >= 100:
        import tempfile
        from pathlib import Path

        # TMPDIR can itself be long, and /tmp is an alias on macOS.
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            path = Path(tmp).resolve(strict=True) / "s"
            assert len(os.fsencode(path)) < 100
            run(team, path, key, file)
    else:
        run(team, path, key, file)


def run(team, path, key, file):
    endpoint = "managed-mail:owner"
    actor = peer_links.Actor(team.root.lineage, 1, team.root.thread, endpoint)
    calls = []

    def sign(kind, obj):
        return hmac.new(key, store.encoded([kind, obj]).encode(), "sha256").hexdigest()

    def serve(server):
        for expected, epoch in [("inspect", 1), ("fence", 1), ("inspect", 2), ("inspect", 2)]:
            client, _ = server.accept()
            with client, client.makefile("rb") as stream:
                packet = json.loads(stream.readline())
                req = packet["request"]
                assert packet["mac"] == sign("request", req)
                assert req["operation"] == expected and req["epoch"] == epoch
                assert req["scope"]["job"] == "current"
                calls.append(expected)
                response = dict(
                    epoch=epoch + (expected == "fence"),
                    process=asdict(test_jobs.PROCESS),
                    state="running",
                    checkpoint="a" * 64,
                    receipt="b" * 64,
                    exit_code=None,
                )
                mac = sign("response", [req, response]) if len(calls) < 4 else "wrong"
                client.sendall(store.encoded(dict(response=response, mac=mac)).encode() + b"\n")

    with process_lease.socket.socket(socket.AF_UNIX) as server, ThreadPoolExecutor(1) as pool:
        server.settimeout(4)
        server.bind(str(path))
        server.listen()
        g = dict(
            endpoint=str(path),
            key_file=str(file),
            key_digest=hashlib.sha256(key).hexdigest(),
            expiry=int(time.time()) + 300,
            controller="lease",
            job="current",
            process=asdict(test_jobs.PROCESS),
            epoch=1,
            thread=actor.thread,
            deployment=test_jobs.DEPLOYMENT,
            lineage=actor.lineage,
            grant="c" * 64,
            checkpoint="a" * 64,
        )
        _, node = process_lease._channel(g)
        alias = file.parent.parent / "alias"
        alias.symlink_to(path.parent, target_is_directory=True)
        with pytest.raises(store.StateConflict, match="private local controller socket"):
            process_lease._channel(dict(g, endpoint=str(alias / path.name)))
        pin = dict(scope=g, node=node)
        with team.connect() as db:
            db.execute("UPDATE generations SET endpoint=?", (endpoint,))
            store.event(db, process_lease.EVENT, actor.lineage, 1, pin)
            ctl = process_lease.load(db, actor.lineage)
        box = SimpleNamespace(
            connect=team.connect,
            controllers={"lease": ctl},
            deployment=SimpleNamespace(id=test_jobs.DEPLOYMENT),
        )
        f = pool.submit(serve, server)
        args = dict(op="process-register", job="current")
        assert process_lease.operate(box, actor, args)["state"] == "running"
        with pytest.raises(store.StateConflict):
            process_lease.operate(box, actor, args)
        with pytest.raises(store.StateConflict):
            ctl.fence("current", previous=1, next_epoch=3)
        proof = ctl.fence("current", previous=1, next_epoch=2)
        with team.connect() as db, store.transaction(db):
            new = test_jobs.successor(db, actor)
            jobs.transfer_jobs(db, actor.lineage, 1, 2, {"current": proof})
        with pytest.raises(store.StateConflict):
            jobs.status(team.connect, actor, "current", controller=ctl)
        assert not jobs.status(team.connect, new, "current", controller=ctl)["needs_inspection"]
        assert jobs.status(team.connect, new, "current", controller=ctl)["state"] == "unknown"
        f.result()
        assert calls == ["inspect", "fence", "inspect", "inspect"]
        with team.connect() as db, pytest.raises(store.UnresolvedEffect):
            jobs.check_park(db, actor.lineage, 2)
        file.write_bytes(os.urandom(32))
        with pytest.raises(store.UnresolvedEffect):
            ctl.inspect("current", expected_epoch=2)
