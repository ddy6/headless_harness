"""Stable, fenced job ownership with optional injected controller operations."""

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Protocol

from . import store
from .actor import JobUnavailable as JobUnavailable
from .mail import Root

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_TERMINAL = {"finished", "cancelled"}
_REFERENCE_LIMIT = 1024


class JobMode(StrEnum):
    SESSION_LOCAL = "session-local"
    OBSERVE_ONLY = "observe-only"
    DURABLE = "durable"


class JobState(StrEnum):
    RUNNING = "running"
    FINISHED = "finished"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


def _identifier(value, label):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError(f"Invalid {label}")
    return value


def _reference(value):
    return (
        isinstance(value, str)
        and bool(value.strip())
        and len(value) <= _REFERENCE_LIMIT
        and all(32 <= ord(char) < 127 for char in value)
    )


@dataclass(frozen=True)
class JobGrant:
    grant_id: str
    sandbox: str
    approval: str
    limits: Mapping[str, int] = field(default_factory=dict)

    def __post_init__(self):
        _identifier(self.grant_id, "grant ID")
        _identifier(self.sandbox, "sandbox")
        _identifier(self.approval, "approval policy")
        limits = dict(self.limits)
        for name, value in limits.items():
            _identifier(name, "resource limit name")
            if type(value) is not int or value < 0:
                raise ValueError("Resource limits must be nonnegative integers")
        object.__setattr__(self, "limits", MappingProxyType(limits))


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int | None
    started: str
    boot_id: str

    def __post_init__(self):
        if self.pid is not None and (type(self.pid) is not int or self.pid < 1):
            raise ValueError("Invalid process ID")
        if not _reference(self.started) or not _reference(self.boot_id):
            raise ValueError("A stable process start and boot identity are required")


@dataclass(frozen=True)
class JobObservation:
    controller_id: str
    job_id: str
    process: ProcessIdentity | None
    state: JobState
    exit_code: int | None = None
    output_ref: str | None = None


@dataclass(frozen=True)
class LeaseProof:
    """Receipt from the controller that fenced the previous epoch for this workload."""

    job_id: str
    controller_id: str
    from_epoch: int
    to_epoch: int
    process: ProcessIdentity
    receipt_id: str


class Controller(Protocol):
    """Injected only by a caller that has independently qualified the adapter."""

    controller_id: str
    confined: bool
    fenced: bool

    def start(
        self, job_id: str, *, argv: tuple[str, ...], cwd: Path, grant: JobGrant, expected_epoch: int
    ) -> JobObservation | None: ...

    def inspect(self, job_id: str, *, expected_epoch: int) -> JobObservation | None: ...

    def cancel(
        self, job_id: str, *, expected_epoch: int, process: ProcessIdentity
    ) -> JobObservation | None: ...

    def result(self, job_id: str, *, expected_epoch: int) -> JobObservation | None: ...


_SELECT = "SELECT j.*, l.alias FROM jobs j JOIN lineages l ON l.id=j.lineage"


def _summary(row):
    return {
        **{
            key: row[key]
            for key in ("id", "alias", "lineage", "epoch", "mode", "state", "exit_code")
        },
        "next_action": (
            "Inspect the original job at its owning terminal or controller."
            if row["state"] in {"running", "unknown"} or row["needs_inspection"]
            else "Read the recorded terminal result."
        ),
        "controller_id": row["controller"],
        "needs_inspection": bool(row["needs_inspection"]),
        "output_available": row["output_ref"] is not None,
    }


def list_jobs(db, alias=None) -> list[dict]:
    """List local metadata without exposing grants, native handles or result refs."""
    query = _SELECT + (" WHERE l.alias=? AND l.retired=0" if alias is not None else "")
    return [
        _summary(row)
        for row in db.execute(query + " ORDER BY j.rowid", (alias,) if alias is not None else ())
    ]


def _actor(db, root: Root) -> None:
    row = db.execute(
        """SELECT g.native_thread FROM lineages l JOIN generations g ON g.lineage=l.id AND g.epoch=l.epoch
        WHERE l.id=? AND l.epoch=? AND l.retired=0 AND g.phase='active'""",
        (root.lineage, root.epoch),
    ).fetchone()
    if row is None or not row["native_thread"] or row["native_thread"] != root.thread:
        raise store.StateConflict("The caller no longer owns the active job generation")


def _find(db, job_id):
    return db.execute(_SELECT + " WHERE j.id=?", (job_id,)).fetchone()


def _owned(db, root, job_id, *, terminal_history=False):
    _actor(db, root)
    row = _find(db, job_id)
    if row is None or row["lineage"] != root.lineage:
        raise store.StateConflict("No such job for the current lineage")
    if (row["epoch"], row["owner"]) != (root.epoch, root.thread) and not (
        terminal_history and row["state"] in _TERMINAL
    ):
        raise store.StateConflict("The job lease belongs to a different generation")
    return row


def _process(row):
    return ProcessIdentity(**json.loads(row["process"])) if row["process"] is not None else None


def _create(
    db,
    root,
    job_id,
    mode,
    *,
    controller=None,
    handle=None,
    process=None,
    state=JobState.UNKNOWN,
    exit_code=None,
    output_ref=None,
    grant_digest=None,
    request_digest=None,
    limits=None,
):
    db.execute(
        """INSERT INTO jobs(id,lineage,epoch,owner,mode,controller,session_handle,process,state,
            exit_code,output_ref,grant_digest,request_digest,limits,needs_inspection)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            job_id,
            root.lineage,
            root.epoch,
            root.thread,
            mode,
            controller,
            handle,
            store.encoded(asdict(process)) if process is not None else None,
            state,
            exit_code,
            output_ref,
            grant_digest,
            request_digest,
            store.encoded(limits or {}),
            int(state is JobState.UNKNOWN),
        ),
    )
    store.event(db, "job-registered", root.lineage, root.epoch, {"id": job_id, "mode": mode})


def _session_handle(handle):
    if type(handle) is int and handle >= 0:
        handle = str(handle)
    if not _reference(handle):
        raise ValueError("Invalid session-local handle")
    return handle


def register_session(db, root: Root, job_id: str, handle: str | int) -> dict:
    """Record a native handle already owned by this exact interactive session."""
    _identifier(job_id, "job ID")
    handle = _session_handle(handle)
    with store.transaction(db):
        _actor(db, root)
        if _find(db, job_id) is not None:
            row = _owned(db, root, job_id)
            if (row["mode"], row["session_handle"]) != (JobMode.SESSION_LOCAL, handle):
                raise store.StateConflict("The job ID already binds different work")
            return _summary(row)
        if db.execute(
            "SELECT 1 FROM jobs WHERE owner=? AND session_handle=?",
            (root.thread, handle),
        ).fetchone():
            raise store.StateConflict("The original handle already has a stable job ID")
        _create(db, root, job_id, JobMode.SESSION_LOCAL, handle=handle, state=JobState.RUNNING)
        return _summary(_find(db, job_id))


def record_session_result(
    db, root: Root, job_id: str, handle: str | int, *, exit_code: int, output_ref: str | None = None
) -> dict:
    """Record an observed exit of the original parent's session-local handle."""
    if type(exit_code) is not int or (output_ref is not None and not _reference(output_ref)):
        raise ValueError("Invalid session result")
    with store.transaction(db):
        row = _owned(db, root, job_id)
        if (row["mode"], row["session_handle"]) != (JobMode.SESSION_LOCAL, _session_handle(handle)):
            raise store.StateConflict("The result belongs to a different session-local job")
        if row["state"] == JobState.FINISHED:
            if (row["exit_code"], row["output_ref"]) != (exit_code, output_ref):
                raise store.StateConflict("The job already has a different terminal result")
            return _summary(row)
        db.execute(
            "UPDATE jobs SET state='finished', exit_code=?, output_ref=?, revision=revision+1 WHERE id=?",
            (exit_code, output_ref, job_id),
        )
        return _summary(_find(db, job_id))


def _valid_observation(observation, job_id, controller_id, original=None):
    return (
        isinstance(observation, JobObservation)
        and observation.job_id == job_id
        and observation.controller_id == controller_id
        and isinstance(observation.process, ProcessIdentity)
        and (original is None or observation.process == original)
        and isinstance(observation.state, JobState)
        and observation.state is not JobState.UNKNOWN
        and (observation.exit_code is None or type(observation.exit_code) is int)
        and (observation.state is not JobState.FINISHED or observation.exit_code is not None)
        and (observation.state is not JobState.RUNNING or observation.exit_code is None)
        and (observation.output_ref is None or _reference(observation.output_ref))
    )


def register_observation(db, root: Root, job_id: str, observation: JobObservation) -> dict:
    """Record an already authorized external job without granting mutation."""
    _identifier(job_id, "job ID")
    controller = _identifier(observation.controller_id, "controller ID")
    if not _valid_observation(observation, job_id, controller):
        raise ValueError("An observe-only job requires a stable job and process observation")
    with store.transaction(db):
        _actor(db, root)
        if _find(db, job_id) is not None:
            row = _owned(db, root, job_id)
            if (row["mode"], row["controller"], _process(row)) != (
                JobMode.OBSERVE_ONLY,
                controller,
                observation.process,
            ):
                raise store.StateConflict("The job ID already binds different work")
            return _summary(row)
        _create(
            db,
            root,
            job_id,
            JobMode.OBSERVE_ONLY,
            controller=controller,
            process=observation.process,
            state=observation.state,
            exit_code=observation.exit_code,
            output_ref=observation.output_ref,
        )
        return _summary(_find(db, job_id))


def _controller_id(controller: Controller | None, *, mutation: bool) -> str:
    if controller is None or (
        mutation and not (controller.confined is True and controller.fenced is True)
    ):
        raise JobUnavailable(
            "No qualified confined and fenced controller is available for job mutation"
        )
    return _identifier(controller.controller_id, "controller ID")


def _pending(db, job_id):
    return db.execute(
        "SELECT * FROM job_operations WHERE job=? AND outcome='unknown'", (job_id,)
    ).fetchone()


def _reserve(db, root, job_id, kind):
    if _pending(db, job_id) is not None:
        raise store.UnresolvedEffect("Reconcile the original job operation through its controller")
    if db.execute("SELECT 1 FROM job_operations WHERE job=? AND kind=?", (job_id, kind)).fetchone():
        raise store.StateConflict("This job operation already has a terminal receipt")
    operation = store.new_id()
    db.execute(
        "INSERT INTO job_operations VALUES(?,?,?,?,'unknown')",
        (operation, job_id, root.epoch, kind),
    )
    db.execute(
        "UPDATE jobs SET state='unknown',needs_inspection=1,revision=revision+1 WHERE id=?",
        (job_id,),
    )
    store.event(
        db,
        "job-intent",
        root.lineage,
        root.epoch,
        {"id": job_id, "operation": operation, "kind": kind},
    )


def _observe(connect, root, snapshot, operation, *, attempt_kind=None):
    """Call the adapter without a ledger lock, then reconcile the exact lease."""
    try:
        observed = operation()
    except Exception:
        observed = None
    job_id = snapshot["id"]
    with connect() as db, store.transaction(db):
        row = _owned(db, root, job_id)
        if row["revision"] != snapshot["revision"]:
            raise store.StateConflict("The job changed while the controller was being observed")
        original = _process(row)
        if not _valid_observation(observed, job_id, row["controller"], original):
            if row["state"] not in _TERMINAL and (
                row["state"] != JobState.UNKNOWN or not row["needs_inspection"]
            ):
                db.execute(
                    "UPDATE jobs SET state='unknown',needs_inspection=1,revision=revision+1 WHERE id=?",
                    (job_id,),
                )
            return _find(db, job_id)

        pending = _pending(db, job_id)
        if pending and pending["kind"] == "cancel" and observed.state is JobState.RUNNING:
            return row
        if row["state"] in _TERMINAL:
            if (
                observed.state != row["state"]
                or (row["exit_code"] is not None and observed.exit_code != row["exit_code"])
                or (
                    row["output_ref"]
                    and observed.output_ref
                    and row["output_ref"] != observed.output_ref
                )
            ):
                raise store.StateConflict("The controller contradicts an existing terminal result")
        db.execute(
            """UPDATE jobs SET process=?,state=?,exit_code=?,output_ref=COALESCE(?,output_ref),
            needs_inspection=0,revision=revision+1 WHERE id=?""",
            (
                store.encoded(asdict(observed.process)),
                observed.state,
                observed.exit_code,
                observed.output_ref,
                job_id,
            ),
        )
        if pending:
            confirmed = pending["kind"] == attempt_kind and (
                pending["kind"] != "cancel" or observed.state is JobState.CANCELLED
            )
            # A later terminal observation closes the resource without attributing its exit to cancel.
            db.execute(
                "UPDATE job_operations SET outcome=? WHERE id=?",
                ("confirmed" if confirmed else "reconciled", pending["id"]),
            )
        store.event(
            db, "job-observed", root.lineage, root.epoch, {"id": job_id, "state": observed.state}
        )
        return _find(db, job_id)


def start(
    connect,
    root: Root,
    *,
    argv: Sequence[str],
    cwd: Path,
    grant: JobGrant,
    controller: Controller | None = None,
    job_id: str | None = None,
) -> dict:
    """Reserve one durable start under the approved, inherited controller grant."""
    controller_id = _controller_id(controller, mutation=True)
    if not isinstance(grant, JobGrant):
        raise ValueError("An approved controller grant is required")
    if isinstance(argv, (str, bytes)):
        raise ValueError("A job requires an argument vector")
    args = tuple(argv)
    if (
        not args
        or not args[0]
        or any(not isinstance(value, str) or "\0" in value for value in args)
    ):
        raise ValueError("A job requires an argument vector")
    directory = Path(cwd)
    if not directory.is_absolute():
        raise ValueError("A job requires its original absolute working directory")
    job_id = _identifier(store.new_id() if job_id is None else job_id, "job ID")
    grant_digest = store.fingerprint(
        store.encoded(
            {
                "id": grant.grant_id,
                "sandbox": grant.sandbox,
                "approval": grant.approval,
                "limits": dict(grant.limits),
            }
        )
    )
    request_digest = store.fingerprint(store.encoded([args, str(directory), grant_digest]))
    with connect() as db, store.transaction(db):
        _actor(db, root)
        if _find(db, job_id) is not None:
            row = _owned(db, root, job_id)
            if (row["mode"], row["controller"], row["request_digest"]) != (
                JobMode.DURABLE,
                controller_id,
                request_digest,
            ):
                raise store.StateConflict("The job ID already binds different work")
            if _pending(db, job_id) is not None:
                raise store.UnresolvedEffect("Reconcile the existing job through its controller")
            return _summary(row)
        _create(
            db,
            root,
            job_id,
            JobMode.DURABLE,
            controller=controller_id,
            grant_digest=grant_digest,
            request_digest=request_digest,
            limits=dict(grant.limits),
        )
        _reserve(db, root, job_id, "start")
        snapshot = _find(db, job_id)
    return _summary(
        _observe(
            connect,
            root,
            snapshot,
            lambda: controller.start(
                job_id,
                argv=args,
                cwd=directory,
                grant=grant,
                expected_epoch=root.epoch,
            ),
            attempt_kind="start",
        )
    )


def _read_job(connect, root, job_id, controller, *, result_only=False):
    with connect() as db:
        row = _owned(db, root, job_id, terminal_history=True)
        if result_only and row["needs_inspection"] and row["epoch"] == root.epoch:
            raise store.StateConflict("Inspect the current job through its controller first")
        if controller is None or row["epoch"] != root.epoch:
            return row
        if row["mode"] == JobMode.SESSION_LOCAL:
            raise JobUnavailable("Inspect the native handle in its original session")
        controller_id = _controller_id(controller, mutation=row["mode"] == JobMode.DURABLE)
        if controller_id != row["controller"]:
            raise store.StateConflict("The job belongs to a different controller")
    observe = controller.result if result_only else controller.inspect
    return _observe(connect, root, row, lambda: observe(job_id, expected_epoch=root.epoch))


def status(connect, root: Root, job_id: str, *, controller: Controller | None = None) -> dict:
    """Inspect the same job ID and controller, or report local metadata."""
    return _summary(_read_job(connect, root, job_id, controller))


def result(connect, root: Root, job_id: str, *, controller: Controller | None = None) -> dict:
    """Return the recorded result reference for the authorized lineage."""
    row = _read_job(connect, root, job_id, controller, result_only=True)
    return {**_summary(row), "output_ref": row["output_ref"]}


def cancel(connect, root: Root, job_id: str, *, controller: Controller | None = None) -> dict:
    """Reserve one cancel and require the controller to fence it to the exact live process."""
    controller_id = _controller_id(controller, mutation=True)
    with connect() as db, store.transaction(db):
        row = _owned(db, root, job_id)
        if row["mode"] != JobMode.DURABLE:
            raise JobUnavailable("This job has no durable mutation authority")
        if controller_id != row["controller"]:
            raise store.StateConflict("The job belongs to a different controller")
        if _pending(db, job_id) is not None:
            raise store.UnresolvedEffect(
                "Reconcile the original job operation through its controller"
            )
        if row["state"] in _TERMINAL:
            return _summary(row)
        process = _process(row)
        if row["needs_inspection"] or row["state"] != JobState.RUNNING or process is None:
            raise store.StateConflict(
                "Inspect the current job through its controller before cancellation"
            )
        _reserve(db, root, job_id, "cancel")
        snapshot = _find(db, job_id)
    return _summary(
        _observe(
            connect,
            root,
            snapshot,
            lambda: controller.cancel(
                job_id,
                expected_epoch=root.epoch,
                process=process,
            ),
            attempt_kind="cancel",
        )
    )


def _resources(db, lineage, epoch):
    return db.execute(
        _SELECT + " WHERE j.lineage=? AND j.epoch=? ORDER BY j.rowid", (lineage, epoch)
    ).fetchall()


def handoff_jobs(db, lineage, epoch) -> list[dict]:
    """Return private job identity, resource limits and unresolved attempts for a handoff."""
    records = []
    for row in _resources(db, lineage, epoch):
        pending = _pending(db, row["id"])
        records.append(
            {
                **_summary(row),
                "owner": row["owner"],
                "session_handle": row["session_handle"],
                "process": json.loads(row["process"]) if row["process"] is not None else None,
                "grant_digest": row["grant_digest"],
                "limits": json.loads(row["limits"]),
                "pending_operation": dict(pending) if pending else None,
            }
        )
    return records


def _check_parked_resources(db, rows):
    for row in rows:
        if _pending(db, row["id"]) is not None or row["state"] == JobState.UNKNOWN:
            raise store.UnresolvedEffect(f"Reconcile job {row['id']} before parking or transfer")
        if row["state"] in _TERMINAL:
            continue
        if row["mode"] == JobMode.SESSION_LOCAL:
            raise store.StateConflict(
                f"Resolve the original session-local job {row['id']} before parking or transfer"
            )
        if row["needs_inspection"] or _process(row) is None:
            raise store.StateConflict(
                f"Inspect the stable controller for job {row['id']} before parking or transfer"
            )


def check_park(db, lineage, epoch) -> None:
    _check_parked_resources(db, _resources(db, lineage, epoch))


def check_retire(db, lineage, epoch) -> None:
    for row in _resources(db, lineage, epoch):
        if _pending(db, row["id"]) is not None or row["state"] not in _TERMINAL:
            raise store.StateConflict(f"Resolve outstanding job {row['id']} before retirement")


def transfer_jobs(db, lineage, from_epoch, to_epoch, proofs: Mapping[str, LeaseProof]) -> None:
    """Transfer safe outstanding work inside the caller's activation transaction."""
    if not db.in_transaction:
        raise store.StateConflict("Job lease transfer requires the activation transaction")
    if type(from_epoch) is not int or type(to_epoch) is not int or to_epoch != from_epoch + 1:
        raise store.StateConflict("Job lease transfer requires the exact successor epoch")
    generations = db.execute(
        "SELECT epoch,native_thread FROM generations WHERE lineage=? AND epoch IN (?,?)",
        (lineage, from_epoch, to_epoch),
    ).fetchall()
    owners = {row["epoch"]: row["native_thread"] for row in generations}
    if (
        not owners.get(from_epoch)
        or not owners.get(to_epoch)
        or owners[from_epoch] == owners[to_epoch]
    ):
        raise store.StateConflict("Both job generations require distinct verified native bindings")
    rows = _resources(db, lineage, from_epoch)
    _check_parked_resources(db, rows)
    changes = []
    for row in rows:
        if row["state"] in _TERMINAL:
            continue
        if row["owner"] != owners[from_epoch]:
            raise store.StateConflict("The predecessor does not own the job lease")
        receipt = None
        if row["mode"] == JobMode.DURABLE:
            proof = proofs.get(row["id"])
            if (
                not isinstance(proof, LeaseProof)
                or type(proof.from_epoch) is not int
                or type(proof.to_epoch) is not int
                or not _reference(proof.receipt_id)
                or (
                    proof.job_id,
                    proof.controller_id,
                    proof.from_epoch,
                    proof.to_epoch,
                    proof.process,
                )
                != (row["id"], row["controller"], from_epoch, to_epoch, _process(row))
            ):
                raise store.StateConflict(
                    f"Job {row['id']} requires verified exact controller fencing"
                )
            receipt = proof.receipt_id
        changes.append((row["id"], receipt))
    for job_id, receipt in changes:
        db.execute(
            "UPDATE jobs SET epoch=?,owner=?,needs_inspection=1,fence_receipt=?,revision=revision+1 WHERE id=?",
            (to_epoch, owners[to_epoch], receipt, job_id),
        )
        store.event(
            db, "job-transferred", lineage, to_epoch, {"id": job_id, "previous_epoch": from_epoch}
        )
