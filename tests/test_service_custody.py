"""Offline role and service observations with private SQLite and simulated destinations."""

import json
from types import SimpleNamespace

import pytest
import test_jobs

from harness import continuity, jobs, lanes, peer_links, service_scope, services, store

team = test_jobs.team
digest = lanes.digest
ENDPOINT = "managed-mail:original"


def write(path, obj):
    path.write_text(json.dumps(obj))
    path.chmod(0o600)


class Trial:
    def __init__(self, team, monkeypatch):
        self.connect = team.connect
        self.path = team.directory
        self.clock = 10000
        self.address = [1, 2, 3]
        self.calls = []
        self.mode = "ok"
        self.origin = dict(
            ledger="primary",
            aliases=["engine", "original"],
            recipient=digest("recipient"),
            prior=[],
        )
        self.sel(team.root)
        monkeypatch.setattr(services, "time", SimpleNamespace(time=lambda: self.clock))
        monkeypatch.setattr(services, "_socket", self.socket)
        monkeypatch.setattr(services, "_invoke", self.invoke)

    def sel(self, root):
        with self.connect() as db:
            db.execute(
                "UPDATE generations SET endpoint=?,policy=? WHERE lineage=? AND epoch=?",
                (
                    ENDPOINT,
                    store.encoded(dict(actor_mode="managed-root-mail", approval="on-request")),
                    root.lineage,
                    root.epoch,
                ),
            )
            self.actor = peer_links.Actor(root.lineage, root.epoch, root.thread, ENDPOINT)
            self.pin = lanes._pin(db, "engine")

    def socket(self, path):
        if self.address is None:
            raise FileNotFoundError
        return list(self.address)

    def invoke(self, g, args, check):
        check()
        self.calls.append(args["id"])
        if self.mode == "lost":
            raise TimeoutError
        if self.mode == "rotate":
            self.address[2] += 1
        if self.mode == "late":
            self.clock = g["expiry"]
        if self.mode == "reverse":
            self.clock -= 1
        if self.mode == "bad":
            return {"accepted": "other"}
        return {"accepted": args["id"]}

    def admin(self, action, **params):
        with self.connect() as db:
            return services.operator(db, SimpleNamespace(action="service-" + action, **params))[
                "coordination"
            ]

    def prepare(self, key, category="completion", work="task", *, expiry=20000, kind="notify"):
        name = "engine"
        args = dict(op="service", id=key, kind=kind)
        if kind == "notify":
            args.update(text="generic test notice", category=service_scope.category(category))
        destination = dict(kind=kind, socket="fixture")
        rights = dict(
            sandbox=digest("sandbox"),
            network=digest("net"),
            protected=digest("exclusions"),
            environment=digest("clean"),
            sockets=digest(self.address),
            approval="on-request",
            reviewer="auto_review",
            local_binding=False,
            targets={"permitted": digest([destination, self.address])},
        )
        self.readback = self.path / (key + ".loaded")
        self.loaded = dict(
            deployment=test_jobs.DEPLOYMENT,
            owner=digest(self.pin),
            rights=rights,
            origin=digest(self.origin),
            expiry=expiry,
        )
        write(self.readback, self.loaded)
        scope = dict(
            origin=self.origin,
            rights=rights,
            loaded=str(self.readback),
            capability="permitted",
            allowance=key,
            request=digest(args),
            work=work,
        )
        self.grant = dict(**destination, seat=name, expiry=expiry, custody=scope)
        if kind == "notify":
            args["category"] = category
        self.args = args

    def approve(self):
        file = self.path / "grant"
        write(file, self.grant)
        self.args["grant"] = self.admin("grant", file=file)["scopes"][-1]["grant"]
        return self.args.copy()

    def send(self, **change):
        with self.connect() as db:
            return services.operate(db, self.actor, dict(self.args, **change))

    def events(self):
        with self.connect() as db:
            return services.history(db, self.pin)


@pytest.fixture
def trial(team, monkeypatch):
    return Trial(team, monkeypatch)


def test_alias_and_generation(trial):
    t = trial
    t.prepare("one", "complete")
    t.approve()
    assert t.send(alias="original")["state"] == "accepted"
    with t.connect() as db, store.transaction(db):
        snapshot = continuity.inventory(db, t.actor.lineage)["service_ledger"]
        root = test_jobs.successor(db, t.actor)
        db.execute(
            "INSERT INTO launch_intents VALUES(?,?,?,?,'adopted')",
            (store.new_id(), root.lineage, root.epoch, "fixture"),
        )
    t.sel(root)
    with pytest.raises(store.StateConflict):
        t.send()
    t.prepare("two", "completion")
    t.approve()
    with pytest.raises(store.StateConflict, match="spent"):
        t.send(alias="engine")
    t.prepare("three", "decision")
    t.approve()
    assert t.send()["state"] == "accepted"
    assert t.calls == ["one", "three"]
    assert snapshot["spent"] == 1
    with t.connect() as db:
        assert service_scope.inventory(db, root.lineage)["spent"] == 2
        assert len(services.history(db, t.pin)) == 1
        assert "generic test notice" not in str(
            [tuple(r) for r in db.execute("SELECT request,receipt FROM service_events")]
        )


@pytest.mark.parametrize("mode", ["lost", "rotate", "late", "reverse", "bad"])
def test_unknown_is_spent_even_on_reconnect(trial, mode):
    t = trial
    t.prepare("first")
    t.approve()
    t.mode = mode
    with pytest.raises(store.UnresolvedEffect):
        t.send()
    t.clock = 21000
    t.mode = "ok"
    t.prepare("replacement", "complete", expiry=22000)
    t.approve()
    with pytest.raises(store.StateConflict, match="spent"):
        t.send()
    with pytest.raises(store.StateConflict):
        t.admin("ack", event="first")
    assert t.events()[0]["state"] == "unknown" and t.calls == ["first"]


@pytest.mark.parametrize(
    "field",
    [
        "sandbox",
        "network",
        "protected",
        "environment",
        "sockets",
        "approval",
        "reviewer",
        "local_binding",
        "targets",
        "owner",
        "expiry",
        "origin",
        "deployment",
    ],
)
def test_recheck_loaded_policy_before_spending(trial, field):
    t = trial
    t.prepare("one")
    t.approve()
    if field in t.loaded:
        t.loaded[field] = "changed"
    else:
        t.loaded["rights"][field] = 1 if field == "local_binding" else "changed"
    write(t.readback, t.loaded)
    with pytest.raises(store.StateConflict):
        t.send()
    assert t.calls == t.events() == []


@pytest.mark.parametrize(
    "case",
    [
        "alias",
        "scope",
        "seat",
        "old",
        "claim",
        "authority",
        "host",
        "wrong-target",
        "expired",
        "revoked",
        "rotation",
        "missing",
        "content",
        "unknown",
        "rename",
    ],
)
def test_no_new_authority(trial, case):
    t = trial
    t.prepare("first")
    t.approve()
    change = {}
    if case == "alias":
        change["alias"] = "other"
    if case == "rotation":
        t.address[1] += 1
    if case == "missing":
        t.address = None
    if case == "expired":
        t.clock = 20000
    if case == "revoked":
        t.admin("revoke", grant=t.args["grant"])
    if case == "content":
        change["text"] = "changed"
    if case == "rename":
        change["id"] = "other"
    if case == "unknown":
        t.readback.unlink()
    with pytest.raises(store.StateConflict):
        if case in ("scope", "seat", "old", "claim", "authority", "host", "wrong-target"):
            t.prepare("next")
            scope = t.grant["custody"]
            if case == "scope":
                del t.grant["custody"]
            if case == "seat":
                t.grant["seat"] = "other"
            if case == "old":
                scope["origin"]["ledger"] = "other"
                t.loaded["origin"] = digest(t.origin)
            if case == "claim":
                scope["allowance"] = "first"
            if case == "authority":
                scope["rights"]["approval"] = "never"
            if case == "host":
                scope["capability"] = "other"
            if case == "wrong-target":
                t.grant["socket"] = "other"
            write(t.readback, t.loaded)
            t.approve()
        else:
            t.send(**change)
    assert t.calls == t.events() == []


def test_predecessor_quiet_and_unknowns(trial):
    t = trial
    t.origin["prior"] = [
        dict(id="before", work="earlier", category="progress", created=9999.5, state="unknown"),
        dict(id="done", work="finished", category="complete", created=9999, state="accepted"),
    ]
    t.prepare("next", "progress")
    t.approve()
    t.clock = 10899
    with pytest.raises(store.StateConflict, match="cooldown"):
        t.send()
    t.clock = 10899.5
    t.mode = "lost"
    with pytest.raises(store.UnresolvedEffect):
        t.send()
    t.prepare("after", "progress", "later")
    t.approve()
    t.clock += 899
    with pytest.raises(store.StateConflict, match="cooldown"):
        t.send()
    t.prepare("same", "completion", "finished")
    t.approve()
    with pytest.raises(store.StateConflict, match="spent"):
        t.send()
    t.prepare("before", "decision", "separate")
    t.approve()
    with pytest.raises(store.StateConflict, match="spent"):
        t.send()
    assert t.calls == ["next"]
    assert len(t.events()) == 1


def test_status_does_not_repeat_command(trial):
    t = trial
    t.prepare("check", kind="status")
    t.approve()
    t.mode = "lost"
    with pytest.raises(store.UnresolvedEffect):
        t.send()
    t.prepare("another", kind="status")
    t.approve()
    with pytest.raises(store.StateConflict, match="spent"):
        t.send()
    assert t.calls == ["check"]


def test_original_handle_and_grant(team):
    with team.connect() as db:
        jobs.register_session(db, team.root, "first", 42)
        with pytest.raises(store.StateConflict):
            jobs.record_session_result(db, team.root, "first", 43, exit_code=0)
        jobs.record_session_result(db, team.root, "first", 42, exit_code=0)
        with pytest.raises(store.StateConflict):
            jobs.register_session(db, team.root, "second", 42)
    controller = test_jobs.FixtureController(team)
    controller.fail_cancel = True
    test_jobs.start(team, controller)
    assert (
        jobs.cancel(team.connect, team.root, "job-1", controller=controller)["state"] == "unknown"
    )
    with pytest.raises(store.UnresolvedEffect):
        jobs.cancel(team.connect, team.root, "job-1", controller=controller)
    with team.connect() as db:
        row = jobs._find(db, "job-1")
        assert json.loads(row["limits"]) == {"seconds": 30} and row["owner"] == team.root.thread
        assert jobs._find(db, "first")["session_handle"] == "42"
    assert [call[0] for call in controller.calls] == ["start", "cancel"]


@pytest.mark.parametrize(
    "fault", ["ok", "short", "duplicate", "wrong", "lost", "expired", "rotated", "late"]
)
def test_wire(trial, monkeypatch, fault):
    import socket

    t = trial
    t.prepare("event", "complete")
    t.approve()
    left, right = socket.socketpair()

    class Channel:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            left.close()

        def settimeout(self, n):
            left.settimeout(n)

        def connect(self, address):
            assert address == "fixture"
            if fault == "expired":
                t.clock = 20000
            if fault == "rotated":
                t.address[2] += 1

        def sendall(self, data):
            left.sendall(data)
            assert json.loads(right.recv(2048)) == dict(
                op="service",
                id="event",
                kind="notify",
                category="completion",
                text="generic test notice",
            )
            t.calls.append("event")
            if fault == "late":
                t.clock = 20000
            line = {
                "short": b'{"accepted":"event"}',
                "duplicate": b'{"accepted":"bad","accepted":"event"}\n',
                "wrong": b'{"accepted":"other"}\n',
                "lost": b"",
            }.get(fault, b'{"accepted":"event"}\n')
            if line:
                right.sendall(line)
            right.shutdown(socket.SHUT_WR)

        def makefile(self, mode):
            return left.makefile(mode)

    monkeypatch.setattr(
        services, "socket", SimpleNamespace(socket=lambda *_: Channel(), AF_UNIX=socket.AF_UNIX)
    )
    monkeypatch.setattr(services, "_invoke", ORIGINAL_INVOKE)
    with left, right:
        if fault == "ok":
            assert t.send(alias="original")["state"] == "accepted"
        else:
            with pytest.raises(store.UnresolvedEffect):
                t.send(alias="original")
            assert t.events()[0]["state"] == "unknown"
        with pytest.raises(store.StateConflict):
            t.send()
        assert len(t.calls) == int(fault not in ("expired", "rotated"))


ORIGINAL_INVOKE = services._invoke


def test_mixed_grant_protocol(trial):
    import sqlite3

    t = trial
    t.prepare("one")
    t.approve()
    with t.connect() as db:
        raw = db.execute("SELECT body FROM service_grants").fetchone()[0]
        doc = json.loads(raw)
        with pytest.raises(store.StateConflict):
            services._target({k: v for k, v in doc["grant"].items() if k != "protocol"})
        del doc["grant"]["protocol"]
        del doc["grant"]["custody"]
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO service_grants(id,body) VALUES(?,?)", (digest(doc), store.encoded(doc))
            )
        assert len(services.history(db)) == 0


def test_lost_event_beyond_visible_page(trial):
    t = trial
    t.origin["prior"] = [
        dict(id="before", work="task", category="complete", created=9999, state="unknown")
    ] + [
        dict(
            id=f"other-{i}", work=f"other-{i}", category="decision", created=9999, state="accepted"
        )
        for i in range(101)
    ]
    t.prepare("later")
    t.approve()
    with pytest.raises(store.StateConflict, match="spent"):
        t.send()
    with t.connect() as db:
        summary = service_scope.inventory(db, t.actor.lineage)
        assert summary["spent"] == 102 and summary["prior_unknown"] == 1
    assert t.calls == []


@pytest.mark.parametrize("fault", ["ok", "float", "short", "changed", "lost", "late"])
def test_controller_frame(monkeypatch, fault):
    import hashlib
    import hmac
    import io

    from harness import process_lease

    clock = [123]
    key = b"x" * 32
    process = dict(pid=123, started="start", boot_id="boot")
    grant = dict(
        controller="owner",
        job="job",
        process=process,
        epoch=1,
        checkpoint="a" * 64,
        endpoint="fixture",
        expiry=200,
    )
    ctl = process_lease.Controller(dict(scope=grant, node=[1, 2, 3]))
    monkeypatch.setattr(process_lease, "time", SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(process_lease, "_channel", lambda g: (key, [1, 2, 3]))
    calls = []

    class Channel:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def connect(self, path):
            assert path == "fixture"

        def settimeout(self, n):
            pass

        def sendall(self, data):
            self.req = json.loads(data)["request"]
            calls.append(self.req["operation"])

        def makefile(self, mode):
            response = dict(
                epoch=1,
                process=process.copy(),
                checkpoint=grant["checkpoint"],
                state="running",
                exit_code=None,
                receipt="b" * 64,
            )
            if fault == "float":
                response["process"]["pid"] = 123.0
            if fault == "changed":
                response["process"]["boot_id"] = "other"
            if fault == "lost":
                raise TimeoutError
            if fault == "late":
                clock[0] = 200
            material = store.encoded(["response", [self.req, response]]).encode()
            mac = hmac.new(key, material, hashlib.sha256).hexdigest()
            return io.BytesIO(
                store.encoded(dict(response=response, mac=mac)).encode()
                + (b"" if fault == "short" else b"\n")
            )

    monkeypatch.setattr(
        process_lease,
        "socket",
        SimpleNamespace(socket=lambda *_: Channel(), AF_UNIX=1, SOCK_STREAM=1),
    )
    if fault == "ok":
        assert ctl.inspect("job", expected_epoch=1).process.pid == 123
    else:
        with pytest.raises(store.UnresolvedEffect):
            ctl.inspect("job", expected_epoch=1)
    assert calls == ["inspect"]


def test_service_alone_for_attached_sidecar(trial):
    from harness import bridge, bridge_gateway, managed

    t = trial
    t.prepare("final", "complete")
    t.approve()
    a = t.actor
    pin = bridge.Binding(
        "engine",
        "managed",
        test_jobs.DEPLOYMENT,
        a.lineage,
        a.epoch,
        a.thread,
        "writer",
        "scope",
        sidecar=True,
    )
    from contextlib import nullcontext

    port = bridge_gateway.Port(None, SimpleNamespace(boundary=nullcontext), pin)
    box = SimpleNamespace(
        bridge_port=port,
        connect=t.connect,
        transport=SimpleNamespace(),
        deployment=SimpleNamespace(id=test_jobs.DEPLOYMENT),
        _peer_context=lambda r: (None, a),
    )
    with pytest.raises(store.StateConflict, match="enrolled service"):
        port.managed(box, a, dict(op="notify"))
    with pytest.raises(store.StateConflict, match="sidecars"):
        managed.ManagedMailbox.operate(box, a, dict(action="coordinate", body='{"op":"pass"}'))
    args = dict(action="coordinate", body=json.dumps(t.args))
    assert managed.ManagedMailbox.operate(box, a, args)["state"] == "accepted"
    with pytest.raises(store.StateConflict):
        managed.ManagedMailbox.operate(box, a, args)
    assert t.calls == ["final"]


def test_service_waits_for_process(trial):
    t = trial
    t.prepare("progress", "progress")
    t.approve()
    with t.connect() as db:
        jobs.register_session(db, t.actor, "job", 52)
    with pytest.raises(store.StateConflict):
        t.send()
    with t.connect() as db:
        jobs.record_session_result(db, t.actor, "job", 52, exit_code=0)
    assert not t.events()
    assert t.send()["state"] == "accepted"


@pytest.mark.parametrize("old", [True, False])
def test_bridge_spent_allowance_on_alias(tmp_path, old):
    import test_bridge

    home = tmp_path / "private"
    home.mkdir(mode=0o700)
    h = test_bridge.Owner(home, {"ash"} if old else set())
    h.grants["done"] = h.grants["alias"] = ("same-work", "notify", h.now + 500)
    message = dict(
        op="notify", to="ash", kind="complete", body="ready", id="done", expires=h.now + 300
    )
    preview = h.invoke("ash", message)
    assert preview["kind"] == "completion"
    assert h.invoke("ash", dict(message, confirm=preview["ticket"]))["state"] == "sent"
    again = dict(message, id="alias", kind="completion")
    ticket = h.invoke("ash", again)["ticket"]
    with pytest.raises(ValueError):
        h.invoke("ash", dict(again, confirm=ticket))
    assert len(h.sent) == 1
