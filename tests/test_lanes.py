"""Disposable managed actor records, real ledger, worktrees and local Git remote."""

import hashlib
import http.client
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_peer_links import initialize, pair
from test_peer_mail import connect

from harness import (
    batches,
    cli,
    discovery,
    lanes,
    launch,
    mail,
    managed_policy,
    peer_links,
    store,
    teams,
)


def git(p, *args):
    return subprocess.check_output(["git", "-C", str(p), *args], text=True).strip()


def run(f, name, op, **fields):
    return lanes.operate(f.repo[name], f.actors[name], dict(op=op, **fields))


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    return make_fleet(tmp_path, monkeypatch)


def make_fleet(tmp_path, monkeypatch, customize=None):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private"))
    main = tmp_path / "main"
    repo, dep, _, _ = initialize(main)
    git(main, "config", "user.name", "Synthetic")
    git(main, "config", "user.email", "synthetic@example.invalid")
    (main / "source").write_text("before\n")
    git(main, "add", "source")
    git(main, "commit", "-qm", "initial")
    paths = dict(oak=main, elm=main)
    for name in ("pine", "fir", "integrate"):
        git(main, "worktree", "add", "-q", "-b", name, str(tmp_path / name))
        if name != "integrate":
            paths[name] = tmp_path / name
    remote = tmp_path / "bare"
    git(main, "clone", "-q", "--bare", str(main), str(remote))
    actors = {}
    repos = {name: discovery.discover(p) for name, p in paths.items()}
    with store.connect(dep.directory, dep.id) as db:
        for name, p in paths.items():
            spec = {"role": name, "managed_workspace_write": True}
            r = store.reserve_launch(
                db,
                name,
                expected_epoch=0,
                config_digest="config",
                role_revision="role",
                worktree=str(p),
                spec=spec,
            )
            actor = peer_links.Actor(
                r["lineage"], 1, store.new_id(), "managed-mail:/tmp/" + store.new_id()
            )
            store.launch_attempt(db, r)
            policy = managed_policy.RootPermissions.for_generation(p, r, spec).binding()
            store.commit_binding(
                db,
                r,
                parent=actor.thread,
                endpoint=actor.endpoint,
                children=[],
                policy=dict(**policy, actor_mode="managed-root-mail", approval="on-request"),
            )
            actors[name] = actor
        mail.approve_roles(db, {n: [x for x in paths if x != n] for n in paths})
    plan = dict(
        schema=1,
        coordinator="elm",
        lanes=[
            dict(seat="pine", steps=[dict(id="a", canonical="oak"), dict(id="d")]),
            dict(seat="oak", steps=[dict(id="b", after=["a"])]),
            dict(seat="fir", steps=[dict(id="c")]),
        ],
        delegates=[["pine", "fir"]],
        git=dict(
            worktree=str(tmp_path / "integrate"),
            remote=str(remote),
            ref="refs/heads/integrate",
            expires=int(time.time()) + 600,
        ),
    )
    if customize:
        customize(plan)
    p = tmp_path / "plan.json"
    p.write_text(json.dumps(plan))
    monkeypatch.chdir(main)

    def command(*args):
        return cli.dispatch(cli.parser().parse_args(["lanes", *map(str, args)]))["coordination"]

    ticket = command("preview", p)["ticket"]
    assert command("apply", p, ticket)["enabled"]
    with pytest.raises(ValueError):
        command("apply", p, ticket)
    return SimpleNamespace(
        repo=repos, actors=actors, plan=plan, dep=dep, command=command, paths=paths, remote=remote
    )


def edit(f, name, op, **kw):
    return run(f, name, op, id=op + name, lane=name, occurrence=1, **kw)


def produce(f):
    edit(f, "pine", "start")
    (f.paths["pine"] / "source").write_text("accepted\n")
    pin = run(f, "pine", "git-preview")
    kw = dict(patch=pin["patch"], evidence="test log")
    edit(f, "pine", "finish", **kw)
    with pytest.raises(ValueError):
        run(f, "elm", "accept", lane="pine", occurrence=1, id="foreign", **kw)
    edit(f, "pine", "accept", **kw, git=pin)
    with pytest.raises(ValueError):
        edit(f, "pine", "handoff")
    run(f, "oak", "canonical", lane="pine", occurrence=1, id="owner", **kw)
    return edit(f, "pine", "handoff")["request"]


def decide(f, request):
    return run(
        f,
        "elm",
        "pass",
        id="pass1",
        decisions={"pine": dict(request=request, decision="accept", evidence="verified")},
    )


def test_rotate_dependency_and_replay(fleet):
    f = fleet
    with pytest.raises(ValueError):
        edit(f, "oak", "start")
    with ThreadPoolExecutor(2) as pool:
        other = pool.submit(edit, f, "fir", "start")
        req = produce(f)
        assert other.result()["phase"] == "working"
    with pytest.raises(ValueError):
        decide(f, "wrong")
    result = decide(f, req)
    assert result["visited"] == ["pine", "oak", "fir"] and decide(f, req) == result
    second = run(f, "elm", "pass", id="pass2", decisions={})
    assert second["visited"] == ["oak", "fir", "pine"]
    assert edit(f, "oak", "start")["phase"] == "working"
    status = f.command("status")
    assert (
        status["rotation"] == ["fir", "pine", "oak"] and status["lanes"]["pine"]["previous"] == "a"
    )
    with store.connect(f.dep.directory, f.dep.id) as db:
        assert (
            db.execute("SELECT count(*) FROM messages WHERE reply_to=?", (req,)).fetchone()[0] == 1
        )
        assert "coordinator elm" in lanes.views(db)[f.actors["fir"].lineage]["summary"]
        with pytest.raises(ValueError):
            lanes.refresh_guard(db, f.actors["oak"].lineage)
    seats = {x["alias"]: x for t in teams.inventory()["teams"] for x in t["seats"]}
    for seat in f.paths:
        assert (
            launch.roster(f.repo["oak"], recover_status=True, seat=seat)["seat"]["coordination"]
            == seats[seat]["coordination"]
        )


def test_git_once(fleet):
    f = fleet
    main = f.paths["oak"]
    (main / "draft").write_text("untouched")
    git(main, "add", "draft")
    before = git(main, "ls-files", "--stage")
    req = produce(f)
    decide(f, req)
    kw = dict(request=req, node="a")
    with pytest.raises(ValueError):
        run(f, "pine", "commit", **kw)
    with pytest.raises(ValueError):
        run(f, "elm", "push", **kw)
    head = run(f, "elm", "commit", **kw)["head"]
    with pytest.raises(ValueError):
        run(f, "elm", "commit", **kw)
    assert run(f, "elm", "push", **kw)["head"] == head
    with pytest.raises(ValueError):
        run(f, "elm", "push", **kw)
    assert git(f.remote, "rev-parse", "refs/heads/integrate") == head
    assert (
        git(main, "ls-files", "--stage") == before and (main / "draft").read_text() == "untouched"
    )


def test_stale_patch(fleet):
    req = produce(fleet)
    decide(fleet, req)
    (fleet.paths["pine"] / "source").write_text("different")
    with pytest.raises(ValueError):
        run(fleet, "elm", "commit", node="a", request=req)
    assert not fleet.command("status")["unresolved"]


def link_fixture(f, tmp_path):
    side = initialize(tmp_path / "side")
    actor = connect(side)
    elm = f.actors["elm"]
    link = pair(side, (f.repo["elm"], f.dep, elm.lineage, elm.thread))
    f.actors["birch"] = actor
    f.repo["birch"] = side[0]
    return link["id"]


def grant_fixture(f, tmp_path, link, service, handler):
    cred = service["credential_files"][handler]
    from pathlib import Path

    pin = hashlib.sha256(Path(cred).read_bytes()).hexdigest()
    grant = dict(
        link=link,
        service="gitlab" if "api/v4" in service["metadata_path"] else "jira",
        issue=service["metadata_path"],
        url=service["base_url"],
        expiry=int(time.time()) + 600,
        authority="disposable",
        gates="one comment",
        purpose="qualification",
        completion="match readback",
        operations=["metadata", "comments", "post", "readback"],
        payload=service["approved_payload"],
        credentials={handler: dict(path=cred, sha256=pin)},
        ca=dict(path=service["ca_file"], sha256=service["ca_sha256"]),
    )
    p = tmp_path / "private.json"
    p.write_text(json.dumps(grant))
    p.chmod(0o600)
    key = lanes.digest(grant)
    assert any(
        b["grant"] == key
        for b in batches.operator(f.repo["elm"], SimpleNamespace(action="batch-grant", file=p))[
            "batches"
        ]
    )
    return key


def batch_fixture(fleet, tmp_path):
    f = fleet
    link = link_fixture(f, tmp_path)
    p = tmp_path / "private-key"
    p.write_bytes(b"synthetic")
    p.chmod(0o600)
    service = dict(
        metadata_path="/api/v4/projects/1/issues/2",
        base_url="https://127.0.0.1:1111",
        credential_files={"maintenance": str(p)},
        ca_file=str(p),
        ca_sha256=hashlib.sha256(p.read_bytes()).hexdigest(),
        approved_payload={"body": "trial"},
    )
    key = grant_fixture(f, tmp_path, link, service, "maintenance")
    own = dict(grant=key, role="maintenance", link=link)
    other = dict(own, role="coordinator")
    return own, other


@pytest.mark.parametrize("missing", ["ssl", "HTTPSConnection", "context"])
def test_batch_missing_transport_preserves_authorization(fleet, tmp_path, monkeypatch, missing):
    import ssl

    f = fleet
    own, other = batch_fixture(f, tmp_path)
    run(f, "birch", "batch-request", **own)
    run(f, "elm", "batch-ack", handler="maintenance", **other)
    before = batches.inventory(f.dep)
    assert len(before) == 1 and len(before[0]["decisions"]) == 2
    assert before[0]["state"] == "active" and not before[0]["receipts"]
    monkeypatch.setattr(batches, "_invoke", lambda *args: pytest.fail("Unexpected invocation"))
    if missing == "ssl":
        monkeypatch.setitem(sys.modules, "ssl", None)
    elif missing == "HTTPSConnection":
        monkeypatch.delattr(http.client, "HTTPSConnection")
    else:

        def unavailable(protocol):
            raise OSError("TLS context unavailable")

        monkeypatch.setattr(ssl, "SSLContext", unavailable)
    with pytest.raises(store.StateConflict, match="HTTPS transport unavailable"):
        run(f, "birch", "batch-metadata", **own)
    assert batches.inventory(f.dep) == before


@pytest.mark.parametrize("failure", [OSError, http.client.HTTPException])
def test_batch(fleet, tmp_path, monkeypatch, failure):
    f = fleet
    own, other = batch_fixture(f, tmp_path)
    seen = []

    def invoke(g, h, op, client, context):
        assert client is http.client.HTTPSConnection and context.check_hostname
        seen.append(op)
        if op == "post":
            raise failure("lost")
        return {"status": 200}

    monkeypatch.setattr(batches, "_invoke", invoke)
    with pytest.raises(ValueError):
        run(f, "birch", "batch-metadata", **own)
    run(f, "birch", "batch-request", **own)
    with pytest.raises(ValueError):
        run(f, "elm", "batch-ack", handler="coordinator", **other)
    run(f, "elm", "batch-ack", handler="maintenance", **other)
    with pytest.raises(ValueError):
        run(f, "elm", "batch-metadata", **other)
    for op in ("metadata", "comments"):
        run(f, "birch", "batch-" + op, **own)
    with pytest.raises(store.UnresolvedEffect):
        run(f, "birch", "batch-post", **own)
    with pytest.raises(ValueError):
        run(f, "birch", "batch-post", **own)
    before = batches.inventory(f.dep)
    assert before[0]["receipts"][-1]["outcome"] == "unknown"
    with monkeypatch.context() as blocked:
        blocked.delattr(http.client, "HTTPSConnection")
        with pytest.raises(store.StateConflict, match="HTTPS transport unavailable"):
            run(f, "birch", "batch-readback", **own)
        assert batches.inventory(f.dep) == before
    assert run(f, "birch", "batch-readback", **own)["state"] == "closed"
    assert seen == ["metadata", "comments", "post", "readback"]


def test_progress_and_receipt(fleet, tmp_path, monkeypatch):
    from harness import services

    f = fleet
    p = tmp_path / "operator.json"
    p.write_text(
        json.dumps(dict(kind="notify", seat="pine", socket="test", expiry=int(time.time()) + 60))
    )
    p.chmod(0o600)
    monkeypatch.setattr(services, "_socket", lambda p: [1, 2, 3])
    key = f.command("service-grant", p)["scopes"][0]["grant"]
    calls = []

    def submit(g, args, check):
        check()
        calls.append(args["id"])
        if args["id"] == "two":
            raise OSError()
        return dict(accepted=args["id"])

    monkeypatch.setattr(services, "_invoke", submit)
    kw = dict(grant=key, kind="notify", category="progress", text="ready", id="one")
    with pytest.raises(ValueError):
        run(f, "fir", "service", **kw)
    with pytest.raises(ValueError):
        run(f, "pine", "service", **dict(kw, text="x" * 401))
    assert run(f, "pine", "service", **kw)["state"] == "accepted"
    kw.update(id="two")
    with pytest.raises(ValueError):
        run(f, "pine", "service", **kw)
    kw.update(category="decision")
    with pytest.raises(store.UnresolvedEffect):
        run(f, "pine", "service", **kw)
    with pytest.raises(ValueError):
        run(f, "pine", "service", **kw)
    assert calls == ["one", "two"]
    rows = f.command("service-ack", "one")["events"]
    assert [r["state"] for r in rows] == ["unknown", "acknowledged"]
    f.command("service-revoke", key)
    with pytest.raises(ValueError):
        run(f, "pine", "service", **dict(kw, id="three"))


def test_human(fleet):
    f = fleet
    req = produce(f)
    run(
        f,
        "elm",
        "pass",
        id="stop",
        decisions={"pine": dict(request=req, decision="human", evidence="operator decision")},
    )
    assert edit(f, "fir", "start")["phase"] == "working"
    with pytest.raises(ValueError):
        f.command("release", "pine", 1, "stale")
    assert (
        f.command("release", "pine", 2, "operator reviewed")["lanes"]["pine"]["phase"] == "queued"
    )


def test_lost_git(fleet, monkeypatch):
    from harness import integration

    f = fleet
    req = produce(f)
    decide(f, req)
    original = integration._git
    calls = []

    def lose(path, *args, **kwargs):
        value = original(path, *args, **kwargs)
        if args[0] == "commit":
            calls.append(1)
            raise OSError()
        return value

    monkeypatch.setattr(integration, "_git", lose)
    with pytest.raises(store.UnresolvedEffect):
        run(f, "elm", "commit", node="a", request=req)
    with pytest.raises(ValueError):
        run(f, "elm", "commit", node="a", request=req)
    assert calls == [1] and len(f.command("status")["unresolved"]) == 1


def indexed_report(home, parent, turn, args, observed):
    """Supply the indexed rollout read by the installed first-action verifier."""
    import sqlite3
    from contextlib import closing

    from harness import native_poll

    path = home / "sessions" / f"fixture-{parent}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(home / "state_5.sqlite")) as db:
        db.execute("CREATE TABLE IF NOT EXISTS threads(id TEXT PRIMARY KEY, rollout_path TEXT)")
        db.execute("INSERT OR REPLACE INTO threads VALUES(?,?)", (parent, str(path)))
        db.commit()
    call = dict(type="custom_tool_call", name="exec", call_id=turn, input=native_poll.source("73"))
    output = [
        dict(type="input_text", text="Script completed\nWall time 0.0 seconds\nOutput:\n"),
        dict(type="input_text", text=json.dumps(dict(output="", **observed))),
    ]
    reply = dict(type="custom_tool_call_output", call_id=turn, output=output)
    report = dict(type="function_call", name="harness_wait", arguments=json.dumps(args))
    rows = [
        dict(type="session_meta", payload=dict(id=parent)),
        dict(type="event_msg", payload=dict(type="task_started", turn_id=turn)),
        *(dict(type="response_item", payload=p) for p in (call, reply, report)),
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


@pytest.fixture
def producer(active, monkeypatch):
    from contextlib import nullcontext

    from harness import managed_delegation, managed_wait, return_clock, waits

    db, directory, root, _ = active
    home = directory / "native"
    monkeypatch.setenv("CODEX_HOME", str(home))
    spec = waits._current(db, root)
    spec.update(managed_wait_reviewer="reviewer", family=dict(mode="optional", transfer=False))
    db.execute(
        "UPDATE launch_specs SET spec=? WHERE intent=(SELECT id FROM launch_intents WHERE lineage=?)",
        (store.encoded(spec), root.lineage),
    )
    db.execute(
        "UPDATE generations SET policy=?",
        (store.encoded(dict(actor_mode="managed-root-mail", approval="on-request")),),
    )
    db.execute("CREATE TABLE coordination(id INTEGER PRIMARY KEY,body TEXT)")
    owners = {k: lanes._pin(db, k) for k in ["engine", "review"]}
    lanes.save(
        db,
        dict(
            owners=owners,
            plan=dict(coordinator="review"),
            cursors=dict(engine=dict(phase="working")),
        ),
    )
    reviewer = "engine-reviewer"
    monkeypatch.setattr(
        managed_delegation, "binding", lambda *a, **kw: SimpleNamespace(child_id=reviewer)
    )
    p = SimpleNamespace(
        db=db, root=root, now=1000, boot="boot", item="live", turn="start", calls=[]
    )

    def connect():
        return nullcontext(db)  # The active fixture holds the deployment lock.

    transport = SimpleNamespace(
        lifetime=object(),
        admitted_turn=lambda parent, turn: (parent, turn) == (root.thread, p.turn),
        writer_for=lambda *a: "controller",
        ready_participants=lambda *a: [
            dict(profile="reviewer", child=reviewer, task_path="/root/reviewer")
        ],
        request=lambda method, params: dict(data=[dict(processId="73", itemId=p.item)]),
    )
    box = SimpleNamespace(
        connect=connect,
        transport=transport,
        endpoint="fixture",
        thread=root.thread,
        previous=None,
        deployment=SimpleNamespace(directory=directory, id="team"),
        spec=spec,
        startup_children=[dict(slot="reviewer", child=reviewer)],
    )

    def enrollment():
        w = managed_wait.WaitEnrollment(box)
        w.clock = lambda: return_clock.ClockReading("monotonic_ns", p.boot, p.now)
        w.sessions.admitted(p.turn)
        return w

    w = enrollment()
    item = dict(type="commandExecution", processId="73", id=p.item)
    w.sessions.observe(
        root.thread,
        dict(method="item/started", params=dict(threadId=root.thread, turnId=p.turn, item=item)),
    )

    def prepare(delay, **kw):
        args = dict(action="prepare", handle="73", due_in_seconds=delay, lane="engine")
        return w.prepare(root, p.turn, {**args, **kw})

    def check(original, *, timeout_ms):
        assert timeout_ms == 0
        p.calls.append("check")
        return return_clock.ParentCheck(
            root.thread, root.lineage, root.epoch, return_clock.ParentState.IDLE, "fixture"
        )

    def send(*args):
        p.calls.append("send")
        return return_clock.PushReceipt(return_clock.PushState.DELIVERED, "receipt", p.turn)

    def close(packet, case="running"):
        nonlocal w
        cycle = packet["cycle"]
        waits.assigned(db, root, cycle, reviewer, "assignment")
        p.now = packet["due_ns"]
        p.turn = "returned-" + cycle
        if case == "withdrawn":
            waits.withdraw(db, root, cycle)
        else:
            result = waits.run_cycle(
                connect,
                root,
                cycle,
                reviewer,
                read_clock=w.clock,
                sleep=lambda _: pytest.fail(),
                check_parent=check,
                send_guarded=send,
            )
            assert result.disposition == "push-delivered"
        w = enrollment()  # No in-memory item on the new parent turn.
        args = dict(
            action="close" if case == "withdrawn" else "report",
            cycle=cycle,
            handle="73",
            status="completed" if case == "terminal" else "running",
        )
        observed = (
            dict(exit_code=0)
            if case == "terminal"
            else dict(session_id=74 if case == "foreign" else 73)
        )
        indexed_report(home, root.thread, p.turn, args, observed)
        receipt = w.report(root, p.turn, args)
        assert receipt["source"] == "native-first-poll"
        if case == "withdrawn":
            with pytest.raises(store.StateConflict):
                w.report(root, p.turn, args)
        else:
            assert w.report(root, p.turn, args) == receipt
        p.now += 1
        return waits.packet(db, cycle)

    p.prepare, p.close = prepare, close
    return p


def test_continuation(producer):
    from harness import return_clock, waits

    p = producer
    state = lanes.load(p.db)
    state["cursors"]["engine"]["phase"] = "queued"
    lanes.save(p.db, state)
    with pytest.raises(store.StateConflict):
        p.prepare(120)
    assert not waits.pending(p.db)
    state["cursors"]["engine"]["phase"] = "working"
    lanes.save(p.db, state)
    for delay in (120, 300, 600):
        with pytest.raises(store.StateConflict):
            p.prepare(delay, latest_dispatch_in_seconds=delay + 121)
        packet = p.prepare(delay)
        assert packet["allowance"] == 1
        assert packet["due_ns"] == p.now + delay * return_clock.SECOND_NS
        assert packet["latest_dispatch_ns"] == packet["due_ns"] + 120 * return_clock.SECOND_NS
        with pytest.raises(store.StateConflict):
            p.prepare(delay)
        row = p.close(packet)
        assert row["owner"] == row["original_child"] == "engine-reviewer"
        assert row["phase"] == "closed" and row["turn"] == p.turn
        assert row["checked"] == row["pushed"] == 1
    with pytest.raises(store.StateConflict, match="budget"):
        p.prepare(600)
    assert p.calls == ["check", "send"] * 3
    assert p.db.execute("SELECT count(*) FROM waits").fetchone()[0] == 3
    assert len(lanes.load(p.db)["cursors"]["engine"]["cycles"]["engine"]) == 3


@pytest.mark.parametrize(
    "case",
    [
        "withdrawn",
        "foreign",
        "terminal",
        "boot",
        "handle",
        "turn",
        "item",
        "unknown",
        "receipt",
        "witness",
        "stale",
        "producer",
    ],
)
def test_continuation_stops(producer, case):
    p = producer
    packet = p.prepare(120)
    if case == "foreign":
        with pytest.raises(store.StateConflict, match="First poll not verified"):
            p.close(packet, case)
    else:
        row = p.close(packet, case)
        if case == "boot":
            p.boot = "changed"
        elif case == "turn":
            p.turn = "other"
        elif case == "item":
            p.item = "reused"
        elif case == "unknown":
            p.db.execute("UPDATE waits SET disposition='push-unknown'")
        elif case == "receipt":
            p.db.execute("UPDATE waits SET push_receipt=NULL")
        elif case == "witness":
            poll = json.loads(row["inspection"])
            poll.pop("call")
            p.db.execute("UPDATE waits SET inspection=?", (store.encoded(poll),))
        elif case == "stale":
            state = lanes.load(p.db)
            state["owners"]["engine"]["epoch"] += 1
            lanes.save(p.db, state)
        elif case == "producer":
            state = lanes.load(p.db)
            state["cursors"]["engine"]["cycles"]["engine"][0]["producer"] = "review"
            lanes.save(p.db, state)
    with pytest.raises(store.StateConflict):
        p.prepare(300, handle="74" if case == "handle" else "73")
    assert p.db.execute("SELECT count(*) FROM waits").fetchone()[0] == 1
    assert len(lanes.load(p.db)["cursors"]["engine"]["cycles"]["engine"]) == 1
    assert p.calls == ([] if case == "withdrawn" else ["check", "send"])


def test_delegate_checkpoint_and_original_only(fleet, monkeypatch):
    from harness import managed

    f = fleet
    root = f.actors["pine"]
    slot = dict(role="communicator", model="test", effort="medium")
    receipt = dict(**slot, slot="copilot", ordinal=0, parent=root.thread, child=store.new_id())
    participant = dict(
        **receipt,
        profile="peer",
        task_path="/root/copilot",
        permission_profile=":read-only",
        approval_policy="on-request",
    )
    box = SimpleNamespace(
        spec=dict(
            managed_startup_roles={"copilot": "peer"},
            family={"mode": "exceptional"},
            slots={"copilot": slot},
        ),
        connect=lambda: store.connect(f.dep.directory, f.dep.id),
        transport=SimpleNamespace(
            ready_participants=lambda saved: [participant] if saved == [receipt] else []
        ),
        startup_children=[receipt],
        deployment=f.dep,
        endpoint=root.endpoint,
    )
    monkeypatch.setattr(managed, "_signal", lambda *a: None)
    args = dict(op="delegate", to="fir")
    with pytest.raises(ValueError):
        lanes.prepare_delegate(box, root, args)
    with box.connect() as db, store.transaction(db):
        store.bind_child_in_transaction(db, root.lineage, 1, root.thread, receipt)
    with pytest.raises(ValueError):
        lanes.prepare_delegate(box, root, {**args, "to": "oak"})
    assert lanes.prepare_delegate(box, root, args) == dict(
        ready=True, child=receipt["child"], to="fir"
    )
    send = dict(action="send", to="fir", id="once", body="handoff")
    for change in (
        dict(parent="other"),
        dict(child="other"),
        dict(permission_profile=":workspace-write"),
    ):
        with pytest.raises(ValueError):
            lanes.delegated(box, root, {**participant, **change}, send)
    for _ in range(2):
        lanes.delegated(box, root, participant, send)
    with box.connect() as db:
        assert db.execute("SELECT count(*) FROM messages WHERE kind='delegated'").fetchone()[0] == 1


def _occupy(f, path, condition):
    if condition == "merge":
        other = f.paths["fir"]
        git(other, "commit", "--allow-empty", "-qm", "pending review")
        git(path, "merge", "--no-ff", "--no-commit", git(other, "rev-parse", "HEAD"))
        assert git(path, "rev-parse", "MERGE_HEAD") == git(other, "rev-parse", "HEAD")
    elif condition == "draft":
        git(path, "config", "status.showUntrackedFiles", "no")
        (path / "draft").write_text("private work")
    else:
        with store.connect(f.dep.directory, f.dep.id) as db:
            spec = dict(role="separate", managed_workspace_write=True)
            rec = store.reserve_launch(
                db,
                "separate",
                expected_epoch=0,
                config_digest="config",
                role_revision="role",
                worktree=str(path),
                spec=spec,
            )
            if condition == "reserved":
                return
            assert condition == "active"
            store.launch_attempt(db, rec)
            policy = managed_policy.RootPermissions.for_generation(path, rec, spec).binding()
            store.commit_binding(
                db,
                rec,
                parent=store.new_id(),
                endpoint="managed-mail:/tmp/" + store.new_id(),
                children=[],
                policy=dict(**policy, actor_mode="managed-root-mail", approval="on-request"),
            )


@pytest.mark.parametrize("boundary", ["enroll", "commit", "push"])
@pytest.mark.parametrize("condition", ["merge", "active", "reserved", "draft"])
def test_dedicated_destination(fleet, boundary, condition, tmp_path):
    f = fleet
    path = tmp_path / "integrate"
    plan = tmp_path / "plan.json"
    if boundary == "enroll":
        ticket = f.command("preview", plan)["ticket"]
    else:
        req = produce(f)
        decide(f, req)
        if boundary == "push":
            run(f, "elm", "commit", node="a", request=req)
    _occupy(f, path, condition)

    def snapshot():
        with store.connect(f.dep.directory, f.dep.id) as db:
            effects = list(map(tuple, db.execute("SELECT id,status FROM effects ORDER BY id")))
            owners = store.seats(db)
        merge = Path(git(path, "rev-parse", "--absolute-git-dir")) / "MERGE_HEAD"
        return (
            git(path, "rev-parse", "HEAD"),
            git(path, "ls-files", "--stage"),
            git(f.remote, "rev-parse", f.plan["git"]["ref"]),
            (path / "source").read_bytes(),
            merge.read_bytes() if merge.exists() else None,
            (path / "draft").read_bytes() if (path / "draft").exists() else None,
            effects,
            owners,
        )

    before = snapshot()
    if boundary == "enroll":
        with pytest.raises(ValueError):
            f.command("preview", plan)
        with pytest.raises(ValueError):
            f.command("apply", plan, ticket)
    else:
        with pytest.raises(ValueError):
            run(f, "elm", boundary, node="a", request=req)
    assert snapshot() == before


def test_staged_change_is_held(fleet, monkeypatch, tmp_path):
    from harness import integration

    f = fleet
    req = produce(f)
    decide(f, req)
    dest = tmp_path / "integrate"
    base = git(dest, "rev-parse", "HEAD")
    original = integration._git

    def competing_index(path, *args, **kwargs):
        value = original(path, *args, **kwargs)
        if args[:2] == ("apply", "--index"):
            # Leave the working copy as accepted but change the staged bytes.
            source = path / "source"
            approved = source.read_bytes()
            source.write_text("another draft")
            git(path, "add", "source")
            source.write_bytes(approved)
        return value

    monkeypatch.setattr(integration, "_git", competing_index)
    with pytest.raises(store.UnresolvedEffect):
        run(f, "elm", "commit", node="a", request=req)
    assert git(dest, "rev-parse", "HEAD") == base
    assert git(dest, "show", ":source") == "another draft"
    assert len(f.command("status")["unresolved"]) == 1


def test_explicit_repeat_requires_fresh_original_running_poll(producer):
    p = producer
    state = lanes.load(p.db)
    state["plan"]["repeat_ten"] = True
    lanes.save(p.db, state)
    for delay in (120, 300, 600, 600):
        p.close(p.prepare(delay))
    with pytest.raises(store.StateConflict):
        p.prepare(300)
    p.close(p.prepare(600), "terminal")
    with pytest.raises(store.StateConflict):
        p.prepare(600)
    assert p.calls == ["check", "send"] * 5


@pytest.mark.parametrize("decision", ["revise", "human"])
def test_blocker_never_accepts_source_or_stops_independent_lane(fleet, decision):
    f = fleet
    edit(f, "pine", "start")
    with pytest.raises(ValueError):
        run(f, "elm", "block", id="spoof", lane="pine", occurrence=1, evidence="blocked")
    with ThreadPoolExecutor(2) as pool:
        other = pool.submit(edit, f, "fir", "start")
        row = edit(f, "pine", "block", evidence="needs operator")
        assert other.result()["phase"] == "working"
    req = row["request"]
    assert row["phase"] == "blocked" and "patch" not in row
    with pytest.raises(ValueError):
        decide(f, req)
    with pytest.raises(ValueError):
        edit(f, "pine", "handoff")
    with store.connect(f.dep.directory, f.dep.id) as db:
        for name in ("pine", "elm"):
            with pytest.raises(ValueError):
                lanes.refresh_guard(db, f.actors[name].lineage)
        assert mail._message(db, req)["status"] == "pending"
    kw = dict(evidence="verified", patch="b" * 64)
    edit(f, "fir", "finish", **kw)
    edit(f, "fir", "accept", **kw)
    own = edit(f, "fir", "handoff")["request"]
    a = run(
        f,
        "elm",
        "pass",
        id="passA",
        decisions={"fir": dict(request=own, decision="accept", evidence="ok")},
    )
    assert a["next"] == ["oak", "fir", "pine"]
    pending = f.command("status")
    assert pending["lanes"]["pine"]["request"] == req and set(pending["accepted"]) == {"c"}
    args = dict(
        id="passB",
        decisions={"pine": dict(request=req, decision=decision, evidence="resolve scope")},
    )
    b = run(f, "elm", "pass", **args)
    assert b == run(f, "elm", "pass", **args) and b["visited"] == a["next"]
    status = f.command("status")
    p = status["lanes"]["pine"]
    assert p["occurrence"] == 2 and p["node"] == "a" and status["lanes"]["oak"]["missing"] == ["a"]
    assert p["phase"] == ("queued" if decision == "revise" else "human")
    with store.connect(f.dep.directory, f.dep.id) as db:
        result = mail._message(db, p["reply"])
        assert result["reply_to"] == req and result["recipient"] == f.actors["pine"].lineage
        assert (
            db.execute("select count(*) from messages where reply_to=?", (req,)).fetchone()[0] == 1
        )
    with pytest.raises(ValueError):
        run(f, "elm", "pass", **{**args, "id": "later"})
    with pytest.raises(ValueError):
        edit(f, "oak", "start")


def test_blocker_continuation_requires_current_receipt_and_producer(producer):
    p = producer
    st = lanes.load(p.db)
    msg = mail.publish(
        p.db,
        None,
        p.root,
        to="generation:review",
        kind="lane-request",
        body="bounded",
        message_id="question",
        _inside=True,
    )
    st["cursors"]["engine"].update(phase="blocked", request=msg["id"])
    lanes.save(p.db, st)
    p.close(p.prepare(120))
    p.db.execute("UPDATE messages SET status='acked' WHERE id='question'")
    with pytest.raises(store.StateConflict):
        p.prepare(300)
    assert p.calls == ["check", "send"]


def test_sidecar_cannot_join_pass(fleet):
    from dataclasses import replace

    f = fleet
    with store.connect(f.dep.directory, f.dep.id) as db, pytest.raises(store.StateConflict):
        lanes.review(db, replace(f.repo["fir"], partition="separate"), f.plan)
