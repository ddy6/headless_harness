"""Disposable operator and managed-channel controls. No provider or native authority."""

import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from test_named import checkout

from harness import (
    config,
    control_stdio,
    dashboard_forms,
    discovery,
    graph,
    jobs,
    lifecycle,
    mail,
    managed,
    named,
    presence,
    refresh,
    store,
    terminal_settings,
    waits,
)
from harness import (
    managed_refresh as adapter,
)
from harness.cli import main


@pytest.fixture
def seat(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    repo = checkout(tmp_path / "sample")
    monkeypatch.chdir(repo)
    assert main(["init", "--seat", "engine", "--name", "flora", "--json"]) == 0
    capsys.readouterr()
    dep = discovery.deployment_for(discovery.discover(repo))
    monkeypatch.chdir(tmp_path)
    assert main(["team", "refresh", "flora", "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["refresh"]["phase"] == "unavailable"
    spec = config.compile_config(config.read_config(repo / ".harness"))["roots"]["engine"]
    startup = {n: n for n, v in spec["slots"].items() if v["activation"] == "startup"}
    spec["managed_startup_roles"] = startup
    spec["slots"]["exceptional"] = {**spec["slots"]["reviewer"], "count": 1, "activation": "demand"}

    def children(parent):
        return [
            dict(
                parent=parent,
                child=parent + "-" + n,
                slot=n,
                ordinal=0,
                duties=["wait-owner"] if n == "reviewer" else [],
                **{k: spec["slots"][n][k] for k in ("role", "model", "effort")},
            )
            for n in startup
        ]

    def connect():
        return store.connect(dep.directory, dep.id)

    with connect() as db:
        res = store.reserve_launch(
            db,
            "engine",
            expected_epoch=0,
            config_digest="plan",
            role_revision=spec["role_revision"],
            worktree=str(repo),
            spec=spec,
        )
        store.launch_attempt(db, res)
        store.commit_binding(
            db,
            res,
            parent="original",
            endpoint="managed-mail:fixture",
            policy={"mode": "test"},
            children=children("original"),
        )
        root = mail.Root(res["lineage"], 1, "original")
        with store.transaction(db):
            store.event(
                db,
                "codex-writer-admitted",
                root.lineage,
                1,
                dict(
                    thread="original",
                    endpoint="managed-mail:fixture",
                    build={"version": "fixture"},
                    attempt="one",
                    refresh_v1=True,
                ),
            )
            terminal_settings.record(
                db, root, "thread", dict(model=spec["model"], effort=spec["effort"], attempt="one")
            )
    monkeypatch.setattr(presence, "writer_connected", lambda *a: True)
    monkeypatch.setattr(managed, "signal_endpoint", lambda *a: None)
    return SimpleNamespace(
        dep=dep, connect=connect, root=root, spec=spec, res=res, repo=repo, children=children
    )


def request():
    p = refresh.inspect("flora", "preview")
    assert p["phase"] == "preview", p
    return refresh.inspect("flora", "request", p["review"])


def test_clients_and_concurrent_request(seat, monkeypatch):
    view = refresh.inspect("flora", "preview")
    target = view["identity"]
    args = dict(
        name="flora",
        action="preview",
        seat="engine",
        worktree_key=target["worktree_key"],
        deployment=seat.dep.id,
    )
    session = control_stdio.Session()
    assert session.handle(dict(id="h", schema=1, op="hello"))["ok"]
    value = session.handle(dict(id="r", schema=1, op="team-refresh", **args))["result"]
    assert value["review"] == view["review"]
    assert value["review"] in dashboard_forms.refresh_page(value)
    assert not session.handle(
        dict(id="s", schema=1, op="team-refresh", **{**args, "seat": "review"})
    )["ok"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(lambda _: refresh.inspect("flora", "request", view["review"]), range(2))
    assert a == b and a["phase"] == "waiting"
    assert refresh.inspect("flora", "cancel", a["operation"])["phase"] == "cancelled"
    assert refresh.inspect("flora", "request", view["review"])["phase"] == "cancelled"
    assert request()["operation"] != a["operation"]


def test_open_wait_effect_and_session_do_not_transfer(seat):
    root = seat.root
    with seat.connect() as db:
        jobs.register_session(db, root, "local", "777")
        wait = waits.prepare(
            db,
            root,
            "original-reviewer",
            waits.OwnedResult(root.thread, "session", "777", "running"),
            clock="clock",
            boot="boot",
            deadline=30,
        )
    assert "waits" in refresh.inspect("flora")["action"]
    with seat.connect() as db:
        waits.record_turn(db, root, wait["id"], "manual")
        waits.inspected(
            db,
            root,
            wait["id"],
            waits.OwnedResult(root.thread, "session", "777", "completed"),
            turn="manual",
            first_action=True,
        )
    assert refresh.inspect("flora")["phase"] == "unavailable"
    with seat.connect() as db:
        jobs.record_session_result(db, root, "local", "777", exit_code=0)
        store.reserve_effect(db, "effect", root.lineage, 1, "fixture", {})
    assert "unknown_effects" in refresh.inspect("flora")["action"]
    with seat.connect() as db:
        store.record_effect(db, "effect", root.lineage, 1, "confirmed", {"ok": True})
    assert request()["scope"]["effects"][0]["status"] == "confirmed"


def test_controller_reserve_and_exact_owner_readback(seat):
    class Controller:
        confined = fenced = True
        controller_id = "fixture"
        epoch = 1
        process = jobs.ProcessIdentity(77, "stable", "boot")

        def start(self, job_id, *, expected_epoch, **kwargs):
            return self.inspect(job_id, expected_epoch=expected_epoch)

        def inspect(self, job_id, *, expected_epoch):
            assert expected_epoch == self.epoch
            return jobs.JobObservation(
                self.controller_id, job_id, self.process, jobs.JobState.RUNNING
            )

        def fence(self, job_id, *, previous, next_epoch):
            assert previous == self.epoch
            self.epoch = next_epoch
            return jobs.LeaseProof(
                job_id, self.controller_id, previous, next_epoch, self.process, "receipt"
            )

    controller = Controller()
    jobs.start(
        seat.connect,
        seat.root,
        job_id="owned",
        argv=["fixture"],
        cwd=seat.repo,
        grant=jobs.JobGrant("fixture", "scope", "on-request"),
        controller=controller,
    )
    assert "controller fence" in refresh.inspect("flora")["action"]
    from test_lifecycle import evidence, park

    proof = named_proof(seat)
    with seat.connect() as db:
        pin = refresh.capture(db, proof)
        refresh.settled(db, proof, pin, {"fixture": controller})
        res = lifecycle.prepare_successor(
            db,
            seat.root,
            park(db, seat.root),
            spec=seat.spec,
            config_digest="plan",
            worktree=str(seat.repo),
        )
        opts = dict(
            proof=evidence(db, seat.root, "released", res["intent"]),
            parent="next",
            endpoint="new",
            policy={"mode": "test"},
            children=seat.children("next"),
            adoption=dict(
                intent=res["intent"],
                parent="next",
                top_level=True,
                config_digest="plan",
                role_revision=seat.spec["role_revision"],
                worktree=str(seat.repo),
            ),
        )
        op = dict(pin=pin, proof=proof, reservation=res)
        found = adapter.fence(db, op, {"fixture": controller})
        with pytest.raises(store.UnresolvedEffect):
            adapter.fence(db, op, {"fixture": controller})
        value = found["owned"]
        opts["controller_proofs"] = {
            "owned": jobs.LeaseProof(
                **{**value, "process": jobs.ProcessIdentity(**value["process"])}
            )
        }
        lifecycle.activate(db, seat.root, res, **opts)
        assert jobs.list_jobs(db)[0]["epoch"] == 2


def named_proof(seat):
    return named.resolve("flora")[1]


def test_queued_graph_exact_rebind_and_single_delivery(seat):
    path = seat.dep.directory
    plan = dict(
        schema=1,
        enrollment=dict(mode="auto", coordinator="engine"),
        slices=[
            dict(
                id="run",
                nodes=[
                    dict(id=k, kind="work", seat="engine", task="Check receipt")
                    for k in ("first", "last")
                ],
            )
        ],
    )
    graph.apply(path, plan, expected_revision=None)

    def claim(epoch, prefix="test-"):
        return graph.reserve(
            path,
            seat="engine",
            lineage=seat.root.lineage,
            epoch=epoch,
            boundary=prefix + str(epoch),
            enrollment_pin=graph.enrollment(path, "engine"),
        )

    token = claim(1)["token"]
    assert refresh.inspect("flora")["phase"] == "unavailable"
    graph.delivery(path, token=token, disposition="delivered", native_turn="turn")
    graph.complete(
        path,
        token=token,
        seat="engine",
        lineage=seat.root.lineage,
        epoch=1,
        native_turn="turn",
        outcome="done",
        evidence="Observed",
    )
    graph.end_turn(
        path,
        token=token,
        lineage=seat.root.lineage,
        epoch=1,
        native_turn="turn",
        status="completed",
    )
    p = graph.refresh_snapshot(path)
    args = (path, p, "operation", "engine", seat.root.lineage, 1)
    graph.refresh_boundary(*args)
    graph.refresh_boundary(*args)
    with pytest.raises(graph.GraphConflict):
        claim(2)
    graph.refresh_boundary(*args, finish=True)
    graph.refresh_boundary(*args, finish=True)
    assert graph.refresh_snapshot(path)["coordinator"]["epoch"] == 2
    assert claim(1) is None
    with pytest.raises(graph.GraphConflict):
        claim(1, "unused-")
    assert claim(2)["occurrence"] == 2 and claim(2) is None


class Native:
    """Bounded, controlled native observations for exercising the durable workflow."""

    refresh_frozen = False
    domain_profiles = {}

    def __init__(self, seat):
        self.seat = seat
        self.turns = []

    def _request(self, method, params):
        if method == "thread/list":
            parent = params["parentThreadId"]
            return {
                "data": [
                    dict(id=c["child"], parentThreadId=parent, status={"type": "idle"})
                    for c in self.seat.children(parent)
                ]
                if parent in ("original", "candidate")
                else []
            }
        actor = params["threadId"]
        if method == "thread/read":
            return {
                "thread": dict(
                    id=actor,
                    parentThreadId=actor.split("-")[0] if "-" in actor else None,
                    status={"type": "idle"},
                    cwd=str(self.seat.repo),
                )
            }
        if method == "thread/backgroundTerminals/list":
            return {"data": []}
        assert method == "thread/turns/list"
        return {
            "data": [
                dict(
                    id=self.turns[-1],
                    status="completed",
                    itemsView="full",
                    items=[dict(type="agentMessage", text=self.text)],
                )
            ]
        }

    def connection_healthy(self):
        return True

    def freeze_refresh(self, *args):
        self.refresh_frozen = True
        return True

    def refresh_turn(self, thread, operation, prompt, *, tier=None):
        self.turns.append(store.new_id())
        self.text = (
            json.dumps(
                dict(
                    operation=operation,
                    settled=True,
                    summary="Small task",
                    result="Passed",
                    next="Compare once",
                    artifacts=["report"],
                )
            )
            if thread == "original"
            else "READY Compare once"
        )
        return self.turns[-1]

    def writer_for(self, thread, turn):
        return "refresh"

    def idle_after(self, thread, turn):
        return self.turns[-1] == turn

    def stop_for_refresh(self, thread, boundary):
        assert self.refresh_frozen

    def refresh_release(self):
        return {"stopped": True, "frontend": 11, "server": 12}


@pytest.fixture
def owner(seat, monkeypatch):
    monkeypatch.setattr(adapter.bootstrap, "_thread_uuid", lambda t: bool(t))
    monkeypatch.setattr(adapter, "successor_spec", lambda b, op: b.spec)
    return SimpleNamespace(
        connect=seat.connect,
        root=seat.root,
        endpoint="managed-mail:fixture",
        reservation=seat.res,
        thread="original",
        deployment=seat.dep,
        worktree=seat.repo,
        transport=Native(seat),
        spec=seat.spec,
        replacement=None,
        controllers={},
        boundary="idle",
        connection_receipt={"attempt": "one"},
        startup_children=seat.children("original"),
    )


def reviewed(owner):
    op = request()
    adapter.drive(owner)
    adapter.drive(owner)
    assert len(owner.transport.turns) == 1
    owner.boundary = owner.transport.turns[0]
    adapter.drive(owner)
    review = refresh.inspect("flora")
    assert review["operation"] == op["operation"] and review["phase"] == "review"
    return review


def test_successor_replay_and_interrupted_acknowledgment(seat, owner):
    review = reviewed(owner)

    def confirm():
        return refresh.inspect("flora", "confirm", review["confirmation"])

    assert confirm() == confirm()
    adapter.drive(owner)
    assert confirm()["phase"] == "reserved"
    op, spec = adapter.released(owner)
    with pytest.raises(store.StateConflict):
        adapter.released(owner)
    new = SimpleNamespace(
        **{
            **vars(owner),
            "reservation": op["reservation"],
            "replacement": op,
            "connection_receipt": {"attempt": "new", "build": {"version": "fixture"}},
            "endpoint": "new",
            "thread": "candidate",
            "root": None,
            "boundary": None,
            "graph": None,
            "transport": Native(seat),
            "startup_children": seat.children("candidate"),
        }
    )
    adapter.drive(new)
    adapter.drive(new)
    assert len(new.transport.turns) == 1
    assert confirm()["phase"] == "verifying"
    with seat.connect() as db:
        with pytest.raises(InterruptedError), store.transaction(db):
            adapter.activate(db, new, {"mode": "test"})
            raise InterruptedError()
        assert (
            lifecycle.generation(db, owner.root, "parked")
            and len(store.pending_transitions(db)) == 1
        )
        with store.transaction(db):
            adapter.activate(db, new, {"mode": "test"})
            new.root = mail.Root(owner.root.lineage, 2, new.thread)
            terminal_settings.record(db, new.root, "thread", op["pin"]["settings"])
    assert refresh.inspect("flora")["phase"] == "activated"
    new.boundary = new.transport.turns[0]
    adapter.drive(new)
    adapter.drive(new)
    final = refresh.inspect("flora")
    assert final["phase"] == "ready" and final == confirm()
    assert named.resolve("flora")[1]["generation"] == [owner.root.lineage, 2, "candidate"]
    assert len(new.transport.turns) == len(owner.transport.turns) == 1
    assert "nonce" not in json.dumps(final)


def test_policy_change_invalidates_review(seat, owner):
    view = reviewed(owner)
    with seat.connect() as db, store.transaction(db):
        terminal_settings.record(
            db,
            seat.root,
            "permission",
            dict(
                mode="read-only",
                state="pending",
                requested=":read-only",
                effective="fixture",
                domain_revision=0,
            ),
        )
    with pytest.raises(store.StateConflict):
        refresh.inspect("flora", "confirm", view["confirmation"])
    assert refresh.inspect("flora", "cancel", view["operation"])["phase"] == "cancelled"
    adapter.drive(owner)
    assert not owner.transport.refresh_frozen
    assert refresh.inspect("flora", "preview")["phase"] == "unavailable"


@pytest.mark.parametrize(
    "change",
    [
        {"settled": False},
        {"operation": "foreign"},
        {"artifacts": "report"},
        {"next": ""},
        {"extra": "field"},
    ],
)
def test_reject_unsettled_or_foreign_handoff(change):
    data = dict(
        operation="original", summary="Work", result="OK", next="Check", artifacts=[], settled=True
    )
    with pytest.raises(store.UnresolvedEffect):
        adapter.handoff(json.dumps({**data, **change}), "original")


def test_shortcut_edit_and_reconnect_wait_for_owner(seat, owner):
    request_row = request()
    for command in ("rename", "unlink"):
        view = named.proposal(None, None, command, "flora", "other")
        with pytest.raises(store.UnresolvedEffect):
            named.apply(None, view)
    with seat.connect() as db, pytest.raises(store.UnresolvedEffect):
        refresh.guard_reconnect(db, store.seats(db)[0])
    refresh.inspect("flora", "cancel", request_row["operation"])
    with seat.connect() as db:
        refresh.guard_reconnect(db, store.seats(db)[0])


def test_lost_owner_response_does_not_submit_twice(owner, monkeypatch):
    view = request()

    def lost(*args, **kwargs):
        owner.transport.turns.append("unconfirmed")
        raise OSError("Lost acknowledgment")

    monkeypatch.setattr(owner.transport, "refresh_turn", lost)
    adapter.handle(owner)
    result = refresh.inspect("flora", "request", view["review"])
    assert result["phase"] == "held" and result["last_phase"] == "asking"
    with pytest.raises(store.StateConflict):
        refresh.inspect("flora", "cancel", view["operation"])
    adapter.handle(owner)
    assert owner.transport.turns == ["unconfirmed"]


def test_atomic_park_rolls_back_before_reservation(seat, owner, monkeypatch):
    review = reviewed(owner)
    refresh.inspect("flora", "confirm", review["confirmation"])

    def fail(*args, **kwargs):
        raise InterruptedError("Before reservation")

    monkeypatch.setattr(lifecycle, "prepare_successor", fail)
    adapter.handle(owner)
    with seat.connect() as db:
        assert lifecycle.generation(db, seat.root, "active")
        assert not store.pending_transitions(db)
        assert db.execute("SELECT count(*) FROM handoffs").fetchone()[0] == 0
    assert refresh.inspect("flora")["cancellable"]
    assert refresh.inspect("flora", "cancel", review["operation"])["phase"] == "cancelled"


def test_exceptional_slot_preserves_disposition(seat):
    from harness import slots

    with seat.connect() as db:
        ticket = slots.request(db, seat.root, "exceptional")
    assert refresh.inspect("flora")["phase"] == "unavailable"
    with seat.connect() as db:
        with pytest.raises(store.UnresolvedEffect):
            slots.close(
                db, seat.root, ticket["intent"], child=None, receipt="none", verified_absent=False
            )
        slots.close(
            db, seat.root, ticket["intent"], child=None, receipt="absence", verified_absent=True
        )
    assert request()["scope"]["slots"][0]["state"] == "closed"


def test_project_rule_change_holds_review(seat, owner):
    review = reviewed(owner)
    rules = seat.repo / ".codex" / "rules"
    rules.mkdir(parents=True, exist_ok=True)
    (rules / "project.rules").write_text(
        'network_rule(host="example.org",protocol="https",decision="allow")\n'
    )
    with pytest.raises(store.StateConflict):
        refresh.inspect("flora", "confirm", review["confirmation"])
    assert refresh.inspect("flora")["phase"] == "review"


def test_literal_human_command_without_output_flags(seat, monkeypatch, capsys):
    assert main(["team", "refresh", "flora"]) == 0
    assert "preview" in capsys.readouterr().out
    monkeypatch.setattr(refresh.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(refresh.sys.stdout, "isatty", lambda: True)
    prompts = []
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or "n")
    assert main(["team", "refresh", "flora"]) == 0
    assert prompts == ["Ask this owner for a handoff? [y/N] "]
    assert "No handoff requested" in capsys.readouterr().out
    assert refresh.inspect("flora")["phase"] == "preview"


def _queued(seat):
    path = seat.dep.directory
    graph.apply(
        path,
        dict(
            schema=1,
            enrollment=dict(mode="auto", coordinator="engine"),
            slices=[
                dict(
                    id="run",
                    nodes=[
                        dict(id=key, kind="work", seat="engine", task="Check")
                        for key in ("one", "two")
                    ],
                )
            ],
        ),
        expected_revision=None,
    )
    claim = _claim(seat, 1, "first")
    graph.delivery(path, token=claim["token"], disposition="delivered", native_turn="before")
    graph.complete(
        path,
        token=claim["token"],
        seat="engine",
        lineage=seat.root.lineage,
        epoch=1,
        native_turn="before",
        outcome="done",
        evidence="first completed",
    )
    graph.end_turn(
        path,
        token=claim["token"],
        lineage=seat.root.lineage,
        epoch=1,
        native_turn="before",
        status="completed",
    )
    return graph.cursor(path)


def _claim(seat, epoch, boundary):
    path = seat.dep.directory
    return graph.reserve(
        path,
        seat="engine",
        lineage=seat.root.lineage,
        epoch=epoch,
        boundary=boundary,
        enrollment_pin=graph.enrollment(path, "engine"),
    )


@pytest.mark.parametrize("failure", ["caught", "crash", "during-cancel"])
def test_graph_hold_recovery_before_park(seat, owner, monkeypatch, failure):
    path = seat.dep.directory
    queued = _queued(seat)
    view = reviewed(owner)
    op = view["operation"]
    refresh.inspect("flora", "confirm", view["confirmation"])
    original = refresh.boundary

    def interrupt(*args, **kw):
        original(*args, **kw)
        if failure == "crash":
            raise SystemExit
        raise InterruptedError("after graph hold")

    monkeypatch.setattr(refresh, "boundary", interrupt)
    if failure == "crash":
        with pytest.raises(SystemExit):
            adapter.handle(owner)
    else:
        adapter.handle(owner)
    assert graph.report(path)["refresh_hold"]["operation"] == op
    assert graph.cursor(path) == queued
    assert refresh.inspect("flora")["cancellable"]
    with seat.connect() as db:
        assert lifecycle.generation(db, seat.root, "active")
        assert not store.pending_transitions(db)
        assert not db.execute("SELECT 1 FROM handoffs").fetchone()
    with pytest.raises(graph.GraphConflict):
        _claim(seat, 1, "held")
    if failure == "during-cancel":
        original_cancel = graph.cancel_refresh

        def lost(*args):
            original_cancel(*args)
            raise InterruptedError

        with monkeypatch.context() as patch:
            patch.setattr(graph, "cancel_refresh", lost)
            with pytest.raises(InterruptedError):
                refresh.inspect("flora", "cancel", op)
        assert refresh.inspect("flora")["phase"] == "cancelling"
        with pytest.raises(store.StateConflict):
            refresh.inspect("flora", "confirm", view["confirmation"])
    cancelled = refresh.inspect("flora", "cancel", op)
    assert cancelled["phase"] == "cancelled"
    assert refresh.inspect("flora", "cancel", op) == cancelled
    adapter.drive(owner)
    assert not owner.transport.refresh_frozen
    assert graph.report(path)["refresh_hold"] is None
    assert graph.cursor(path) == queued
    assert graph.refresh_snapshot(path)["coordinator"]["epoch"] == 1
    graph.pause(path, evidence="operator")
    graph.resume(path, evidence="operator")
    assert _claim(seat, 1, "after")["occurrence"] == 2
    assert _claim(seat, 1, "repeat") is None
    assert len(owner.transport.turns) == 1


def test_disconnected_confirmed_owner_can_cancel_once(seat, owner, monkeypatch):
    review = reviewed(owner)
    op = review["operation"]
    refresh.inspect("flora", "confirm", review["confirmation"])
    owner.rollover = None
    owner._close_usage = lambda: None
    managed.ManagedMailbox.disconnected(owner)
    signals = []
    monkeypatch.setattr(managed, "signal_endpoint", lambda *args: signals.append(args))
    status = refresh.inspect("flora", "confirm", review["confirmation"])
    assert status == refresh.inspect("flora")
    assert status["connection"] == managed.DISCONNECTED
    assert status["original_endpoint"] == owner.endpoint
    assert status["cancellable"] and "disconnected" in status["action"]
    target = seat.dep.id, status["identity"]["worktree_key"], "engine"
    web = refresh.control(target, dict(name="flora", action="status"))
    assert "Cancel refresh" in dashboard_forms.refresh_page(web)

    def client():
        session = control_stdio.Session()
        assert session.handle(dict(id="h", schema=1, op="hello"))["ok"]
        return session.handle(
            dict(
                id="r",
                schema=1,
                op="team-refresh",
                seat="engine",
                deployment=seat.dep.id,
                worktree_key=target[1],
                name="flora",
                action="cancel",
                ticket=op,
            )
        )["result"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(lambda _: client(), range(2))
    assert a == b and a["phase"] == "cancelled"
    with pytest.raises(store.StateConflict):
        refresh.inspect("flora", "confirm", review["confirmation"])
    with seat.connect() as db:
        refresh.guard_reconnect(db, store.seats(db)[0])
        assert lifecycle.generation(db, seat.root, "active")["endpoint"] == managed.DISCONNECTED
        assert not store.pending_transitions(db)
        assert not db.execute("SELECT 1 FROM handoffs").fetchone()
        assert (
            db.execute(
                "SELECT count(*) FROM events WHERE kind=? AND json_extract(detail,'$.phase')='cancelled'",
                (refresh.EVENT,),
            ).fetchone()[0]
            == 1
        )
    assert not signals and len(owner.transport.turns) == 1


def test_cancel_rechecks_writer_attempt(seat, owner):
    review = reviewed(owner)
    refresh.inspect("flora", "confirm", review["confirmation"])
    with seat.connect() as db, store.transaction(db):
        admission = store.writer_admission(db, seat.root.lineage, 1)
        store.event(
            db, "codex-writer-admitted", seat.root.lineage, 1, {**admission, "attempt": "other"}
        )
    status = refresh.inspect("flora")
    assert not status["cancellable"] and "original writer" in status["action"]
    with pytest.raises(store.UnresolvedEffect):
        refresh.inspect("flora", "cancel", review["operation"])
    assert refresh.inspect("flora") == status


def test_cancellation_never_drops_foreign_graph_hold(seat, owner):
    _queued(seat)
    path = seat.dep.directory
    view = reviewed(owner)
    refresh.inspect("flora", "confirm", view["confirmation"])
    graph.refresh_boundary(path, graph.refresh_snapshot(path), "different", "other", "peer", 1)
    adapter.handle(owner)
    assert refresh.inspect("flora")["phase"] == "held"
    assert refresh.inspect("flora", "cancel", view["operation"])["phase"] == "cancelled"
    assert graph.report(path)["refresh_hold"] == {"operation": "different", "seat": "other"}
    with pytest.raises(graph.GraphConflict):
        _claim(seat, 1, "must-remain-held")


def test_cancel_and_park_are_exclusive(seat, owner):
    _queued(seat)
    review = reviewed(owner)
    refresh.inspect("flora", "confirm", review["confirmation"])

    def cancel():
        try:
            return refresh.inspect("flora", "cancel", review["operation"])["phase"]
        except store.StateConflict:
            return "refused"

    with ThreadPoolExecutor(max_workers=2) as pool:
        park = pool.submit(adapter.handle, owner)
        result = pool.submit(cancel).result()
        park.result()
    state = refresh.inspect("flora")["phase"]
    assert (state, result) in (("cancelled", "cancelled"), ("reserved", "refused"))
    with seat.connect() as db:
        assert len(store.pending_transitions(db)) == int(state == "reserved")
        assert bool(graph.report(seat.dep.directory)["refresh_hold"]) == (state == "reserved")


def _initial_plan():
    return dict(
        schema=1,
        slices=[dict(id="run", nodes=[dict(id="first", kind="work", seat="engine", task="Check")])],
    )


def _first_plan_held(path, review):
    for attempt in (graph.preview, graph.apply):
        with pytest.raises(graph.GraphConflict, match=review["operation"]):
            attempt(path, _initial_plan(), expected_revision=None)
    assert not (path / graph.DATABASE).exists()


def test_first_graph_and_confirmation_serialize(seat, owner):
    path = seat.dep.directory
    review = reviewed(owner)

    def confirm():
        try:
            return refresh.inspect("flora", "confirm", review["confirmation"])["phase"]
        except store.StateConflict:
            return "stale"

    def apply():
        try:
            graph.apply(path, _initial_plan(), expected_revision=None)
            return "created"
        except graph.GraphConflict:
            return "held"

    with ThreadPoolExecutor(max_workers=2) as pool:
        decision = pool.submit(confirm)
        outcome = pool.submit(apply)
        result = decision.result(), outcome.result()
    assert result in (("confirmed", "held"), ("stale", "created"))
    if result[0] == "confirmed":
        _first_plan_held(path, review)
    assert refresh.inspect("flora", "cancel", review["operation"])["phase"] == "cancelled"
    if result[1] == "held":
        assert apply() == "created"
    assert graph.cursor(path)["current"]["occurrence"] == 1
    assert len(owner.transport.turns) == 1


def test_first_graph_after_interrupted_cancellation(seat, owner, monkeypatch):
    review = reviewed(owner)
    refresh.inspect("flora", "confirm", review["confirmation"])
    path = seat.dep.directory
    _first_plan_held(path, review)

    def interrupt(*args):
        raise InterruptedError("before cancellation acknowledgment")

    with monkeypatch.context() as patch:
        patch.setattr(graph, "cancel_refresh", interrupt)
        with pytest.raises(InterruptedError):
            refresh.inspect("flora", "cancel", review["operation"])
    assert refresh.inspect("flora")["phase"] == "cancelling"
    _first_plan_held(path, review)
    assert refresh.inspect("flora", "cancel", review["operation"])["phase"] == "cancelled"
    graph.preview(path, _initial_plan(), None)
    assert graph.apply(path, _initial_plan(), expected_revision=None)["current"]["occurrence"] == 1


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("after", [False, True])
def test_verified_graph_retry_never_resubmits(seat, owner, monkeypatch, after, existing):
    path = seat.dep.directory
    queued = _queued(seat) if existing else graph.cursor(path)
    review = reviewed(owner)

    def confirm():
        return refresh.inspect("flora", "confirm", review["confirmation"])

    confirm()
    adapter.drive(owner)
    if not existing:
        _first_plan_held(path, review)
    with pytest.raises(store.StateConflict):
        refresh.inspect("flora", "cancel", review["operation"])
    op, _ = adapter.released(owner)
    new = SimpleNamespace(
        **{
            **vars(owner),
            "reservation": op["reservation"],
            "replacement": op,
            "connection_receipt": {"attempt": "new", "build": {"version": "fixture"}},
            "endpoint": "new",
            "thread": "candidate",
            "root": None,
            "boundary": None,
            "graph": None,
            "transport": Native(seat),
            "startup_children": seat.children("candidate"),
        }
    )
    adapter.drive(new)
    with seat.connect() as db, store.transaction(db):
        adapter.activate(db, new, {"mode": "test"})
        new.root = mail.Root(owner.root.lineage, 2, new.thread)
        terminal_settings.record(db, new.root, "thread", op["pin"]["settings"])
    new.boundary = new.transport.turns[0]
    original = refresh.boundary

    def interrupt(*args, **kw):
        if after:
            original(*args, **kw)
        raise InterruptedError("graph release")

    with monkeypatch.context() as patch:
        patch.setattr(refresh, "boundary", interrupt)
        adapter.handle(new)
    status = refresh.inspect("flora")
    assert status["phase"] == "verified"
    if existing:
        assert bool(graph.report(path)["refresh_hold"]) != after
    else:
        _first_plan_held(path, review)
    assert graph.cursor(path) == queued
    assert "Finish verified transfer" in dashboard_forms.refresh_page(
        {**status, "description": "verified"}
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(lambda _: confirm(), range(2))
    assert a == b and a["phase"] == "ready"
    adapter.drive(new)
    assert new.replacement is None
    assert len(new.transport.turns) == len(owner.transport.turns) == 1
    if not existing:
        with seat.connect() as db:
            refresh.guard_reconnect(db, store.seats(db)[0])
        graph.preview(path, _initial_plan(), None)
        first = graph.apply(path, _initial_plan(), expected_revision=None)
        assert first["current"]["occurrence"] == 1
        assert confirm()["phase"] == "ready"
        assert graph.report(path) == first
        return
    assert graph.refresh_snapshot(path)["coordinator"]["epoch"] == 2
    assert graph.cursor(path) == queued
    assert sum(r["kind"] == "refresh-released" for r in graph.report(path)["history"]) == 1
    with pytest.raises(graph.GraphConflict):
        _claim(seat, 1, "stale")
    assert _claim(seat, 2, "once")["occurrence"] == 2
    assert _claim(seat, 2, "again") is None


def test_defaults_during_refresh(seat, owner):
    prior = reviewed(owner)
    path = seat.repo / ".harness/team.toml"
    path.write_text(
        path.read_text().replace("[roots.engine]", '[roots.engine]\nmodel = "gpt-6.3-astra"')
    )
    assert refresh.inspect("flora", "confirm", prior["confirmation"])["phase"] == "confirmed"
    with seat.connect() as db:
        assert store.seats(db)[0]["spec"]["model"] == "gpt-6.2-sol"


def test_readback_and_running_session_are_independent(seat, monkeypatch, capsys):
    from harness import host

    monkeypatch.chdir(seat.repo)
    monkeypatch.setattr(host, "host_report", lambda: {"cli_version": "fixture"})
    monkeypatch.setattr(
        host,
        "choices",
        lambda report, worktree: {
            "gpt-6.3-astra": {"efforts": ["xhigh"], "tiers": ["inherit"]},
            "gpt-6-luna": {"efforts": ["medium"], "tiers": ["inherit"]},
            "gpt-6.2-astra": {"efforts": ["high"], "tiers": ["inherit"]},
        },
    )
    args = ["root", "settings", "engine", "--model", "gpt-6.3-astra", "--json"]
    assert main(args) == 0
    row = json.loads(capsys.readouterr().out)["settings"]
    assert row["session"]["observed"]["thread"]["model"] == "gpt-6.2-sol"
    assert main([*args, "--apply", row["preview"]]) == 0
    saved = json.loads(capsys.readouterr().out)["settings"]
    assert saved["session"] == row["session"] and saved["effective"]["model"] == "gpt-6.3-astra"
    assert main(["lineage", "history", "engine", "--json"]) == 0
    history = json.loads(capsys.readouterr().out)
    assert history["lineages"][0]["generations"][0]["owner"] == "original"
    assert history["retained_seat_usage"] is not None
