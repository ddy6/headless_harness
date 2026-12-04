import json
from dataclasses import replace

import pytest

from harness import lifecycle, mail, store, waits
from harness.config import compile_config, preset_files


def evidence(db, root, state, operation=None):
    row = db.execute(
        "SELECT endpoint FROM generations WHERE lineage=? AND epoch=?", (root.lineage, root.epoch)
    ).fetchone()
    children = frozenset(
        r[0] for r in db.execute("SELECT child FROM child_bindings WHERE parent=?", (root.thread,))
    )
    return lifecycle.WriterProof(
        root.thread, root.epoch, row[0], state, children, store.new_id(), operation
    )


def park(db, root, proof=None):
    return lifecycle.park(
        db,
        root,
        summary="Fixture at the end of a work unit",
        next_decision="Inspect carried work",
        grants=["fixture read"],
        bounds={"jobs": 1},
        proof=proof or evidence(db, root, "parked"),
    )


def candidate(db, root, handoff, alias):
    spec = compile_config(preset_files("small-team"))["roots"][alias]
    res = lifecycle.prepare_successor(
        db, root, handoff, spec=spec, config_digest="candidate-config", worktree="."
    )
    parent = f"next-{root.thread}"
    children = [
        {
            "slot": name,
            "parent": parent,
            "child": f"{parent}-{name}",
            "ordinal": 0,
            **{k: slot[k] for k in ("role", "model", "effort")},
            "duties": ["wait-owner", "peer-mail"] if name == "reviewer" else ["peer-mail"],
        }
        for name, slot in spec["slots"].items()
        if slot["activation"] == "startup"
    ]
    args = dict(
        proof=evidence(db, root, "released", res["intent"]),
        parent=parent,
        endpoint="next-endpoint",
        policy={"fixture": True},
        children=children,
        controller_proofs={},
        adoption={
            "intent": res["intent"],
            "worktree": ".",
            "role_revision": spec["role_revision"],
            "config_digest": "candidate-config",
            "parent": parent,
            "top_level": True,
        },
    )
    return res, args


def test_only_verified_writer_can_park_and_same_writer_resumes(active):
    db, _, root, _ = active
    proof = evidence(db, root, "parked")
    for invalid in (
        replace(proof, parent="stranger"),
        replace(proof, children=frozenset()),
        replace(proof, disposition="unknown"),
    ):
        with pytest.raises(store.UnresolvedEffect):
            park(db, root, invalid)
        assert lifecycle.generation(db, root, "active")
    h = park(db, root, proof)
    with pytest.raises(store.StateConflict):
        store.reserve_effect(db, "parked-attempt", root.lineage, root.epoch, "fixture", {})
    row = db.execute("SELECT * FROM handoffs").fetchone()
    assert json.loads(row["summary"])["next_decision"] == "Inspect carried work"
    assert "unknown_effects" in json.loads(row["inventory"])
    lifecycle.resume(db, root, evidence(db, root, "reconnected", h))
    assert lifecycle.generation(db, root, "active")["epoch"] == 1
    with pytest.raises(store.StateConflict, match="already consumed"):
        park(db, root, proof)


def test_wait_and_unknown_candidate_prevent_writer_transfer(active):
    db, _, root, _ = active
    w = waits.prepare(
        db,
        root,
        "engine-reviewer",
        waits.OwnedResult(root.thread, "session", "job", "running"),
        clock="mono",
        boot="boot",
        deadline=123,
        expires=150,
    )
    with pytest.raises(store.UnresolvedEffect, match="WAIT"):
        park(db, root)
    waits.record_turn(db, root, w["id"], "manual")
    waits.inspected(
        db,
        root,
        w["id"],
        waits.OwnedResult(root.thread, "session", "job", "completed"),
        turn="manual",
        first_action=True,
    )
    h = park(db, root)
    r, args = candidate(db, root, h, "engine")
    with pytest.raises(store.UnresolvedEffect):
        lifecycle.resume(db, root, evidence(db, root, "reconnected", h))
    with pytest.raises(store.UnresolvedEffect):
        lifecycle.cancel_candidate(db, root, r, absent_intent="other", absence_receipt="absent")
    lifecycle.cancel_candidate(
        db, root, r, absent_intent=r["intent"], absence_receipt="native-absence"
    )
    lifecycle.resume(db, root, evidence(db, root, "reconnected", h))
    with pytest.raises(store.StateConflict):
        lifecycle.activate(db, root, r, **args)


def test_activation_is_atomic_and_lineage_mail_survives_with_its_ids(active):
    db, directory, engine, root = active
    msg = mail.publish(db, directory, engine, to="review", kind="question", body={"fixture": 1})
    h = park(db, root)
    parked_msg = mail.publish(
        db, directory, engine, to="review", kind="question", body={"fixture": 2}
    )
    r, args = candidate(db, root, h, "review")
    with pytest.raises(store.StateConflict):
        lifecycle.activate(db, root, r, **{**args, "children": []})
    with pytest.raises(store.StateConflict):
        lifecycle.activate(
            db, root, r, **{**args, "adoption": {**args["adoption"], "worktree": "elsewhere"}}
        )
    with pytest.raises(store.UnresolvedEffect):
        lifecycle.activate(
            db, root, r, **{**args, "proof": replace(args["proof"], disposition="still-live")}
        )
    assert lifecycle.generation(db, root, "parked")
    lifecycle.activate(db, root, r, **args)
    successor = mail.Root(root.lineage, 2, args["parent"])
    for envelope in (msg, parked_msg):
        with pytest.raises(store.StateConflict):
            mail.claim(db, root, envelope["id"])
        token = mail.claim(db, successor, envelope["id"])
        assert token and mail.acknowledge(db, successor, successor.thread, token["claim"])
        reply = mail.publish(
            db, directory, successor, to="engine", reply_to=envelope["id"], kind="reply", body={}
        )
        assert reply["recipient"] == engine.lineage and reply["sender_epoch"] == 2
    assert [
        e["epoch"] for e in lifecycle.history(db, "review") if e["kind"] == "successor-activated"
    ] == [2]
    assert (
        db.execute(
            "SELECT phase FROM generations WHERE lineage=? AND epoch=1", (root.lineage,)
        ).fetchone()[0]
        == "superseded"
    )


def test_retirement_requires_dispositions_and_alias_reuse_preserves_original(active):
    db, directory, engine, root = active
    msg = mail.publish(db, directory, engine, to="review", kind="request", body={})
    h = park(db, root)
    proof = evidence(db, root, "released", h)
    with pytest.raises(store.StateConflict):
        lifecycle.retire(db, root, proof=proof, decline_messages=[])
    lifecycle.retire(db, root, proof=proof, decline_messages=[msg["id"]])
    spec = compile_config(preset_files("small-team"))["roots"]["review"]
    new = store.reserve_launch(
        db,
        "review",
        expected_epoch=0,
        config_digest="new",
        role_revision=spec["role_revision"],
        worktree=".",
        spec=spec,
    )
    store.launch_attempt(db, new)
    store.commit_binding(
        db, new, parent="fresh-review", endpoint="fixture", policy={"fixture": True}, children=[]
    )
    fresh = mail.Root(new["lineage"], 1, "fresh-review")
    assert fresh.lineage != root.lineage
    with pytest.raises(store.StateConflict):
        mail.claim(db, fresh, msg["id"])
    with pytest.raises(store.StateConflict):
        mail.publish(db, directory, fresh, to="engine", reply_to=msg["id"], kind="reply", body={})
    assert mail.inbox(db, "review") == []
    assert (
        mail.publish(db, directory, engine, to="review", kind="request", body={})["recipient"]
        == fresh.lineage
    )
    assert len({e["lineage"] for e in lifecycle.history(db, "review")}) == 2


def test_same_thread_model_observation_keeps_epoch_and_work(active):
    db, _, root, _ = active
    cycle = waits.prepare(
        db,
        root,
        "engine-reviewer",
        waits.OwnedResult(root.thread, "session", "same", "running"),
        clock="mono",
        boot="boot",
        deadline=123,
        expires=150,
    )
    before = store.seats(db)
    lifecycle.observe_model(
        db,
        root,
        model="fixture-model",
        effort="high",
        proof=evidence(db, root, "same-writer"),
        catalog={"fixture-model": ["high"]},
    )
    assert store.seats(db) == before
    assert waits.open_for(db, root)["id"] == cycle["id"]
    assert dict(db.execute("SELECT model,effort FROM observed_settings").fetchone()) == {
        "model": "fixture-model",
        "effort": "high",
    }


def test_third_seat_refresh_and_late_reply_target_original_lineage(active):
    db, directory, engine, _ = active
    spec = compile_config(preset_files("small-team"))["roots"]["review"]

    def join(parent):
        res = store.reserve_launch(
            db,
            "third",
            expected_epoch=0,
            config_digest="scope",
            role_revision=spec["role_revision"],
            worktree=".",
            spec=spec,
        )
        store.launch_attempt(db, res)
        store.commit_binding(
            db, res, parent=parent, endpoint="third-endpoint", policy={"fixture": True}, children=[]
        )
        return mail.Root(res["lineage"], 1, parent)

    third = join("third-original")
    question = mail.publish(db, directory, engine, to="third", kind="question", body={})

    def refresh(root, preset_alias):
        handoff = park(db, root)
        res, args = candidate(db, root, handoff, preset_alias)
        lifecycle.activate(db, root, res, **args)
        return mail.Root(root.lineage, res["epoch"], args["parent"])

    third = refresh(third, "review")
    claimed = mail.claim(db, third, question["id"])
    assert mail.acknowledge(db, third, third.thread, claimed["claim"])
    engine = refresh(engine, "engine")
    reply = mail.publish(
        db, directory, third, to="engine", kind="reply", body={}, reply_to=question["id"]
    )
    assert (reply["recipient"], reply["recipient_epoch"]) == (engine.lineage, 2)
    assert reply["sender_epoch"] == third.epoch == 2
    received = mail.claim(db, engine, reply["id"])
    assert mail.acknowledge(db, engine, engine.thread, received["claim"])
    handoff = park(db, third)
    lifecycle.retire(db, third, proof=evidence(db, third, "released", handoff), decline_messages=[])
    fresh = join("third-replacement")
    with pytest.raises(store.StateConflict):
        mail.publish(db, directory, engine, to="third", kind="late", body={}, reply_to=reply["id"])
    assert mail.inbox(db, "third") == [] and fresh.lineage != third.lineage


def test_unrelated_unknown_effect_survives_refresh_and_blocks_retire(active):
    db, _, root, _ = active
    store.reserve_effect(db, "held1", root.lineage, root.epoch, "fixture", {})
    handoff = park(db, root)
    res, args = candidate(db, root, handoff, "engine")
    lifecycle.activate(db, root, res, **args)
    next_root = mail.Root(root.lineage, 2, args["parent"])
    retained = db.execute("SELECT epoch,status FROM effects WHERE id='held1'").fetchone()
    assert tuple(retained) == (1, "unknown")
    handoff = park(db, next_root)
    with pytest.raises(store.UnresolvedEffect):
        lifecycle.retire(
            db, next_root, proof=evidence(db, next_root, "released", handoff), decline_messages=[]
        )


def test_live_controller_fixture_survives_refresh_and_one_workload_is_cancelled(bound_team):
    from harness import jobs

    directory, root, _ = bound_team

    class Workload:
        controller_id = "fixture-controller"
        fenced = True
        confined = True
        epoch = 1
        process = jobs.ProcessIdentity(117, "start-1", "boot")
        starts = 0
        cancellations = 0

        def start(self, job_id, *, argv, cwd, grant, expected_epoch):
            assert expected_epoch == self.epoch
            self.starts += 1
            return self.inspect(job_id, expected_epoch=expected_epoch)

        def inspect(self, job_id, *, expected_epoch):
            assert expected_epoch == self.epoch
            return jobs.JobObservation(
                self.controller_id, job_id, self.process, jobs.JobState.RUNNING
            )

        def fence(self, job_id, *, previous, next_epoch):
            assert self.epoch == previous
            self.epoch = next_epoch
            return jobs.LeaseProof(
                job_id, self.controller_id, previous, next_epoch, self.process, "controller-receipt"
            )

        def cancel(self, job_id, *, expected_epoch, process):
            assert expected_epoch == self.epoch and process == self.process
            self.cancellations += 1
            return jobs.JobObservation(
                self.controller_id, job_id, process, jobs.JobState.CANCELLED, 0, "result"
            )

    def connect():
        return store.connect(directory, "team")

    controller = Workload()
    result = jobs.start(
        connect,
        root,
        job_id="j42",
        argv=["fixture"],
        cwd=directory,
        grant=jobs.JobGrant("fixture", "scoped", "on-request", {"seconds": 10}),
        controller=controller,
    )
    assert result["state"] == "running"
    with connect() as db:
        h = park(db, root)
        res, args = candidate(db, root, h, "engine")
        receipt = lifecycle.reserve_controller_fence(db, root, res, "j42")
        assert receipt["job"] == "j42" and receipt["previous_epoch"] == 1
    lease = controller.fence("j42", previous=1, next_epoch=2)
    with connect() as db:
        with pytest.raises(store.UnresolvedEffect):
            lifecycle.cancel_candidate(
                db, root, res, absent_intent=res["intent"], absence_receipt="absence"
            )
        with pytest.raises(store.UnresolvedEffect):
            lifecycle.activate(db, root, res, **args)
        lifecycle.activate(db, root, res, **{**args, "controller_proofs": {"j42": lease}})
    successor = mail.Root(root.lineage, 2, args["parent"])
    with pytest.raises(store.StateConflict):
        jobs.cancel(connect, root, "j42", controller=controller)
    with pytest.raises(store.StateConflict):
        jobs.cancel(connect, successor, "j42", controller=controller)
    assert jobs.status(connect, successor, "j42", controller=controller)["state"] == "running"
    assert jobs.cancel(connect, successor, "j42", controller=controller)["state"] == "cancelled"
    assert (controller.starts, controller.cancellations) == (1, 1)


def test_installed_module_reads_job_and_refuses_native_mutation(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    import harness
    from harness import jobs
    from harness.discovery import deployment_for, discover

    project = tmp_path / "project"
    subprocess.run(["git", "init", "-q", project], check=True)
    env = {
        **os.environ,
        "XDG_STATE_HOME": str(tmp_path / "private"),
        "PYTHONPATH": str(Path(harness.__file__).resolve().parents[1]),
    }

    def command(*args, code=0):
        completed = subprocess.run(
            [sys.executable, "-m", "harness.cli", "--json", *args],
            env=env,
            cwd=project,
            capture_output=True,
            text=True,
        )
        assert completed.returncode == code, completed.stdout
        return json.loads(completed.stdout)

    command("init")
    from unittest.mock import patch

    with patch.dict(os.environ, {"XDG_STATE_HOME": env["XDG_STATE_HOME"]}):
        dep = deployment_for(discover(project))
    with store.connect(dep.directory, dep.id) as db:
        spec = compile_config(preset_files("small-team"))["roots"]["engine"]
        res = store.reserve_launch(
            db,
            "engine",
            expected_epoch=0,
            config_digest="fixture",
            role_revision=spec["role_revision"],
            worktree=str(project),
            spec=spec,
        )
        store.launch_attempt(db, res)
        store.commit_binding(
            db,
            res,
            parent="fixture-engine",
            endpoint="fixture",
            policy={"fixture": True},
            children=[],
        )
        root = mail.Root(res["lineage"], 1, "fixture-engine")
        jobs.register_observation(
            db,
            root,
            "fixture-job",
            jobs.JobObservation(
                "fixture-controller",
                "fixture-job",
                jobs.ProcessIdentity(123, "one", "boot"),
                jobs.JobState.RUNNING,
            ),
        )
    assert command("jobs", "engine")["jobs"][0]["mode"] == "observe-only"
    assert command("job", "status", "fixture-job")["jobs"][0]["state"] == "running"
    assert command("job", "cancel", "fixture-job", code=4)["category"] == "unavailable"
    sentinel = project / "unexpected"
    command("job", "start", "--", sys.executable, "-c", f"open({str(sentinel)!r},'w')", code=4)
    assert not sentinel.exists()
    assert command("lineage", "history", "engine")["history"]
