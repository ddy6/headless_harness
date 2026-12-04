from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from harness import jobs, store
from harness.mail import Root

DEPLOYMENT = "fixture-deployment"
PROCESS = jobs.ProcessIdentity(123, "first-start", "boot-1")
GRANT = jobs.JobGrant("grant-1", "workspace-write", "on-request", {"seconds": 30})


@dataclass(frozen=True)
class Team:
    directory: Path
    root: Root

    def connect(self, *, readonly=False):
        return store.connect(self.directory, DEPLOYMENT, readonly=readonly)


@pytest.fixture
def team(tmp_path):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    store.initialize(state, DEPLOYMENT)
    with store.connect(state, DEPLOYMENT) as db:
        reservation = store.reserve_launch(
            db,
            "engine",
            expected_epoch=0,
            config_digest="config",
            role_revision="role",
            worktree=str(tmp_path),
        )
        store.launch_attempt(db, reservation)
        store.commit_binding(
            db,
            reservation,
            parent="fixture-parent-1",
            endpoint="fixture-endpoint",
            policy={"source": "fixture"},
            children=[],
        )
    return Team(state, Root(reservation["lineage"], 1, "fixture-parent-1"))


class FixtureController:
    controller_id = "fixture-controller"
    confined = True
    fenced = True

    def __init__(self, team):
        self.team = team
        self.calls = []
        self.jobs = {}
        self.fail_start = False
        self.fail_cancel = False

    def start(self, job_id, *, argv, cwd, grant, expected_epoch):
        with self.team.connect(readonly=True) as db:
            row = db.execute(
                "SELECT kind,outcome FROM job_operations WHERE job=?", (job_id,)
            ).fetchone()
            assert tuple(row) == ("start", "unknown")
        assert job_id not in self.jobs
        self.calls.append(("start", job_id, argv, cwd, grant, expected_epoch))
        observed = jobs.JobObservation(self.controller_id, job_id, PROCESS, jobs.JobState.RUNNING)
        self.jobs[job_id] = (expected_epoch, observed)
        if self.fail_start:
            raise TimeoutError("simulated lost start receipt")
        return observed

    def inspect(self, job_id, *, expected_epoch):
        self.calls.append(("inspect", job_id, expected_epoch))
        lease, observed = self.jobs[job_id]
        if self.fenced and lease != expected_epoch:
            return None
        return observed

    def cancel(self, job_id, *, expected_epoch, process):
        with self.team.connect(readonly=True) as db:
            row = db.execute(
                "SELECT outcome FROM job_operations WHERE job=? AND kind='cancel'", (job_id,)
            ).fetchone()
            assert row["outcome"] == "unknown"
        self.calls.append(("cancel", job_id, expected_epoch, process))
        lease, observed = self.jobs[job_id]
        if self.fail_cancel:
            raise TimeoutError("simulated lost cancel receipt")
        if (lease, observed.process) != (expected_epoch, process):
            return None
        cancelled = replace(observed, state=jobs.JobState.CANCELLED, output_ref="fixture-output")
        self.jobs[job_id] = (lease, cancelled)
        return cancelled

    def result(self, job_id, *, expected_epoch):
        self.calls.append(("result", job_id, expected_epoch))
        lease, observed = self.jobs[job_id]
        return observed if expected_epoch == lease else None

    def fence(self, job_id, from_epoch, to_epoch):
        lease, observed = self.jobs[job_id]
        assert lease == from_epoch
        self.jobs[job_id] = (to_epoch, observed)
        return jobs.LeaseProof(
            job_id, self.controller_id, from_epoch, to_epoch, observed.process, "fixture-fence"
        )


def start(team, controller, *, job_id="job-1"):
    return jobs.start(
        team.connect,
        team.root,
        job_id=job_id,
        argv=("fixture", "argument with space", ""),
        cwd=team.directory,
        grant=GRANT,
        controller=controller,
    )


def successor(db, root):
    epoch = root.epoch + 1
    thread = f"fixture-parent-{epoch}"
    db.execute(
        "UPDATE generations SET phase='superseded' WHERE lineage=? AND epoch=?",
        (root.lineage, root.epoch),
    )
    db.execute(
        """INSERT INTO generations(lineage,epoch,phase,config_digest,role_revision,worktree,native_thread)
                SELECT lineage,?,'active',config_digest,role_revision,worktree,? FROM generations
                WHERE lineage=? AND epoch=?""",
        (epoch, thread, root.lineage, root.epoch),
    )
    db.execute("UPDATE lineages SET epoch=? WHERE id=?", (epoch, root.lineage))
    return Root(root.lineage, epoch, thread)


def test_start_is_unavailable_without_a_confined_and_fenced_controller(team):
    adapter = FixtureController(team)
    adapter.confined = False
    with pytest.raises(jobs.JobUnavailable):
        start(team, None)
    with pytest.raises(jobs.JobUnavailable):
        start(team, adapter)
    assert adapter.calls == []
    with team.connect(readonly=True) as db:
        assert jobs.list_jobs(db) == []


def test_verified_transfer_keeps_one_workload_requires_first_inspection_and_fences_old_root(team):
    adapter = FixtureController(team)
    running = start(team, adapter)
    assert running["state"] == "running" and running["id"] == "job-1"
    assert start(team, adapter) == running
    assert adapter.calls == [
        ("start", "job-1", ("fixture", "argument with space", ""), team.directory, GRANT, 1)
    ]
    with team.connect() as db:
        handoff = jobs.handoff_jobs(db, team.root.lineage, 1)[0]
        assert handoff["process"] == {"pid": 123, "started": "first-start", "boot_id": "boot-1"}
        assert handoff["limits"] == {"seconds": 30} and handoff["grant_digest"]
        jobs.check_park(db, team.root.lineage, 1)
        with pytest.raises(store.StateConflict, match="outstanding job"):
            jobs.check_retire(db, team.root.lineage, 1)

    proof = adapter.fence("job-1", 1, 2)
    with team.connect() as db, store.transaction(db):
        new = successor(db, team.root)
        jobs.transfer_jobs(db, team.root.lineage, 1, 2, {"job-1": proof})
    assert jobs.status(team.connect, new, "job-1")["needs_inspection"]
    with pytest.raises(store.StateConflict, match="active job generation"):
        jobs.cancel(team.connect, team.root, "job-1", controller=adapter)
    with pytest.raises(store.StateConflict, match="Inspect the current job"):
        jobs.cancel(team.connect, new, "job-1", controller=adapter)
    with pytest.raises(store.StateConflict, match="Inspect the current job"):
        jobs.result(team.connect, new, "job-1", controller=adapter)
    assert [call[0] for call in adapter.calls] == ["start"]

    status = jobs.status(team.connect, new, "job-1", controller=adapter)
    assert status["epoch"] == 2 and status["state"] == "running" and not status["needs_inspection"]
    assert jobs.cancel(team.connect, new, "job-1", controller=adapter)["state"] == "cancelled"
    assert (
        jobs.result(team.connect, new, "job-1", controller=adapter)["output_ref"]
        == "fixture-output"
    )
    assert [call[0] for call in adapter.calls] == ["start", "inspect", "cancel", "result"]
    assert adapter.calls[-2] == ("cancel", "job-1", 2, PROCESS)
    assert len(adapter.jobs) == 1


def test_transfer_rejects_missing_or_wrong_proof_without_moving_other_leases(team):
    adapter = FixtureController(team)
    start(team, adapter, job_id="first")
    start(team, adapter, job_id="second")
    first = adapter.fence("first", 1, 2)
    second = adapter.fence("second", 1, 2)
    with team.connect() as db, store.transaction(db):
        successor(db, team.root)
        for proof in (
            None,
            replace(second, process=replace(PROCESS, started="other-start")),
            replace(second, from_epoch=0),
            replace(second, controller_id="other"),
        ):
            with pytest.raises(
                store.StateConflict, match="second requires verified exact controller fencing"
            ):
                jobs.transfer_jobs(db, team.root.lineage, 1, 2, {"first": first, "second": proof})
            assert {job["epoch"] for job in jobs.list_jobs(db)} == {1}


def test_lost_start_receipt_reconciles_at_same_controller_without_start_replay(team):
    adapter = FixtureController(team)
    adapter.fail_start = True
    observed = start(team, adapter)
    assert observed["state"] == "unknown" and observed["needs_inspection"]
    with pytest.raises(store.UnresolvedEffect, match="existing job"):
        start(team, adapter)
    with team.connect() as db:
        with pytest.raises(store.UnresolvedEffect, match="Reconcile job"):
            jobs.check_park(db, team.root.lineage, 1)
        assert (
            jobs.handoff_jobs(db, team.root.lineage, 1)[0]["pending_operation"]["kind"] == "start"
        )
    other = FixtureController(team)
    other.controller_id = "other-controller"
    with pytest.raises(store.StateConflict, match="different controller"):
        jobs.status(team.connect, team.root, "job-1", controller=other)
    assert not other.calls
    actual = jobs.status(team.connect, team.root, "job-1", controller=adapter)
    assert actual["state"] == "running" and not actual["needs_inspection"]
    assert [call[0] for call in adapter.calls] == ["start", "inspect"]
    with team.connect(readonly=True) as db:
        assert db.execute("SELECT outcome FROM job_operations").fetchone()[0] == "reconciled"


def test_lost_cancel_receipt_and_natural_exit_are_reconciled_without_assuming_cancel(team):
    adapter = FixtureController(team)
    start(team, adapter)
    adapter.fail_cancel = True
    assert jobs.cancel(team.connect, team.root, "job-1", controller=adapter)["state"] == "unknown"
    assert jobs.status(team.connect, team.root, "job-1", controller=adapter)["state"] == "unknown"
    with pytest.raises(store.UnresolvedEffect):
        jobs.cancel(team.connect, team.root, "job-1", controller=adapter)
    _, prior = adapter.jobs["job-1"]
    adapter.jobs["job-1"] = (1, replace(prior, state=jobs.JobState.FINISHED, exit_code=0))
    assert jobs.status(team.connect, team.root, "job-1", controller=adapter)["state"] == "finished"
    assert [call[0] for call in adapter.calls].count("cancel") == 1
    with team.connect(readonly=True) as db:
        assert (
            db.execute("SELECT outcome FROM job_operations WHERE kind='cancel'").fetchone()[0]
            == "reconciled"
        )
        jobs.check_retire(db, team.root.lineage, 1)


@pytest.mark.parametrize(
    "process", [replace(PROCESS, started="reused"), replace(PROCESS, boot_id="reboot")]
)
def test_cancel_is_fenced_to_original_process_even_if_same_pid_is_reused(team, process):
    adapter = FixtureController(team)
    start(team, adapter)
    lease, prior = adapter.jobs["job-1"]
    adapter.jobs["job-1"] = (lease, replace(prior, process=process))

    result = jobs.cancel(team.connect, team.root, "job-1", controller=adapter)
    assert result["state"] == "unknown" and result["needs_inspection"]
    assert adapter.calls[-1] == ("cancel", "job-1", 1, PROCESS)
    assert adapter.jobs["job-1"][1].state is jobs.JobState.RUNNING
    assert jobs.status(team.connect, team.root, "job-1", controller=adapter)["state"] == "unknown"
    with team.connect(readonly=True) as db:
        assert (
            jobs.handoff_jobs(db, team.root.lineage, 1)[0]["process"]["started"] == PROCESS.started
        )


def test_observe_only_transfer_preserves_mode_and_requires_first_inspection(team):
    adapter = FixtureController(team)
    adapter.fenced = False
    observation = jobs.JobObservation(
        adapter.controller_id, "external", PROCESS, jobs.JobState.RUNNING
    )
    adapter.jobs["external"] = (1, observation)
    with team.connect() as db:
        assert (
            jobs.register_observation(db, team.root, "external", observation)["mode"]
            == "observe-only"
        )
        with store.transaction(db):
            new = successor(db, team.root)
            jobs.transfer_jobs(db, team.root.lineage, 1, 2, {})
    assert jobs.status(team.connect, new, "external")["needs_inspection"]
    with pytest.raises(store.StateConflict, match="Inspect the current job"):
        jobs.result(team.connect, new, "external", controller=adapter)
    assert not jobs.status(team.connect, new, "external", controller=adapter)["needs_inspection"]
    adapter.fenced = True
    with pytest.raises(jobs.JobUnavailable, match="no durable mutation authority"):
        jobs.cancel(team.connect, new, "external", controller=adapter)
    assert adapter.calls == [("inspect", "external", 2)]


def test_session_handles_are_held_until_original_owner_observes_terminal_result(team):
    with team.connect() as db:
        assert jobs.register_session(db, team.root, "native", 42)["mode"] == "session-local"
        with pytest.raises(store.StateConflict, match="original session-local job"):
            jobs.check_park(db, team.root.lineage, 1)
        with pytest.raises(store.StateConflict, match="outstanding job"):
            jobs.check_retire(db, team.root.lineage, 1)
        with pytest.raises(store.StateConflict, match="different session-local job"):
            jobs.record_session_result(db, team.root, "native", 43, exit_code=0)
        with store.transaction(db):
            new = successor(db, team.root)
            with pytest.raises(store.StateConflict, match="original session-local job"):
                jobs.transfer_jobs(db, team.root.lineage, 1, 2, {})
            db.rollback()
        jobs.record_session_result(
            db, team.root, "native", 42, exit_code=0, output_ref="native-output"
        )
        jobs.check_park(db, team.root.lineage, 1)
        jobs.check_retire(db, team.root.lineage, 1)
        listed = jobs.list_jobs(db)[0]
        assert "session_handle" not in listed and "output_ref" not in listed
        with store.transaction(db):
            new = successor(db, team.root)
            jobs.transfer_jobs(db, team.root.lineage, 1, 2, {})
        assert jobs.list_jobs(db)[0]["epoch"] == 1
    assert jobs.result(team.connect, new, "native")["output_ref"] == "native-output"
