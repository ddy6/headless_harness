"""A private operator-pinned local lease for an already running, cooperating process.

The controller owns the process throughout. There is no command submission, PID signalling,
shell, process import by name, or automatic recovery of an uncertain lease change.
"""

import hashlib
import hmac
import json
import os
import secrets
import socket
import stat
import time
from pathlib import Path

from . import discovery, graph, jobs, named, peer_links, store
from .batches import _private
from .lanes import DIGEST, digest, exact, require, token

EVENT = "process-lease-approved"


def _channel(grant):
    path = Path(grant["endpoint"])
    graph.require_private_path(path)
    info = path.lstat()
    require(
        path.is_absolute()
        and path.resolve() == path
        and stat.S_ISSOCK(info.st_mode)
        and info.st_uid == os.getuid()
        and discovery._private_node(path.parent, directory=True),
        "Use a private local controller socket.",
    )
    key = _private(grant["key_file"])
    require(
        len(key) == 32 and hashlib.sha256(key).hexdigest() == grant["key_digest"],
        "The controller credential changed.",
    )
    return key, [info.st_dev, info.st_ino, info.st_ctime_ns]


def configure(name, path, confirm):
    """A deliberate capability grant to one already admitted original and one transition."""
    repo, proof = named.resolve(name)
    require(repo.partition and proof["generation"], "Select an active independent managed owner.")
    dep = discovery.deployment_for(repo)
    from .migration import _unique

    grant = json.loads(_private(str(Path(path).absolute())), object_pairs_hook=_unique)
    exact(
        grant,
        "controller job process checkpoint grant deployment lineage epoch thread endpoint key_file key_digest expiry",
    )
    lineage, epoch, thread = proof["generation"]
    require(
        [grant["deployment"], grant["lineage"], grant["epoch"], grant["thread"]]
        == [dep.id, lineage, epoch, thread]
        and type(grant["epoch"]) is int
        and type(grant["expiry"]) is int
        and time.time() < grant["expiry"] <= time.time() + 86400,
        "Review the exact original generation and a bounded controller grant.",
    )
    for k in ("job", "controller"):
        token(grant[k])
    for k in ("checkpoint", "grant", "key_digest"):
        require(
            isinstance(grant[k], str) and DIGEST.fullmatch(grant[k]),
            "Require private SHA-256 evidence.",
        )
    exact(grant["process"], "pid started boot_id")
    require(jobs.ProcessIdentity(**grant["process"]).pid, "Require stable process identity.")
    require(
        all(isinstance(grant[k], str) for k in ("endpoint", "key_file")),
        "Review private controller paths.",
    )
    _, node = _channel(grant)
    data = dict(scope=grant, node=node, binding=proof["id"])
    review = digest(data)
    with store.connect(dep.directory, dep.id, readonly=confirm is None) as db:
        from . import refresh

        row = next((s for s in store.seats(db) if s["lineage"] == lineage), None)
        require(
            row
            and row["epoch"] == epoch
            and row["native_thread"] == thread
            and store.writer_admission(db, lineage, epoch)
            and not jobs._find(db, grant["job"]),
            "Verify the admitted owner and unused job key.",
        )
        refresh.guard_reconnect(db, row)
        require(not load(db, lineage), "A controller is already pinned for this lineage.")
        if confirm is not None:
            require(confirm == review, "The controller review changed.")
            with store.transaction(db):
                store.event(db, EVENT, lineage, epoch, data)
    return dict(
        review=review,
        saved=confirm is not None,
        scope={k: v for k, v in grant.items() if k not in ("endpoint", "key_file", "key_digest")},
        action="Reconnect the exact original before registering the running job."
        if confirm
        else "Verify controller confinement and atomic fencing before approval.",
    )


def load(db, lineage):
    row = db.execute(
        "SELECT detail FROM events WHERE lineage=? AND kind=? ORDER BY seq DESC LIMIT 1",
        (lineage, EVENT),
    ).fetchone()
    if row:
        return Controller(json.loads(row[0]))


class Controller:
    # Only the fixed lease protocol is exposed. No arbitrary RPCs or process creation.
    confined = fenced = True

    def __init__(self, pin):
        self.pin = pin
        self.g = pin["scope"]
        self.controller_id = self.g["controller"]
        self.process = jobs.ProcessIdentity(**self.g["process"])

    def request(self, op, job, epoch):
        g = self.g
        require(
            type(epoch) is int
            and job == g["job"]
            and epoch in (g["epoch"], g["epoch"] + 1)
            and op in ("inspect", "fence")
            and (op == "inspect" or epoch == g["epoch"]),
            "Out of scope lease operation.",
        )
        try:
            last = time.time()

            def check():
                nonlocal last
                key, node = _channel(g)
                now = time.time()
                require(
                    self.pin["node"] == node and last <= now < g["expiry"],
                    "Controller grant changed or expired.",
                )
                last = now
                return key

            key = check()
            req = dict(
                operation=op,
                nonce=secrets.token_hex(24),
                epoch=epoch,
                scope={
                    k: v for k, v in g.items() if k not in ("key_file", "key_digest", "endpoint")
                },
            )

            def sign(kind, data):
                return hmac.new(key, store.encoded([kind, data]).encode(), "sha256").hexdigest()

            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(3)
                client.connect(g["endpoint"])
                frame = store.encoded(dict(request=req, mac=sign("request", req))).encode() + b"\n"
                check()
                client.sendall(frame)
                with client.makefile("rb") as stream:
                    from .migration import _unique

                    line = stream.readline(8193)
                    require(
                        len(line) <= 8192 and line.endswith(b"\n"),
                        "Incomplete controller response.",
                    )
                    data = json.loads(line, object_pairs_hook=_unique)
            check()
            exact(data, "response mac")
            response = data["response"]
            require(
                isinstance(data["mac"], str)
                and hmac.compare_digest(data["mac"], sign("response", [req, response]))
                and time.time() < g["expiry"],
                "Unverified controller response.",
            )
            exact(response, "epoch process checkpoint state exit_code receipt")
            require(
                type(response["epoch"]) is int
                and response["epoch"] == epoch + (op == "fence")
                and store.encoded(response["process"]) == store.encoded(g["process"])
                and response["checkpoint"] == g["checkpoint"]
                and isinstance(response["receipt"], str)
                and DIGEST.fullmatch(response["receipt"]),
                "Changed process or checkpoint.",
            )
            require(
                (response["state"] == "running" and response["exit_code"] is None)
                or (
                    op == "inspect"
                    and response["state"] == "finished"
                    and type(response["exit_code"]) is int
                ),
                "Controller did not verify job state.",
            )
            check()
            return response
        except (ValueError, TypeError, KeyError, OSError, OverflowError, RecursionError) as error:
            raise store.UnresolvedEffect(
                "Inspect the original controller and lease. Do not replay a fence."
            ) from error

    def inspect(self, job_id, *, expected_epoch):
        row = self.request("inspect", job_id, expected_epoch)
        return jobs.JobObservation(
            self.controller_id,
            job_id,
            self.process,
            jobs.JobState(row["state"]),
            row["exit_code"],
            row["receipt"],
        )

    def fence(self, job_id, *, previous, next_epoch):
        require(
            type(next_epoch) is int and next_epoch == previous + 1,
            "Only the immediate successor can receive this job.",
        )
        row = self.request("fence", job_id, previous)
        return jobs.LeaseProof(
            job_id, self.controller_id, previous, next_epoch, self.process, row["receipt"]
        )


def operate(box, actor, request):
    exact(request, "op job")
    key = token(request["job"])
    with box.connect() as db:
        peer_links.verify_actor(db, actor)
        controller = load(db, actor.lineage)
        require(
            controller
            and controller.g["job"] == key
            and controller.g["deployment"] == box.deployment.id
            and isinstance(box.controllers.get(controller.controller_id), Controller)
            and digest(box.controllers[controller.controller_id].pin) == digest(controller.pin),
            "Reconnect the exact owner with the approved controller.",
        )
        if request["op"] == "process-register":
            require(
                actor.epoch == controller.g["epoch"]
                and actor.thread == controller.g["thread"]
                and not jobs._find(db, key),
                "Only the original actor can register this job once.",
            )
            result = controller.inspect(key, expected_epoch=actor.epoch)
            require(
                result.state == jobs.JobState.RUNNING, "Require an already running controller job."
            )
            with store.transaction(db):
                jobs._create(
                    db,
                    actor,
                    key,
                    jobs.JobMode.DURABLE,
                    controller=controller.controller_id,
                    process=result.process,
                    state=result.state,
                    grant_digest=controller.g["grant"],
                    request_digest=digest(controller.pin),
                    output_ref=result.output_ref,
                )
            return jobs._summary(jobs._find(db, key))
        require(request["op"] == "process-status", "Use process-register or process-status.")
        row = jobs._owned(db, actor, key)
        require(
            row["request_digest"] == digest(controller.pin)
            and row["grant_digest"] == controller.g["grant"],
            "Keep the original controller and process grant.",
        )
    return jobs.status(box.connect, actor, key, controller=controller)
