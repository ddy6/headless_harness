import json
from contextlib import nullcontext
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_named import checkout
from test_named import env as env
from test_waits import CLOCK, prepare

from harness import family, managed_family, native_poll, return_clock, slots, store, waits
from harness.managed_transport import ManagedRPCError, ManagedTransport, ManagedTransportError


def test_approval(env, tmp_path, monkeypatch):
    from harness import host, managed

    monkeypatch.setattr(
        host,
        "host_report",
        lambda: {
            "cli_path": "/fixture/codex",
            "cli_version": "0.177.1",
            "models": {},
            "native_launch_available": True,
        },
    )
    monkeypatch.setattr(managed, "availability", lambda report: None)
    root = checkout(tmp_path / "work")
    env(root, "init", "--name", "studio", "--seat", "engine")
    manifest = root / ".harness/team.toml"
    manifest.write_text(manifest.read_text().replace("count = 1", "count = 2", 1))
    args = ("team", "family", "studio", "--mode", "optional")
    env(tmp_path, *args, "--transfer", code=3)
    env(tmp_path, *args, "--next-task", code=3)
    first = env(tmp_path, *args, "--dry-run")
    assert first["family"] == env(tmp_path, *args)["family"]
    assert env(tmp_path, "team", "status", "studio")["shortcut"]["action"] == "held"
    p = env(root, "open", "engine", "--managed", "--workspace-write", "--dry-run")
    assert p["result"]["settings"]["Family"] == "optional"
    manifest.write_text(manifest.read_text().replace("xhigh", "high"))
    env(root, "open", "engine", "--managed", "--workspace-write", "--dry-run")
    with (root / ".harness/roles/luna.md").open("a") as changed:
        changed.write("Changed instructions.")
    env(root, "open", "engine", "--managed", "--workspace-write", "--dry-run", code=3)
    env(tmp_path, "team", "family", "studio", "--mode", "off")


def set_policy(db, root, mode):
    spec = slots._spec(db, root)
    spec["family"] = dict(
        slot="specialist", mode=mode, next_task=mode == "exceptional", transfer=mode == "transfer"
    )
    spec["sibling_wait_transfer"] = mode == "transfer"
    if mode == "optional":
        spec["slots"]["specialist"]["count"] = 2
        spec["native_slot_cap"] = 3
    db.execute(
        "UPDATE launch_specs SET spec=? WHERE intent=(SELECT id FROM launch_intents WHERE lineage=?)",
        (store.encoded(spec), root.lineage),
    )
    return spec


@pytest.mark.parametrize("state", ["busy", "attempted", "expired", "cancelled", "unknown"])
def test_transfer(active, state):
    db, _, _, root = active
    set_policy(db, root, "transfer")
    cycle = prepare(db, root)
    child, target = "review-reviewer", "review-relay"
    assert waits.begin_check(db, root, cycle, child, **CLOCK)
    idle = state == "attempted"
    waits.record_check(
        db,
        root,
        cycle,
        child,
        return_clock.ParentCheck(
            root.thread,
            root.lineage,
            root.epoch,
            return_clock.ParentState.IDLE if idle else return_clock.ParentState.BUSY,
            "fixture",
        ),
    )
    if idle:
        assert waits.reserve_push(db, root, cycle, child, **CLOCK)
        with pytest.raises(store.StateConflict):
            waits.offer_transfer(db, root, cycle, child, target)
        return
    waits.finish(db, root, cycle, child, "parent-busy")
    prior = waits.packet(db, cycle)
    waits.offer_transfer(db, root, cycle, child, target)
    if state == "cancelled":
        waits.withdraw(db, root, cycle)
    if state == "busy":
        waits.accept_transfer(
            db,
            root,
            cycle,
            target,
            **CLOCK,
            receipt=dict(offer="offer", offer_turn="a", item="item", ack="test", ack_turn="b"),
        )
        now = waits.packet(db, cycle)
        assert all(
            now[k] == prior[k]
            for k in ("parent", "job", "epoch", "deadline", "expires", "original_child")
        )
        assert now["owner"] == target and not now["checked"]
        assert waits.begin_check(db, root, cycle, target, **CLOCK)
        assert not waits.begin_check(db, root, cycle, child, **CLOCK)
    with pytest.raises(store.StateConflict):
        waits.accept_transfer(
            db,
            root,
            cycle,
            target,
            **{**CLOCK, "now": 200 if state == "expired" else 150},
            receipt=None if state == "unknown" else {"ack": "test"},
        )
    assert not waits.packet(db, cycle)["pushed"]


def test_poll():
    call = dict(
        type="custom_tool_call",
        name="exec",
        namespace="functions",
        call_id="i",
        input=native_poll.source("12"),
    )
    output = dict(
        call_id="i",
        type="custom_tool_call_output",
        output=[
            dict(type="input_text", text="Script completed\nWall time 0.1 seconds\nOutput:\n"),
            dict(type="input_text", text=json.dumps(dict(output="private", exit_code=2))),
        ],
    )
    proof = native_poll.project([call, output], "12", "failed")
    assert proof["exit_code"] == 2 and "private" not in str(proof)
    for changes in ({"input": call["input"] + " "}, {"namespace": "foreign"}, {"call_id": "j"}):
        with pytest.raises(store.StateConflict):
            native_poll.project([{**call, **changes}, output], "12", "failed")
    for actions, handle, status in (
        ([call, output], "12", "completed"),
        ([call, output], "13", "failed"),
        ([call, call, output], "12", "failed"),
    ):
        with pytest.raises(store.StateConflict):
            native_poll.project(actions, handle, status)


def test_no_task_escalation(active):
    db, _, root, other = active
    ticket = slots.request(db, root, "specialist")
    child = dict(ticket, child="a", duties=["peer-mail", "wait-owner"])
    with pytest.raises(store.StateConflict):
        slots.adopt(db, other, ticket["intent"], child, receipt="foreign")
    slots.adopt(db, root, ticket["intent"], child, receipt="r")
    assert not waits._has_duty(db, "a", "peer-mail") and not waits._has_duty(db, "a", "wait-owner")


# Each bad READY must leave the original reservation unresolved and unrepeatable.
BAD_READY = {
    "incomplete",
    "wrong-policy",
    "readonly-conflict",
    "missing",
    "full",
    "network",
    "tmp",
    "roots",
    "other-cwd",
    "runtime-roots",
    "turn-race",
    "missing-network",
    "alias",
    "tmpdir",
    "missing-roots-value",
    "readonly-network",
    "readonly-roots",
}

CONFLICTS = (
    "active",
    "became-active",
    "missing",
    "wrong-parent",
    "wrong-role",
    "changed-load",
    "missing-status",
    "lost-final",
    "changed-final",
    "ambiguous",
    "progress-only",
    "blank",
    "trailing",
    "partial",
    "error",
    "different-items",
    "wrong-turn",
)


@pytest.mark.parametrize(
    "case",
    [
        *(f"{stage}:{fault}" for stage in ("park", "archive", "reuse") for fault in CONFLICTS),
        "optional-history",
        "stale-endpoint",
        "lost-parent",
        "not-loaded",
        "reuse-unknown",
        "archive-unknown",
        "ambiguous-complete",
        "archive-active-result",
        "archive-wrong-result",
        "optional",
        "exceptional",
        "denied",
        "lost",
        "readonly",
        "late-network",
        "before-park",
        "before-archive",
        "before-reuse",
        *sorted(BAD_READY),
    ],
)
def test_parent_action(active, case, monkeypatch):
    from harness import codex_downgrade

    db, path, root, peer = active
    stage, _, fault = case.partition(":")
    optional = stage == "reuse" or case in {
        "optional",
        "before-reuse",
        "optional-history",
        "reuse-unknown",
    }
    policy = set_policy(db, root, "optional" if optional else "exceptional")
    writable = managed_family.RootPermissions(path, "workspace")
    readonly = managed_family.RootPermissions(path)
    box = SimpleNamespace(
        spec=policy,
        root=root,
        thread=root.thread,
        worktree=path,
        endpoint="fixture",
        connect=lambda: nullcontext(db),
        permissions=writable,
        selected_root=writable,
    )
    child = str(uuid4())
    known = {"engine-reviewer": {}}
    archived = {}
    history = {root.thread: dict(id=root.thread, turns=[])}
    writes = []
    changed_items = False

    def rpc(method, p):
        if method == "thread/turns/list":
            assert p["threadId"] == child
            latest = dict(turns[-1], id=context["turn_id"])
            if changed_items:
                latest["items"] = []
            return {"data": [latest]}
        if method == "thread/archive":
            writes.append(p["threadId"])
            if case == "denied":
                raise ManagedRPCError(method, {"code": -32000, "message": "controlled refusal"})
            if case == "lost":
                raise ManagedTransportError("lost")
            archived[child] = known.pop(child)
            if case == "archive-active-result":
                archived[child]["status"] = {"type": "active"}
            if case == "archive-wrong-result":
                archived[child]["agentRole"] = "other"
            return {}
        if method == "thread/list":
            return {"data": list(archived.values()) if p["parentThreadId"] == root.thread else []}
        if method == "thread/read":
            return {"thread": history[p["threadId"]]}
        if method == "thread/backgroundTerminals/list":
            return {"data": []}
        raise AssertionError(method)

    box.transport = SimpleNamespace(
        _request=rpc,
        admitted_turn=lambda p, t: True,
        _spawn_evidence=ManagedTransport._spawn_evidence,
    )
    monkeypatch.setattr(
        managed_family.boot, "children", lambda n, p: known if p == root.thread else {}
    )

    def action(op, **args):
        return managed_family.operate(
            box, root, dict(turnId="parent", arguments=dict(action=op, **args))
        )

    ticket = action("reserve", task="work")
    with pytest.raises(store.StateConflict):
        action("reserve", task="work")
    with pytest.raises(store.UnresolvedEffect):
        family.parked(db, root)
    i = ticket["intent"]
    known[child] = dict(
        id=child,
        parentThreadId=root.thread,
        agentRole=ticket["agent_type"],
        status={"type": "idle"},
    )
    history[root.thread]["turns"].append(
        dict(
            id="parent",
            items=[
                dict(
                    type="subAgentActivity",
                    kind="started",
                    agentThreadId=child,
                    id="spawn",
                    agentPath=ticket["task_name"],
                    model=ticket["model"],
                    reasoningEffort=ticket["effort"],
                )
            ],
        )
    )

    def reply(message):
        return dict(
            id=str(uuid4()), status="completed", items=[dict(type="agentMessage", text=message)]
        )

    turns = [reply("READY" if case != "incomplete" else "later")]
    history[child] = dict(known[child], cwd=str(path), status={"type": "idle"}, turns=turns)
    sandbox = dict(
        type="workspace-write",
        network_access=False,
        exclude_slash_tmp=True,
        exclude_tmpdir_env_var=True,
    )
    context = dict(
        model=ticket["model"],
        effort=ticket["effort"],
        turn_id=turns[-1]["id"],
        cwd=str(path),
        approval_policy="on-request",
        approvals_reviewer="auto_review",
        active_permission_profile={"id": writable.name, "extends": readonly.name},
        sandbox_policy=sandbox,
    )
    monkeypatch.setattr(
        codex_downgrade, "saved_context", lambda actor: context if actor == child else {}
    )

    def held(phase):
        current = action("status")
        assert current["tasks"][0]["phase"] == phase and not current["replacement"]
        if not optional:
            with pytest.raises(store.StateConflict):
                action("reserve", task="replacement")
        assert not writes

    if case.startswith("readonly"):
        context["active_permission_profile"] = {"id": readonly.name}
        if case != "readonly-conflict":
            context["sandbox_policy"] = {"type": "read-only"}
        if case == "readonly-network":
            context["sandbox_policy"]["network_access"] = True
        if case == "readonly-roots":
            context["sandbox_policy"]["writable_roots"] = [str(path)]
    elif case == "wrong-policy":
        context["active_permission_profile"]["id"] = "foreign"
    elif case == "missing":
        del context["sandbox_policy"]
    elif case == "missing-network":
        del sandbox["network_access"]
    else:
        sandbox.update(
            {
                "optional": {"writable_roots": [str(path)]},
                "full": {"type": "danger-full-access"},
                "network": {"network_access": True},
                "tmp": {"exclude_slash_tmp": False},
                "tmpdir": {"exclude_tmpdir_env_var": False},
                "roots": {"writable_roots": [str(path.parent)]},
                "alias": {"writableRoots": [str(path.parent)]},
                "missing-roots-value": {"writable_roots": None},
            }.get(case, {})
        )
        context.update(
            {
                "other-cwd": {"cwd": str(path.parent)},
                "runtime-roots": {"runtime_workspace_roots": [str(path.parent)]},
                "turn-race": {"turn_id": str(uuid4())},
            }.get(case, {})
        )
    if case in BAD_READY:
        with pytest.raises(store.StateConflict if case == "incomplete" else store.UnresolvedEffect):
            action("ready", intent=i)
        held("spawn-unknown")
        return
    ready = action("ready", intent=i)
    assert ready["phase"] == "ready" and ready["grant"] == context["sandbox_policy"]["type"]
    action("begin", intent=i, task="work")
    with pytest.raises(store.StateConflict):
        action("complete", intent=i)
    turns.append(reply("accepted"))
    context["turn_id"] = turns[-1]["id"]
    if case == "late-network":
        sandbox["network_access"] = True
        with pytest.raises(store.UnresolvedEffect):
            action("complete", intent=i)
        held("busy")
        return
    if case == "ambiguous-complete":
        turns[-1]["items"].append(dict(type="agentMessage", text="second"))
        with pytest.raises(store.StateConflict):
            action("complete", intent=i)
        held("busy")
        return
    h = action("complete", intent=i)["handoff"]

    def contradict():
        nonlocal changed_items
        last = turns[-1]
        if fault == "active":
            known[child]["status"] = {"type": "active"}
        elif fault == "became-active":

            def children(transport, parent):
                if parent != root.thread:
                    return {}
                known[child]["status"] = history[child]["status"] = {"type": "active"}
                return known

            monkeypatch.setattr(managed_family.boot, "children", children)
        elif fault == "missing":
            del known[child]
        elif fault == "wrong-parent":
            known[child]["parentThreadId"] = peer.thread
        elif fault == "wrong-role":
            known[child]["agentRole"] = "other"
        elif fault == "changed-load":
            known[child]["status"] = {"type": "notLoaded"}
        elif fault == "missing-status":
            del known[child]["status"]
        elif fault == "lost-final":
            last["items"] = []
        elif fault == "changed-final":
            last["items"][0]["text"] = "changed"
        elif fault == "ambiguous":
            last["items"].insert(0, dict(type="agentMessage", text="another"))
        elif fault == "progress-only":
            last["items"][0]["phase"] = "commentary"
        elif fault == "blank":
            last["items"][0]["text"] = " "
        elif fault == "trailing":
            last["items"].append(dict(type="commandExecution"))
        elif fault == "partial":
            last["itemsView"] = "summary"
        elif fault == "error":
            last["error"] = {"message": "interrupted"}
        elif fault == "different-items":
            changed_items = True
        elif fault == "wrong-turn":
            context["turn_id"] = last["id"] = str(uuid4())
        else:
            raise AssertionError(fault)

    if stage == "park":
        contradict()
        with pytest.raises((store.StateConflict, store.UnresolvedEffect)):
            action("park", intent=i, settled=True, handoff=h)
        held("completed")
        return
    if case == "before-park":
        sandbox["network_access"] = True
        with pytest.raises(store.UnresolvedEffect):
            action("park", intent=i, settled=True, handoff=h)
        held("completed")
        return
    with pytest.raises(store.StateConflict):
        action("park", intent=i, settled=False, handoff=h)
    action("park", intent=i, settled=True, handoff=h)
    assert managed_family.verify_parked(box) == {child}
    if case in {"stale-endpoint", "lost-parent"}:
        before = family.records(db, root.lineage, root.epoch)
        if case == "stale-endpoint":
            box.endpoint = "different"
        else:
            box.thread = peer.thread
        with pytest.raises(store.StateConflict):
            managed_family.verify_parked(box)
        with pytest.raises(store.StateConflict):
            action("archive", intent=i)
        assert before == family.records(db, root.lineage, root.epoch)
        assert not writes
        return
    if stage in ("archive", "reuse") or case in ("reuse-unknown", "archive-unknown"):
        before = action("status")
        if fault:
            contradict()
            with pytest.raises((store.StateConflict, ManagedTransportError)):
                managed_family.verify_parked(box)
            if fault == "became-active":
                known[child]["status"] = history[child]["status"] = {"type": "idle"}
        else:
            store.reserve_effect(db, "unknown", root.lineage, root.epoch, "action", {})
        with pytest.raises((store.StateConflict, store.UnresolvedEffect)):
            if optional:
                action("begin", intent=i, task="second")
            else:
                action("archive", intent=i)
        assert action("status") == before
        held("parked")
        return
    if case == "not-loaded":
        known[child]["status"] = history[child]["status"] = {"type": "notLoaded"}
        assert managed_family.verify_parked(box) == {child}
    boot = managed_family.boot
    (binding,) = boot.demand_children(db, root)

    def reconnect():
        return boot.demand_policy(
            box.transport,
            root.thread,
            binding,
            policy["slots"][ticket["slot"]],
            history[child],
            writable,
            readonly,
            family_task=True,
        )

    assert reconnect() == (readonly if case == "readonly" else writable)
    if case in {"before-archive", "before-reuse"}:
        sandbox["network_access"] = True
        with pytest.raises(ManagedTransportError):
            reconnect()
        with pytest.raises(ManagedTransportError):
            managed_family.verify_parked(box)
        with pytest.raises(store.UnresolvedEffect):
            if optional:
                action("begin", intent=i, task="second")
            else:
                action("archive", intent=i)
        held("parked")
        context.update(
            active_permission_profile={"id": readonly.name}, sandbox_policy={"type": "read-only"}
        )
        with pytest.raises(ManagedTransportError):
            reconnect()
        return
    if case in ("optional", "optional-history"):
        with pytest.raises(store.StateConflict):
            action("archive", intent=i)
        store.event(
            db,
            "family-task",
            root.lineage,
            root.epoch - 1,
            {"intent": "previous", "phase": "parked", "tasks": ["old", "reused"]},
        )
        for op in ("reserve", "begin"):
            with pytest.raises(store.StateConflict, match="earlier generation"):
                action(op, task="reused", **({"intent": i} if op == "begin" else {}))
        assert action("begin", intent=i, task="second")["child"] == child
        turns.append(reply("second result"))
        turns[-1]["items"][0]["phase"] = "final_answer"
        turns[-1]["items"].insert(0, dict(type="agentMessage", phase="commentary", text="working"))
        context["turn_id"] = turns[-1]["id"]
        second = action("complete", intent=i)["handoff"]
        assert second == store.fingerprint("second result") and second != h
        action("park", intent=i, settled=True, handoff=second)
        assert managed_family.verify_parked(box) == {child}
        if case == "optional-history":
            turns[1]["items"][0]["text"] = "changed"
            with pytest.raises(store.StateConflict):
                action("begin", intent=i, task="third")
            held("parked")
            return
        assert action("reserve", task="other")["ordinal"] == 1
    elif case in {"lost", "denied", "archive-active-result", "archive-wrong-result"}:
        with pytest.raises((store.UnresolvedEffect, store.StateConflict)):
            action("archive", intent=i)
        status = action("status")
        (task,) = status["tasks"]
        assert task["phase"] == ("archive-denied" if case == "denied" else "archive-unknown")
        assert task["child"] == child and task["parent"] == root.thread
        assert not status["free"] and not status["replacement"]
        assert "repeat" in status["next_action"].lower()
        with pytest.raises(store.StateConflict):
            action("archive", intent=i)
        assert writes == [child]
    else:
        assert action("archive", intent=i)["release"] == "unverified"
        assert action("reserve", task="second")["ordinal"] == 1
        assert writes == [child]
    with pytest.raises(store.StateConflict):
        action("reserve", task="third")
    assert slots._spec(db, peer).get("family") is None


@pytest.mark.parametrize("fault", ["clean", "role", "active", "changed-read"])
def test_refresh_rechecks_parked_roster(monkeypatch, tmp_path, fault):
    from harness import managed_refresh

    child = str(uuid4())
    spec = {"family": {"mode": "optional"}}
    task = dict(
        id=child,
        parentThreadId="parent",
        status={"type": "idle"},
        agentRole=family.profile(spec),
        cwd=str(tmp_path),
    )
    listed = dict(task)
    if fault == "role":
        listed["agentRole"] = "different"
    elif fault == "active":
        listed["status"] = {"type": "active"}
    elif fault == "changed-read":
        task["agentRole"] = "different"

    def rpc(method, params):
        if method == "thread/read":
            parent = dict(id="parent", cwd=str(tmp_path), status={"type": "idle"})
            return {"thread": task if params["threadId"] == child else parent}
        if method == "thread/list":
            return {"data": [listed] if params["parentThreadId"] == "parent" else []}
        assert method == "thread/backgroundTerminals/list"
        return {"data": []}

    monkeypatch.setattr(managed_family, "verify_parked", lambda box: {child})
    box = SimpleNamespace(
        transport=SimpleNamespace(_request=rpc, connection_healthy=lambda: True),
        thread="parent",
        startup_children=[],
        spec=spec,
        worktree=tmp_path,
    )
    if fault == "clean":
        assert managed_refresh.inventory(box) == [child]
    else:
        with pytest.raises(store.UnresolvedEffect):
            managed_refresh.inventory(box)


@pytest.mark.parametrize("failure", ["boot", "missing", "expired", "early"])
def test_strict_clock_bound(active, failure):
    from harness.managed_wait import ManagedReturn

    db, _, root, peer = active
    set_policy(db, root, "optional")
    cycle = prepare(db, root)
    transport = SimpleNamespace(lifetime=object())
    grant = ManagedReturn(
        root, "engine-reviewer", "boundary", "fixture", transport, waits.packet(db, cycle)
    )

    def read():
        if failure == "missing":
            raise OSError("clock failed")
        return return_clock.ClockReading(
            CLOCK["clock"],
            "different" if failure == "boot" else CLOCK["boot"],
            {"early": 99, "expired": 200}.get(failure, 100),
        )

    def due():
        return grant.due(
            lambda: nullcontext(db),
            transport,
            caller="engine-reviewer",
            cycle=cycle,
            assignment_receipt="native-assignment",
            read_clock=read,
        )

    if failure == "early":
        with pytest.raises(store.StateConflict):
            due()
        assert waits.packet(db, cycle)["phase"] == "armed"
    else:
        result = due()
        assert (
            result.disposition.value
            == {"boot": "clock-changed", "missing": "clock-unavailable", "expired": "expired"}[
                failure
            ]
        )
        with pytest.raises(store.StateConflict):
            due()
    assert not waits.packet(db, cycle)["pushed"]


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "stale",
        "wrong-offer",
        "failed-handoff",
        "offer-error",
        "extra",
        "wrong-cycle",
        "wrong-slot",
        "changed-writer",
        "changed-policy",
        "lost",
        "late",
    ],
)
def test_family_handoff_protocol(active, monkeypatch, case):
    from harness.managed_wait import ManagedReturn, WaitEnrollment

    db, _, _, root = active
    spec = set_policy(db, root, "transfer")
    cycle = prepare(db, root)
    child, target = "review-reviewer", "review-relay"
    assert waits.begin_check(db, root, cycle, child, **CLOCK)
    waits.record_check(
        db,
        root,
        cycle,
        child,
        return_clock.ParentCheck(
            root.thread, root.lineage, root.epoch, return_clock.ParentState.BUSY, "fixture"
        ),
    )
    waits.finish(db, root, cycle, child, "parent-busy")
    interactions = []
    transport = SimpleNamespace(
        lifetime=object(),
        _request=lambda *a: {
            "thread": {"id": child, "turns": [{"id": "offer", "items": interactions}]}
        },
    )
    box = SimpleNamespace(spec=spec, transport=transport, connect=lambda: nullcontext(db))
    enrollment = WaitEnrollment(box)
    enrollment.grant = ManagedReturn(
        root, child, "boundary", "fixture", transport, waits.packet(db, cycle)
    )
    enrollment.assignment_item = "native-assignment"
    enrollment.reviewer = {"child": child, "boot_turn": "original"}
    enrollment.communicator = {"child": target, "boot_turn": "other", "task_path": "/root/copilot"}
    monkeypatch.setattr(
        enrollment, "clock", lambda: return_clock.ClockReading("monotonic_ns", "boot-1", 155)
    )

    def callback(who, action):
        return enrollment.child_due(
            dict(
                threadId=who["child"],
                turnId=action,
                arguments=dict(action=action, cycle=cycle),
                callId="original-" + action,
            ),
            who,
        )

    assert callback(enrollment.reviewer, "offer")["offer"] == "/root/copilot"
    with pytest.raises(store.StateConflict):
        callback(enrollment.reviewer, "offer")
    assert waits.packet(db, cycle)["phase"] == "transfer-unknown"
    # A refused assignment must leave the pending native acknowledgment usable.
    box.previous = None
    spec.update(managed_wait_reviewer="reviewer", managed_startup_roles={"copilot": "comm"})
    box.startup_children = [
        {"slot": "reviewer", "child": child},
        {"slot": "copilot", "child": target},
    ]
    transport.ready_participants = lambda original: [
        dict(enrollment.reviewer, profile="reviewer"),
        dict(enrollment.communicator, profile="comm"),
    ]
    monkeypatch.setattr(
        "harness.managed_delegation.binding", lambda *a, **kw: SimpleNamespace(child_id=child)
    )
    with pytest.raises(store.StateConflict, match="outstanding WAIT"):
        enrollment.prepare(root, "duplicate", dict(action="prepare", handle="77", due_in_seconds=1))
    proof = dict(
        type="dynamicToolCall",
        tool="harness_wait",
        success=True,
        arguments=dict(action="offer", cycle=cycle),
        id="original-offer",
    )
    item = dict(type="subAgentActivity", kind="interacted", agentThreadId=target, id="one")
    interactions.extend([proof, item])
    if case == "stale":
        interactions.reverse()
    if case == "offer-error":
        proof["error"] = "interrupted"
    if case == "failed-handoff":
        item["status"] = "failed"
    if case == "wrong-offer":
        proof["success"] = False
    if case == "extra":
        interactions.append(dict(item, id="two"))
    if case == "wrong-cycle":
        proof["arguments"]["cycle"] = "wrong"
    if case == "wrong-slot":
        db.execute("UPDATE child_bindings SET effort='low' WHERE child=?", (target,))
    if case == "changed-writer":
        db.execute("UPDATE generations SET endpoint='other'")
    if case == "changed-policy":
        set_policy(db, root, "exceptional")
    if case == "lost":
        interactions.pop()
    if case == "late":
        monkeypatch.setattr(
            enrollment, "clock", lambda: return_clock.ClockReading("monotonic_ns", "boot-1", 200)
        )
    if case != "ok":
        with pytest.raises(store.StateConflict):
            callback(enrollment.communicator, "accept")
        row = waits.packet(db, cycle)
        assert row["owner"] == child and row["phase"] == "transfer-unknown" and not row["pushed"]
        assert not waits.begin_check(db, root, cycle, target, **CLOCK)
        return
    assert callback(enrollment.communicator, "accept")["owner"] == target
    with pytest.raises(store.StateConflict):
        callback(enrollment.communicator, "accept")
    assert waits.packet(db, cycle)["owner"] == target


@pytest.mark.parametrize("format", ["direct", "wrapped", "wrong", "foreign"])
def test_indexed_parent_rollout(tmp_path, monkeypatch, format):
    from harness import codex_downgrade

    parent, turn = str(uuid4()), str(uuid4())
    handle = "319"
    args = dict(action="report", cycle="once", handle=handle, status="completed")
    text = json.dumps(args if format != "wrong" else dict(args, handle="3"))
    call = dict(
        type="custom_tool_call",
        name="exec",
        namespace="functions",
        call_id="first",
        input=native_poll.source(handle),
    )
    reply = dict(
        type="custom_tool_call_output",
        call_id="first",
        output=[
            dict(type="input_text", text="Script completed\nWall time 0.0 seconds\nOutput:\n"),
            dict(type="input_text", text=json.dumps(dict(exit_code=0, output=""))),
        ],
    )
    report = (
        dict(type="function_call", name="harness_wait", call_id="second", arguments=text)
        if format == "direct"
        else dict(
            type="custom_tool_call",
            name="exec",
            namespace="functions",
            call_id="second",
            input=f"const r = await tools.harness_wait({text}); text(JSON.stringify(r));",
        )
    )
    path = tmp_path / "receipt"
    rows = [
        dict(type="session_meta", payload={"id": parent}),
        dict(type="event_msg", payload=dict(type="task_started", turn_id=turn)),
    ]
    rows.extend(dict(type="response_item", payload=p) for p in [call, reply, report])
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(codex_downgrade, "_rollout_path", lambda *a: path)
    if format in {"wrong", "foreign"}:
        with pytest.raises(store.StateConflict):
            native_poll.verify(
                parent, turn if format == "wrong" else "different", handle, "completed", report=args
            )
    else:
        assert native_poll.verify(parent, turn, handle, "completed", report=args)["exit_code"] == 0
