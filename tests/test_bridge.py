"""Real private ledgers and socket pairs. Simulated private launcher and native receipts."""

import itertools
import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from harness import bridge, cli, custody_gateway, family, mail, managed, peer_links, store
from harness.bridge import Binding, Bridge, Caller, Grant
from harness.bridge_gateway import Port, serve
from harness.custody import digest

SEATS = ("ash", "birch", "elm", "fir", "care")
PAIRS = list(itertools.permutations(SEATS, 2))


class Owner:
    def __init__(self, home, old):
        self.lock = threading.RLock()
        self.home = home
        self.roster = {}
        self.boxes = {}
        self.state = dict.fromkeys(SEATS, "idle")
        self.sent = []
        self.grants = {}
        self.outcome = "queued"
        self.turn = None
        self.now = int(time.time())
        for n in SEATS:
            path = home / n
            path.mkdir(mode=0o700)
            store.initialize(path, n)
            actor = store.new_id()
            endpoint = "managed-mail:/tmp/" + actor
            child = None if n == "care" else store.new_id()
            slot = dict(role="relay", model="fixture", effort="medium")
            spec = dict(
                role=n,
                family={"mode": "exceptional"},
                slots={"copilot": slot},
                managed_startup_roles={"copilot": "fixed"},
            )
            with store.connect(path, n) as db:
                spec["family"].update(alias=n, history=family.history(db, n))
                with store.transaction(db):
                    store.event(db, "family-policy", None, None, spec["family"])
                r = store.reserve_launch(
                    db,
                    n,
                    expected_epoch=0,
                    config_digest="fixture",
                    role_revision="one",
                    worktree=".",
                    spec=spec,
                )
                root = peer_links.Actor(r["lineage"], 1, actor, endpoint)
                store.launch_attempt(db, r)
                kids = (
                    [dict(**slot, parent=actor, child=child, ordinal=0, slot="copilot")]
                    if child
                    else []
                )
                store.commit_binding(
                    db, r, parent=actor, children=kids, endpoint=endpoint, policy={"fixture": True}
                )
            self.roster[n] = Binding(
                n,
                "legacy" if n in old else "managed",
                n,
                root.lineage,
                1,
                actor,
                "writer-" + n,
                "rights",
                child,
                n == "care",
            )
            self.boxes[n] = SimpleNamespace(
                deployment=SimpleNamespace(id=n, directory=path),
                connect=lambda p=path, k=n: store.connect(p, k),
                _peer_context=lambda r, a=root: (None, a),
                root=root,
                transport=SimpleNamespace(refresh_frozen=False),
                spec=spec,
            )
        self.bridge = Bridge.provision(home, self.roster.values())

    def boundary(self):
        return self.lock

    def observe(self, name):
        return self.roster[name], self.state[name]

    def grant(self, doc):
        g = self.grants.get(doc["id"])
        if not g:
            return None
        return Grant(*g, digest(doc))

    def submit(self, packet):
        self.sent.append(packet)
        if self.outcome == "crash":
            raise SystemExit(17)
        key = ("id", "thread", "generation", "ticket", "op")
        result = {k: packet[k] for k in key}
        if self.outcome == "mismatch":
            result["ticket"] = "other"
        return dict(**result, status="sent" if packet["op"] == "notify" else self.outcome)

    def consumed(self, *proof):
        return self.turn

    def participant(self, name):
        p = self.roster[name]
        return dict(
            parent=p.thread,
            child=p.communicator,
            task_path="/root/copilot",
            profile="fixed",
            permission_profile=":read-only",
            approval_policy="on-request",
            model="fixture",
            effort="medium",
        )

    def invoke(self, n, req, *, child=False):
        pin = self.roster[n]
        port = Port(Bridge(self.home), self, pin)
        if pin.protocol == "legacy":
            return port.legacy(Caller(pin, pin.communicator if child else pin.thread), req)
        box = self.boxes[n]
        box.bridge_port = port
        if child:
            box.job_returns = None
            out = managed.ManagedMailbox.child_tool(
                box,
                dict(
                    threadId=pin.communicator,
                    tool="harness_mail",
                    arguments=dict(
                        action="send", to="bridge:" + req["to"], id=req["id"], body=json.dumps(req)
                    ),
                ),
                self.participant(n),
            )
            if not out["success"]:
                raise store.StateConflict(out["contentItems"][0]["text"])
            return json.loads(out["contentItems"][0]["text"])
        return managed.ManagedMailbox.operate(
            box,
            box.root,
            dict(action="coordinate", body=json.dumps(dict(op="bridge", request=req))),
        )

    def message(self, src, to, key="one", **kw):
        req = dict(
            op="peer", id=key, to=to, kind="request", body="private fixture", expires=self.now + 500
        )
        req.update(kw)
        self.grants[key] = (key, "on-demand" if src == "care" else "assigned", self.now + 500)
        return req

    def send(self, src, req):
        def call(r):
            return self.invoke(src, r, child=src != "care")

        preview = call(req)
        return call(dict(req, confirm=preview["ticket"]))


@pytest.fixture
def owner(tmp_path):
    path = tmp_path / "private"
    path.mkdir(mode=0o700)
    return Owner(path, {"ash", "elm", "care"})


@pytest.mark.parametrize("src,to", PAIRS)
@pytest.mark.parametrize("legacy_sender", [True, False])
def test_both_readers(tmp_path, src, to, legacy_sender):
    path = tmp_path / "isolated"
    path.mkdir(mode=0o700)
    h = Owner(path, {src if legacy_sender else to})
    req = h.message(src, to)
    with pytest.raises(ValueError):
        h.invoke(src, req) if src != "care" else h.invoke(src, req, child=True)
    pin = h.roster[src]
    for actor in ("reviewer", "optional", "other", h.roster[to].thread):
        with pytest.raises(ValueError):
            h.bridge.request(h, Caller(pin, actor), req)
    for target in (src, "foreign", h.roster[to].communicator or "child"):
        with pytest.raises((ValueError, KeyError)):
            h.send(src, dict(req, to=target))
    for cls in ("lane-request", "delegated", "wake", "account", "input", "reply"):
        with pytest.raises(ValueError):
            h.send(src, dict(req, kind=cls))
    v = h.send(src, req)
    assert (
        v["state"] == "queued"
        and not v["acknowledged"]
        and len(h.sent) == 1
        and "body" not in h.sent[0]
    )
    assert h.invoke(to, dict(op="list")) == [v]
    with pytest.raises(ValueError):
        h.invoke(src, dict(op="pickup", id="one"))
    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(lambda _: h.invoke(to, dict(op="pickup", id="one")), range(2))
    assert a == b and a["message" if legacy_sender is False else "body"] == req["body"]
    with pytest.raises(ValueError):
        h.invoke(to, dict(op="ack", id="one", claim="wrong"))
    reply = h.message(to, src, "two", kind="reply", reply_to="one")
    with pytest.raises(ValueError):
        h.send(to, reply)
    assert h.invoke(to, dict(op="ack", id="one", claim=a["claim"]))["acknowledged"]
    assert h.send(to, reply)["reply_to"] == "one"
    assert h.invoke(src, dict(op="pickup", id="two"))["sender"] == to
    with pytest.raises(ValueError):
        h.send(to, h.message(to, src, "three", kind="reply", reply_to="one"))
    assert len(h.sent) == 2


@pytest.mark.parametrize("case", ["busy", "waiting", "denied", "crash", "mismatch", "idle"])
def test_one_effect(owner, case):
    h = owner
    req = h.message("ash", "birch")
    p = h.invoke("ash", req, child=True)
    assert not h.invoke("birch", dict(op="list")) and not h.sent
    req["confirm"] = p["ticket"]
    deferred = case in ("busy", "waiting")
    if deferred:
        h.state["birch"] = case
    elif case != "idle":
        h.outcome = case
    if case in ("crash", "mismatch"):
        with pytest.raises(SystemExit if case == "crash" else ValueError):
            h.invoke("ash", req, child=True)
    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(lambda _: h.invoke("ash", req, child=True), range(2))
    assert a == b and a["state"] == dict(
        idle="queued", denied="denied", crash="unknown", mismatch="unknown"
    ).get(case, "inbox")
    if case == "waiting":
        with pytest.raises(ValueError):
            h.invoke("birch", dict(op="pickup", id="one"))
    h.state["birch"] = "idle"
    x = h.invoke("birch", dict(op="pickup", id="one"))
    done = h.invoke("birch", dict(op="ack", id="one", claim=x["claim"]))
    assert done["state"] == a["state"] and done["acknowledged"]
    with pytest.raises(ValueError):
        h.invoke("ash", dict(req, to="fir"), child=True)
    alt = h.message("ash", "fir", "alt")
    h.grants["alt"] = h.grants["one"]
    with pytest.raises(ValueError):
        h.send("ash", alt)
    assert len(h.sent) == int(not deferred)


@pytest.mark.parametrize(
    "change",
    [
        "authority",
        "writer",
        "thread",
        "generation",
        "revoked",
        "expired",
        "protocol",
        "caller",
        "wrong-class",
    ],
)
def test_changed_between_preview_and_intent(owner, change, monkeypatch):
    h = owner
    req = h.message("ash", "birch")
    req["confirm"] = h.invoke("ash", req, child=True)["ticket"]
    if change == "revoked":
        h.grants.clear()
    elif change == "expired":
        monkeypatch.setattr(time, "time", lambda: req["expires"])
    elif change == "caller":
        h.state["ash"] = "waiting"
    elif change == "wrong-class":
        req["kind"] = "blocker"
    else:
        h.roster["birch"] = replace(
            h.roster["birch"], **{change: 2 if change == "generation" else "other"}
        )
    with pytest.raises(ValueError):
        h.invoke("ash", req, child=True)
    assert not h.sent


def test_grant_rechecked_at_pickup_and_reply(owner):
    h = owner
    req = h.message("ash", "birch")
    h.send("ash", req)
    old = h.grants.pop("one")
    with pytest.raises(ValueError):
        h.invoke("birch", dict(op="pickup", id="one"))
    h.grants["one"] = old
    x = h.invoke("birch", dict(op="pickup", id="one"))
    h.invoke("birch", dict(op="ack", id="one", claim=x["claim"]))
    h.grants.clear()
    with pytest.raises(ValueError):
        h.send("birch", h.message("birch", "ash", "two", kind="reply", reply_to="one"))
    assert len(h.sent) == 1


def test_interrupted_prepare(owner, monkeypatch):
    h = owner
    req = h.message("ash", "birch")
    ticket = h.invoke("ash", req, child=True)["ticket"]
    original = bridge._eligible
    calls = []

    def crash(*a, **kw):
        calls.append(1)
        if len(calls) == 2:
            raise SystemExit(17)
        return original(*a, **kw)

    with monkeypatch.context() as m:
        m.setattr(bridge, "_eligible", crash)
        with pytest.raises(SystemExit):
            h.invoke("ash", dict(req, confirm=ticket), child=True)
    assert not h.sent and not h.invoke("birch", dict(op="list"))
    assert h.invoke("ash", dict(op="status", id="one"))["state"] == "prepared"
    with pytest.raises(ValueError):
        h.invoke("ash", dict(req, confirm=ticket, body="changed"), child=True)
    assert h.invoke("ash", dict(req, confirm=ticket), child=True)["state"] == "queued"


def command(h, name, op, *args, operator=False):
    pin = h.roster[name]
    client, server = socket.socketpair()
    with client, server, ThreadPoolExecutor(1) as pool:
        ns = cli.parser().parse_args(["team", op, name, "--owner-fd", str(client.fileno()), *args])
        work = pool.submit(serve, server, Port(h.bridge, h, pin), Caller(pin, pin.thread, operator))
        try:
            return cli.dispatch(ns)["bridge"]
        finally:
            work.result(timeout=10)


@pytest.mark.parametrize("name", ["ash", "birch"])
def test_exact_resume(owner, name):
    h = owner
    p = h.roster[name]
    args = ["--id", "input1", "--expires", str(h.now + 500), "--m", "exact text"]
    h.grants["input1"] = ("input1", "resume", h.now + 500)
    with pytest.raises(ValueError):
        command(h, name, "resume", *args, operator=True)
    h.state[name] = "ready"
    ticket = command(h, name, "resume", *args, "--print", operator=True)["ticket"]
    assert not h.sent
    confirmed = args + ["--confirm", ticket]
    with pytest.raises(ValueError):
        command(h, name, "resume", *confirmed)
    assert command(h, name, "resume", *confirmed, operator=True)["state"] == "queued"
    assert not command(h, name, "resume", *confirmed, operator=True)["acknowledged"]
    assert len(h.sent) == 1 and h.sent[0]["thread"] == p.thread
    h.state[name] = "busy"
    with pytest.raises(ValueError):
        h.invoke(name, dict(op="pickup", id="input1"))
    h.turn = dict(
        id="input1",
        ticket=ticket,
        body_hash=store.fingerprint("exact text"),
        thread=p.thread,
        generation=p.generation,
        turn="original-turn",
    )
    clean = h.turn.copy()
    for key in ("id", "ticket", "body_hash", "thread", "generation"):
        h.turn = {**clean, key: "different"}
        with pytest.raises(ValueError):
            h.invoke(name, dict(op="pickup", id="input1"))
    h.turn = clean
    claim = h.invoke(name, dict(op="pickup", id="input1"))
    assert "body" not in claim and "message" not in claim
    h.turn = dict(clean, turn="another")
    with pytest.raises(ValueError):
        h.invoke(name, dict(op="ack", id="input1", claim=claim["claim"]))
    h.turn = clean
    assert h.invoke(name, dict(op="ack", id="input1", claim=claim["claim"]))["acknowledged"]
    assert len(h.sent) == 1


def test_notify_and_fallback(owner):
    h = owner
    for key in ("first", "second"):
        h.grants[key] = (key, "notify", h.now + 500)
        args = [
            "--id",
            key,
            "--expires",
            str(h.now + 500),
            "--kind",
            "progress",
            "--m",
            "stage complete",
        ]
        ticket = command(h, "ash", "notify", *args, "--print")["ticket"]
        if key == "first":
            assert command(h, "ash", "notify", *args, "--confirm", ticket)["state"] == "sent"
        else:
            with pytest.raises(ValueError):
                command(h, "ash", "notify", *args, "--confirm", ticket)
    assert not command(h, "ash", "peer", "--list")
    args = [
        "--id",
        "third",
        "--expires",
        str(h.now + 500),
        "--kind",
        "blocker",
        "--to",
        "birch",
        "--m",
        "scope",
    ]
    h.grants["third"] = ("third", "unattempted-fallback", h.now + 500)
    ticket = command(h, "ash", "peer", *args, "--print")["ticket"]
    assert command(h, "ash", "peer", *args, "--confirm", ticket)["state"] == "queued"
    assert len(h.sent) == 2


def test_expiring_local_mail(owner):
    h = owner
    box = h.boxes["birch"]
    with box.connect() as db:
        m = store.reserve_launch(
            db,
            "second",
            expected_epoch=0,
            config_digest="fixture",
            role_revision="one",
            worktree=".",
            spec=dict(role="second"),
        )
        store.launch_attempt(db, m)
        store.commit_binding(
            db, m, parent="second", children=[], endpoint="fixture", policy={"fixture": True}
        )
        mail.approve_roles(db, {"birch": ["second"]})
    args = dict(action="send", to="second", id="expires", expires=str(h.now + 100), body="bounded")
    sent = managed.ManagedMailbox.operate(box, box.root, args)
    assert sent["expires"] == h.now + 100
    with box.connect() as db:
        assert not mail.claim(db, mail.Root(m["lineage"], 1, "second"), "expires", now=h.now + 100)
    for bad in ("-1", "0", "2.5", "001", "9" * 16):
        with pytest.raises(ValueError):
            managed._arguments(dict(args, expires=bad))
    with pytest.raises(ValueError):
        managed._arguments(dict(args, to="link:other"))


def test_bridge_held_on_refresh_or_managed_bypass(owner):
    from harness import managed_refresh

    h = owner
    for name in ("birch", "fir"):
        box = h.boxes[name]
        pin = h.roster[name]
        box.bridge_port = Port(h.bridge, h, pin)
        with pytest.raises(store.UnresolvedEffect, match="bridge"):
            managed_refresh.inventory(box)
        with pytest.raises(ValueError, match="bridge"):
            managed.ManagedMailbox.operate(
                box, box.root, dict(action="send", id="once", body="other", to="link:foreign")
            )
        box.transport.refresh_frozen = True
        with pytest.raises(ValueError):
            h.invoke(name, dict(op="list"))
    assert not h.sent


def test_sidecar_and_changed_actor(owner):
    h = owner
    home = h.home / "other"
    home.mkdir(mode=0o700)
    alt = Owner(home, {"ash"})
    assert alt.invoke("care", dict(op="list")) == []
    box = alt.boxes["care"]
    with pytest.raises(ValueError, match="sidecar"):
        managed.ManagedMailbox.operate(
            box,
            box.root,
            dict(action="coordinate", body='{"op":"pass","id":"stop","decisions":{}}'),
        )
    req = h.message("birch", "ash")
    sender = h.boxes["birch"]
    sender.bridge_port = Port(h.bridge, h, h.roster["birch"])
    for changes in (
        dict(effort="high"),
        dict(parent="another"),
        dict(permission_profile=":workspace-write"),
        dict(child="reviewer"),
    ):
        with pytest.raises(ValueError):
            sender.bridge_port.managed(
                sender, sender.root, req, {**h.participant("birch"), **changes}
            )
    with sender.connect() as db:
        db.execute("UPDATE generations SET endpoint='managed-mail:disconnected'")
    with pytest.raises(ValueError):
        h.send("birch", req)
    assert not h.sent


def test_expiry_does_not_release_claim_or_allowance(owner, monkeypatch):
    h = owner
    req = h.message("ash", "fir")
    h.send("ash", req)
    claim = h.invoke("fir", dict(op="pickup", id="one"))
    monkeypatch.setattr(time, "time", lambda: req["expires"])
    assert not h.invoke("fir", dict(op="list"))
    with pytest.raises(ValueError):
        h.invoke("fir", dict(op="ack", id="one", claim=claim["claim"]))
    with pytest.raises(ValueError):
        h.invoke("fir", dict(op="pickup", id="one"))
    assert h.invoke("ash", dict(op="status", id="one")) == {
        k: v for k, v in claim.items() if k not in ("body", "claim", "actor")
    }
    assert len(h.sent) == 1


@pytest.fixture
def clock(owner, monkeypatch):
    clock = SimpleNamespace(now=owner.now + 1)
    monkeypatch.setattr(bridge, "time", SimpleNamespace(time=lambda: clock.now))
    return clock


def envelopes(h):
    with Bridge(h.home)._tx() as db:
        return {row["id"]: dict(row) for row in db.execute("SELECT * FROM envelopes")}


def queued_input(h, name, end):
    pin = h.roster[name]
    req = dict(op="resume", id="one", kind="input", to=name, body="fixture", expires=end)
    h.grants["one"] = ("one", "resume", end)
    h.state[name] = "ready"
    actor = Caller(pin, pin.thread, True)
    ticket = h.bridge.request(h, actor, req)["ticket"]
    h.bridge.request(h, actor, dict(req, confirm=ticket))
    h.state[name] = "busy"
    h.turn = dict(
        id="one",
        ticket=ticket,
        body_hash=store.fingerprint(req["body"]),
        thread=pin.thread,
        generation=pin.generation,
        turn="input-turn",
    )
    return req


def encoded_pickup(h, name):
    pin = h.roster[name]
    port = Port(h.bridge, h, pin)
    read = dict(op="pickup", id="one")
    if pin.protocol == "legacy":
        client, server = socket.socketpair()
        with client, server:
            custody_gateway._send(client, dict(name=name, request=read))
            serve(server, port, Caller(pin, pin.thread))
            return custody_gateway._receive(client)
    box = object.__new__(managed.ManagedMailbox)
    vars(box).update(vars(h.boxes[name]))
    box.lock = h.lock
    box.job_returns = None
    box.bridge_port = port
    box.transport.admitted_turn = lambda *_: True
    return box.tool(
        dict(
            threadId=pin.thread,
            turnId="turn",
            tool=managed.TOOL,
            arguments=dict(action="coordinate", body=json.dumps(dict(op="bridge", request=read))),
        )
    )


@pytest.mark.parametrize("name", ["ash", "birch"])
@pytest.mark.parametrize("recover", [False, True])
@pytest.mark.parametrize("delay", [0, 1, 2, -1])
@pytest.mark.parametrize("queued", [False, True])
def test_final_encoder_deadline(owner, clock, monkeypatch, name, recover, delay, queued):
    h = owner
    end = h.now + 500
    if queued:
        req = queued_input(h, name, end)
    else:
        sender = "birch" if name == "ash" else "ash"
        h.state[name] = "busy"
        req = h.message(sender, name)
        assert h.send(sender, req)["state"] == "inbox"
        h.state[name] = "idle"
    if recover:
        h.invoke(name, dict(op="pickup", id="one"))
    before = envelopes(h)["one"]
    clock.now = end - 1
    encoded = []
    legacy = h.roster[name].protocol == "legacy"
    module, attr = (json, "dumps") if legacy else (store, "encoded")
    original = getattr(module, attr)

    def slow(value, *args, **kwargs):
        data = original(value, *args, **kwargs)
        result = value.get("result") if legacy and isinstance(value, dict) else value
        if isinstance(result, dict) and "claim" in result:
            encoded.append(result["claim"])
            clock.now += delay
        return data

    with monkeypatch.context() as patch:
        patch.setattr(module, attr, slow)
        answer = encoded_pickup(h, name)
    after = envelopes(h)["one"]
    assert encoded == [after["claim"]] and after["claim"] and not after["acked"]
    if recover:
        assert before == after
    assert len(h.sent) == int(queued)
    assert answer.get("success", "result" in answer) == (delay == 0)
    assert (after["claim"] in json.dumps(answer)) == (delay == 0)
    if not queued:
        assert (req["body"] in json.dumps(answer)) == (delay == 0)


def test_partial_bridge_frame_never_retried(owner, monkeypatch):
    h = owner
    h.send("birch", h.message("birch", "ash"))
    writes = []
    original = socket.socket.sendall

    def partial(sock, data):
        if b'"result"' in data or writes:
            writes.append(data)
            original(sock, data[:4])
            raise BrokenPipeError
        original(sock, data)

    monkeypatch.setattr(socket.socket, "sendall", partial)
    with pytest.raises(BrokenPipeError):
        encoded_pickup(h, "ash")
    row = envelopes(h)["one"]
    assert row["claim"] and not row["acked"] and len(writes) == len(h.sent) == 1


@pytest.mark.parametrize("name", ["ash", "birch"])
@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("operation", ["pickup", "recover", "ack"])
@pytest.mark.parametrize("delay", [0, 1, 2, -1])
def test_reader_clock(owner, clock, monkeypatch, name, queued, operation, delay):
    """Only the time at return from the last owner proof differs."""
    h = owner
    end = h.now + 500
    if queued:
        req = queued_input(h, name, end)
    else:
        sender = "birch" if name == "ash" else "ash"
        req = h.message(sender, name)
        h.send(sender, req)
    read = dict(op="pickup", id="one")
    if operation != "pickup":
        claim = h.invoke(name, read)
        if operation == "ack":
            read = dict(op="ack", id="one", claim=claim["claim"])
    before = envelopes(h)
    proof = h.consumed if queued else h.grant

    def slow(*args):
        result = proof(*args)
        clock.now += delay
        return result

    monkeypatch.setattr(h, "consumed" if queued else "grant", slow)
    clock.now = end - 1
    if delay:
        with pytest.raises(ValueError):
            h.invoke(name, read)
        assert envelopes(h) == before
        status = h.invoke(name, dict(op="status", id="one"))
        assert status["claimed"] == (operation != "pickup") and not status["acknowledged"]
        assert not {"body", "message", "claim"} & status.keys()
    else:
        result = h.invoke(name, read)
        if operation == "ack":
            assert result["acknowledged"] and envelopes(h)["one"]["acked"] == end - 1
        elif operation == "recover":
            assert result == claim and envelopes(h) == before
        else:
            assert result["claim"]
            if queued:
                assert not {"body", "message"} & result.keys()
                assert envelopes(h)["one"]["consumed_turn"] == "input-turn"
            else:
                assert result["message" if name == "ash" else "body"] == req["body"]
    assert len(h.sent) == 1 and clock.now == end - 1 + delay


@pytest.mark.parametrize("src,to", [("ash", "birch"), ("birch", "ash")])
@pytest.mark.parametrize("stage", ["preview", "prepare", "intent", "submit", "reply-read"])
@pytest.mark.parametrize("delay", [0, 1, -1])
def test_reply_clock(owner, clock, monkeypatch, src, to, stage, delay):
    h = owner
    h.send(src, h.message(src, to))
    claim = h.invoke(to, dict(op="pickup", id="one"))
    h.invoke(to, dict(op="ack", id="one", claim=claim["claim"]))
    # The reply has the tighter cutoff, including while checking its ancestor.
    reply = h.message(to, src, "two", kind="reply", reply_to="one", expires=h.now + 100)
    if stage != "preview":
        reply["confirm"] = h.invoke(to, reply, child=True)["ticket"]
    if stage == "reply-read":
        h.invoke(to, reply, child=True)
    before = envelopes(h)
    original = h.grant
    submit = h.submit
    ancestors = []

    def lookup(doc):
        result = original(doc)
        if doc["id"] == "one":
            ancestors.append(doc["id"])
            if stage != "submit" and len(ancestors) == (2 if stage == "intent" else 1):
                clock.now += delay
        return result

    def send(packet):
        result = submit(packet)
        clock.now += delay
        return result

    monkeypatch.setattr(h, "grant", lookup)
    if stage == "submit":
        monkeypatch.setattr(h, "submit", send)
    clock.now = reply["expires"] - 1

    def act():
        if stage == "reply-read":
            return h.invoke(src, dict(op="pickup", id="two"))
        return h.invoke(to, reply, child=True)

    if not delay:
        result = act()
        if stage == "preview":
            assert result["ticket"] and envelopes(h) == before
        elif stage == "reply-read":
            assert result["reply_to"] == "one" and result["claim"]
        else:
            assert result["state"] == "queued"
    else:
        with pytest.raises(ValueError):
            act()
        if stage in ("intent", "submit"):
            status = h.invoke(to, dict(op="status", id="two"))
            assert status["state"] == ("prepared" if stage == "intent" else "unknown")
            if stage == "submit":
                assert act() == status
        else:
            assert envelopes(h) == before
        assert len(h.sent) == (2 if stage in ("reply-read", "submit") else 1)
    assert ancestors and clock.now == reply["expires"] - 1 + delay
    assert envelopes(h)["one"] == before["one"]


def test_recorded_clock_floors(owner, clock):
    h = owner
    h.send("ash", h.message("ash", "birch"))
    read = dict(op="pickup", id="one")
    clock.now += 20.5
    claim = h.invoke("birch", read)
    before = envelopes(h)
    ack = dict(op="ack", id="one", claim=claim["claim"])
    clock.now -= 0.25
    for req in (read, ack):
        with pytest.raises(ValueError):
            h.invoke("birch", req)
    assert envelopes(h) == before
    clock.now += 10
    h.invoke("birch", ack)
    before = envelopes(h)
    clock.now -= 0.25
    with pytest.raises(ValueError):
        h.send("birch", h.message("birch", "ash", "two", kind="reply", reply_to="one"))
    assert envelopes(h) == before and len(h.sent) == 1


@pytest.mark.parametrize("name", ["ash", "birch"])
def test_expiry_at_release_preserves_committed_claim(owner, clock, monkeypatch, name):
    h = owner
    sender = "birch" if name == "ash" else "ash"
    req = h.message(sender, name)
    h.send(sender, req)

    @contextmanager
    def boundary():
        with h.lock:
            yield
            clock.now = req["expires"]

    with monkeypatch.context() as m:
        m.setattr(h, "boundary", boundary)
        with pytest.raises(ValueError):
            h.invoke(name, dict(op="pickup", id="one"))
    assert h.invoke(name, dict(op="status", id="one"))["claimed"]
    assert len(h.sent) == 1


def test_old_ledger_receipts_only(owner):
    h = owner
    status = h.send("ash", h.message("ash", "birch"))
    with h.bridge._tx(True) as db:
        db.execute("PRAGMA user_version=1")
    before = envelopes(h)
    assert h.invoke("birch", dict(op="status", id="one")) == status
    with pytest.raises(ValueError):
        h.invoke("birch", dict(op="pickup", id="one"))
    with pytest.raises(ValueError):
        h.send("ash", h.message("ash", "birch", "two"))
    assert envelopes(h) == before and len(h.sent) == 1


@pytest.mark.parametrize("name", ["ash", "birch"])
def test_expiry_after_intent_before_dispatch(owner, clock, monkeypatch, name):
    h = owner
    req = h.message(name, "elm")
    req["confirm"] = h.invoke(name, req, child=True)["ticket"]
    transaction = Bridge._tx

    @contextmanager
    def delayed_close(self, *args):
        with transaction(self, *args) as db:
            yield db
            reserved = db.execute("SELECT count(intent) FROM envelopes").fetchone()[0]
        if reserved:
            clock.now = req["expires"]

    with monkeypatch.context() as m:
        m.setattr(Bridge, "_tx", delayed_close)
        with pytest.raises(ValueError):
            h.invoke(name, req, child=True)
    status = h.invoke(name, dict(op="status", id="one"))
    assert status["state"] == "unknown"
    assert h.invoke(name, req, child=True) == status
    assert not h.sent
