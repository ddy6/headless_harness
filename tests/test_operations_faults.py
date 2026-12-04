"""Abrupt exits on a disposable ledger, without native or external effects."""

import json
import os
import subprocess
import sys
from dataclasses import asdict
from functools import partial
from pathlib import Path

import pytest

from harness import dispatch, jobs, lifecycle, mail, store

CRASH_CODE = 73
PAYLOAD = {"fixture": "x" * mail.INLINE_LIMIT}
JOB_ID = "fixture-job"
PROCESS = jobs.ProcessIdentity(None, "fixture-process-start", "fixture-boot")
GRANT = jobs.JobGrant("fixture-grant", "workspace-write", "on-request", {"seconds": 30})


class MarkerController:
    controller_id = "fixture-controller"
    confined = True
    fenced = True

    def __init__(self, directory, *, crash=False):
        self.marker = directory / "controller-marker"
        self.crash = crash

    def start(self, job_id, *, argv, cwd, grant, expected_epoch):
        assert job_id == JOB_ID and not self.marker.exists()
        self.marker.write_text(job_id, encoding="utf-8")
        if self.crash:
            os._exit(CRASH_CODE)
        return self.inspect(job_id, expected_epoch=expected_epoch)

    def inspect(self, job_id, *, expected_epoch):
        assert self.marker.read_text(encoding="utf-8") == job_id
        return jobs.JobObservation(self.controller_id, job_id, PROCESS, jobs.JobState.RUNNING)


def start_job(connect, engine, directory, controller):
    return jobs.start(
        connect,
        engine,
        argv=("fixture-no-exec",),
        cwd=directory,
        grant=GRANT,
        job_id=JOB_ID,
        controller=controller,
    )


def publish(db, directory, engine):
    return mail.publish(
        db,
        directory,
        engine,
        to="review",
        kind="request",
        message_id="fixture-request",
        body=PAYLOAD,
    )


def notice_endpoint(review):
    return dispatch.NoticeEndpoint(review.thread, review.epoch, dispatch.EndpointState.IDLE)


def _worker(directory, point, payload):
    connect = partial(store.connect, directory, "team")
    engine, review = (mail.Root(**payload[name]) for name in ("engine", "review"))
    if point == "start":
        start_job(connect, engine, directory, MarkerController(directory, crash=True))
    elif point == "send":

        def send(attempt):
            (directory / "notice-marker").write_text(attempt.attempt_id, encoding="utf-8")
            os._exit(CRASH_CODE)

        mail.attempt_notice(
            connect, engine, "fixture-request", notice_endpoint(review), sender=send
        )
    else:
        with connect() as db:
            if point == "reserve":
                store.reserve_launch(
                    db,
                    "spare",
                    expected_epoch=0,
                    config_digest="fixture",
                    role_revision="fixture",
                    worktree=str(directory),
                )
                os._exit(CRASH_CODE)
            elif point == "publish-before-commit":

                def stop_before_commit(*_):
                    os._exit(CRASH_CODE)

                store.event = stop_before_commit
                publish(db, directory, engine)
            elif point == "publish-after-commit":
                publish(db, directory, engine)
                os._exit(CRASH_CODE)
            elif point == "claim":
                assert mail.claim(db, review, "fixture-request")
                os._exit(CRASH_CODE)
            elif point == "activate":
                bind = store.bind_in_transaction

                def stop_after_binding(db, reservation, **kwargs):
                    bind(db, reservation, **kwargs)
                    os._exit(CRASH_CODE)

                store.bind_in_transaction = stop_after_binding
                args = payload["activation"]
                proof = args["proof"]
                args["proof"] = lifecycle.WriterProof(
                    **{**proof, "children": frozenset(proof["children"])}
                )
                lifecycle.activate(db, engine, payload["reservation"], **args)
    raise RuntimeError("The requested crash point was not reached")


def crash(team, point, **payload):
    directory, engine, review = team
    process = subprocess.run(
        [sys.executable, "-B", str(Path(__file__).resolve()), str(directory), point],
        input=json.dumps({"engine": asdict(engine), "review": asdict(review), **payload}),
        env={**os.environ, "PYTHONPATH": str(Path(store.__file__).resolve().parents[1])},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert process.returncode == CRASH_CODE, process.stderr


def reopen(team, *, committed_wal=False):
    directory, _, _ = team
    connect = partial(store.connect, directory, "team")
    if committed_wal:
        with (
            pytest.raises(store.UnresolvedEffect, match="pending WAL checkpoint"),
            connect(readonly=True),
        ):
            pytest.fail("A committed WAL is invisible to the immutable reader")
    store.initialize(directory, "team")
    return connect


def test_crash_after_launch_intent_keeps_single_unadopted_reservation(bound_team):
    directory, _, _ = bound_team
    crash(bound_team, "reserve")
    with reopen(bound_team, committed_wal=True)() as db:
        spare = next(row for row in store.seats(db) if row["alias"] == "spare")
        assert (spare["epoch"], spare["launch_state"], spare["native_thread"]) == (
            1,
            "reserved",
            None,
        )
        with pytest.raises(store.StateConflict, match="already has an owner"):
            store.reserve_launch(
                db,
                "spare",
                expected_epoch=1,
                config_digest="fixture",
                role_revision="fixture",
                worktree=str(directory),
            )
        assert (
            db.execute(
                "SELECT COUNT(*) FROM launch_intents WHERE lineage=?", (spare["lineage"],)
            ).fetchone()[0]
            == 1
        )


@pytest.mark.parametrize("committed", [False, True])
def test_immutable_attachment_survives_publish_crash_without_an_extra_envelope(
    bound_team, committed
):
    directory, engine, _ = bound_team
    crash(bound_team, "publish-after-commit" if committed else "publish-before-commit")
    files = list((directory / "attachments").iterdir())
    assert len(files) == 1 and json.loads(files[0].read_bytes()) == PAYLOAD
    with reopen(bound_team, committed_wal=committed)() as db:
        original = mail.inbox(db, "review")
        assert len(original) == int(committed)
        envelope = publish(db, directory, engine)
        assert publish(db, directory, engine) == envelope
        (listed,) = mail.inbox(db, "review")
        assert {field: listed[field] for field in envelope} == envelope
        if committed:
            assert original == [listed]
        assert envelope["digest"] == files[0].name


def test_crash_after_claim_keeps_original_owner_and_reply_dependency(bound_team):
    directory, engine, review = bound_team
    with store.connect(directory, "team") as db:
        request = publish(db, directory, engine)
    crash(bound_team, "claim")
    with reopen(bound_team, committed_wal=True)() as db:
        assert mail.claim(db, review, request["id"]) is None
        claim = db.execute(
            "SELECT id,owner,epoch FROM claims WHERE message=?", (request["id"],)
        ).fetchone()
        assert (claim["owner"], claim["epoch"]) == (review.thread, review.epoch)
        assert mail.read_claim(db, directory, review, review.thread, claim["id"]) == PAYLOAD
        reply = mail.publish(
            db,
            directory,
            review,
            to="engine",
            kind="reply",
            message_id="fixture-reply",
            reply_to=request["id"],
            body={"fixture": True},
        )
        assert (reply["recipient"], reply["reply_to"]) == (engine.lineage, request["id"])
        assert db.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 1


def test_crash_after_notice_preserves_unknown_delivery_and_does_not_resend(bound_team):
    directory, engine, review = bound_team
    with store.connect(directory, "team") as db:
        request = publish(db, directory, engine)
    crash(bound_team, "send")
    connect = reopen(bound_team)

    def forbidden(_):
        pytest.fail("An unknown notice cannot be sent again")

    result = mail.attempt_notice(
        connect, engine, request["id"], notice_endpoint(review), sender=forbidden
    )
    assert result.outcome is dispatch.NoticeOutcome.NOT_RESERVED
    with connect(readonly=True) as db:
        attempt = db.execute("SELECT id,outcome,receipt FROM delivery_attempts").fetchone()
        expected_id = (directory / "notice-marker").read_text(encoding="utf-8")
        assert tuple(attempt) == (expected_id, "unknown", None)
        assert mail.inbox(db, "review")[0]["status"] == "pending"


def test_crash_after_job_start_only_reconciles_original_workload(bound_team):
    directory, engine, _ = bound_team
    crash(bound_team, "start")
    connect = reopen(bound_team)
    original = MarkerController(directory)
    with connect(readonly=True) as db:
        pending = jobs.list_jobs(db, "engine")[0]
        assert pending["state"] == "unknown" and pending["needs_inspection"]
        attempt = db.execute(
            "SELECT id,outcome FROM job_operations WHERE job=?", (JOB_ID,)
        ).fetchone()
        assert attempt["outcome"] == "unknown"
    with pytest.raises(store.UnresolvedEffect, match="existing job"):
        start_job(connect, engine, directory, original)
    recovered = jobs.status(connect, engine, JOB_ID, controller=original)
    assert (recovered["id"], recovered["state"], recovered["controller_id"]) == (
        JOB_ID,
        "running",
        original.controller_id,
    )
    with connect(readonly=True) as db:
        row = db.execute("SELECT id,outcome FROM job_operations WHERE job=?", (JOB_ID,)).fetchone()
        assert tuple(row) == (attempt["id"], "reconciled")


def test_crash_during_activation_keeps_old_writer_parked_and_original_fence_held(bound_team):
    from test_lifecycle import candidate, evidence, park

    directory, engine, _ = bound_team
    connect = partial(store.connect, directory, "team")
    controller = MarkerController(directory)
    start_job(connect, engine, directory, controller)
    with connect() as db:
        handoff = park(db, engine)
        reservation, activation = candidate(db, engine, handoff, "engine")
        fence = lifecycle.reserve_controller_fence(db, engine, reservation, JOB_ID)
    packed = {
        **activation,
        "proof": {**asdict(activation["proof"]), "children": sorted(activation["proof"].children)},
    }
    crash(bound_team, "activate", reservation=reservation, activation=packed)

    with reopen(bound_team)() as db:
        assert lifecycle.generation(db, engine, "parked")["epoch"] == 1
        assert db.execute("SELECT COUNT(*) FROM generations WHERE epoch=2").fetchone()[0] == 0
        assert (
            db.execute(
                "SELECT COUNT(*) FROM writer_receipts WHERE id=?", (activation["proof"].receipt,)
            ).fetchone()[0]
            == 0
        )
        with pytest.raises(store.UnresolvedEffect, match="already reserved"):
            lifecycle.reserve_controller_fence(db, engine, reservation, JOB_ID)
        with pytest.raises(store.UnresolvedEffect, match="original transfer"):
            lifecycle.cancel_candidate(
                db,
                engine,
                reservation,
                absent_intent=reservation["intent"],
                absence_receipt="fixture-absent",
            )
        with pytest.raises(store.UnresolvedEffect):
            lifecycle.resume(db, engine, evidence(db, engine, "reconnected", handoff))
        with pytest.raises(store.UnresolvedEffect, match="receipts must match"):
            lifecycle.activate(db, engine, reservation, **activation)
        proof = jobs.LeaseProof(
            JOB_ID,
            controller.controller_id,
            fence["previous_epoch"],
            fence["next_epoch"],
            PROCESS,
            "fixture-controller-inspected",
        )
        lifecycle.activate(
            db, engine, reservation, **{**activation, "controller_proofs": {JOB_ID: proof}}
        )
        (carried,) = jobs.list_jobs(db, "engine")
        assert carried["epoch"] == 2 and carried["id"] == JOB_ID and carried["needs_inspection"]


if __name__ == "__main__":
    _worker(Path(sys.argv[1]), sys.argv[2], json.load(sys.stdin))
