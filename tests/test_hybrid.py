"""No operational endpoints. Exercise the trusted adapter with synthetic receipts."""

from types import SimpleNamespace

import pytest

from harness import hybrid, store, wake

ROOT = "dd589f76-4382-4ec1-b02e-b5b5a683830e"
CHILD = "f34cd150-d2d5-414d-ad02-14a66f1fb941"


def test_blocking_bounds_and_obligations():
    for expected, budget in [(1, 10000), (17000, 17000), (40000, 30000)]:
        initial = hybrid.plan(expected_ms=expected)
        assert initial == dict(action="start", yield_time_ms=budget, outer_ms=budget + 1000)
    assert hybrid.plan(running=True, remaining_ms=4800) == dict(
        action="collect", yield_time_ms=3800, outer_ms=4800, chars=""
    )
    assert hybrid.plan(interactive=True)["action"] == "return-control"
    assert hybrid.plan(remaining_ms=1000)["action"] == "return-control"
    assert hybrid.plan(running=True, collected=True)["action"] == "manual"
    for reason in ["enrolled", "scheduled"]:
        assert hybrid.plan(running=True, collected=True, remaining_ms=0, **{reason: True}) == {
            "action": "prepare"
        }
    with pytest.raises(ValueError):
        hybrid.plan(remaining_ms=-1)


def test_pin_overrides():
    spec = {
        "provider_build": {"entry_sha256": "a" * 64},
        "slots": {
            "reviewer": {"activation": "startup", "role": "custom", "count": 1, "effort": "high"}
        },
    }
    resolved = {
        "roles": {"custom": {"duties": ["wait-owner"]}},
        "defaults": {"wake": "single-parent"},
    }
    for policy, expected in [
        ("single-parent", False),
        ("manual", False),
        ("open", True),
        ("auto", True),
    ]:
        resolved["defaults"]["wake"] = policy
        pinned = spec.copy()
        assert hybrid.configure(pinned, resolved, guarded=False, delegated=False) == expected
        assert hybrid.default_mode(pinned) == "manual"
        assert pinned["slots"]["reviewer"]["effort"] == "high"
    assert hybrid.configure(spec, resolved, guarded=True, delegated=False)
    assert "wait_policy" not in spec
    assert not hybrid.configure(spec, resolved, guarded=False, delegated=True)
    resolved["defaults"]["wake"] = "manual"
    with pytest.raises(ValueError):
        hybrid.configure(spec, resolved, guarded=True, delegated=False)


def features(on):
    return {
        "data": [
            dict(name=k, enabled=v)
            for k, v in [
                (wake.FLAG, on),
                ("multi_agent_v2", True),
                ("multi_agent_v2_dynamic_tools", True),
            ]
        ]
    }


@pytest.mark.parametrize("policy", ["auto", "open", "manual"])
def test_feature_pages_preserve_scope_and_policy(policy):
    calls = []

    def rpc(method, args):
        assert method == "experimentalFeature/list"
        calls.append(args)
        if "cursor" not in args:
            return {"data": features(True)["data"][1:], "nextCursor": "rest"}
        return {"data": features(True)["data"][:1], "nextCursor": None}

    spec = {"wait_policy": policy, "slots": {"reviewer": {"activation": "startup"}}}
    t = SimpleNamespace(_request=rpc, executable_digest="build")
    assert wake.options(t, spec) == {wake.OVERRIDE: policy == "auto"}
    assert wake.flags(rpc, CHILD)[wake.FLAG] is True
    assert calls == [
        {"limit": 250},
        {"limit": 250, "cursor": "rest"},
        {"limit": 250, "threadId": CHILD},
        {"limit": 250, "threadId": CHILD, "cursor": "rest"},
    ]


@pytest.mark.parametrize(
    "fault",
    ["duplicate", "conflict", "loop", "endless", "cursor", "empty", "bad-page", "bad-flag", "lost"],
)
def test_no_partial_feature_evidence(fault):
    def rpc(method, args):
        if "cursor" not in args:
            return {**features(False), "nextCursor": "1"}
        if fault == "lost":
            raise OSError("disconnected")
        if fault == "bad-page":
            return {"data": None}
        if fault == "bad-flag":
            return {"data": [{"name": "other", "enabled": 1}]}
        if fault in ("duplicate", "conflict"):
            return {"data": [{"name": wake.FLAG, "enabled": fault == "conflict"}]}
        cursor = {"loop": "1", "cursor": 1, "empty": ""}.get(fault, str(int(args["cursor"]) + 1))
        assert int(args["cursor"]) < 20
        return {"data": [], "nextCursor": cursor}

    t = SimpleNamespace(_request=rpc, executable_digest="build")
    spec = {"wait_policy": "auto", "slots": {"reviewer": {"activation": "startup"}}}
    assert wake.options(t, spec) == {}
    with pytest.raises((store.StateConflict, OSError)):
        wake.flags(rpc, ROOT)


@pytest.mark.parametrize(
    "fault",
    [
        "proof",
        "unrelated",
        "stale",
        "scope",
        "unchecked",
        "more",
        "open",
        "missing",
        "inherited",
        "rotated",
        "manual",
        "paged-native",
        "paged-off",
        "missing-parent",
        "missing-child",
        "child-only",
        "unavailable-global",
    ],
)
def test_pinned_writer(fault):
    proc = SimpleNamespace(poll=lambda: None)

    def rpc(method, args):
        if method == "experimentalFeature/list":
            if fault == "missing":
                return {"data": []}
            thread = args.get("threadId")
            if fault == "unavailable-global" and not thread:
                return {"data": []}
            if (
                fault == "missing-parent"
                and thread == ROOT
                or fault == "missing-child"
                and thread == CHILD
            ):
                return {"data": features(False)["data"][1:]}
            if fault == "child-only":
                return features(thread == CHILD)
            if fault in ("open", "missing-parent", "missing-child", "unavailable-global"):
                return features(False)
            if fault.startswith("paged-"):
                if "cursor" not in args:
                    return {"data": features(True)["data"][1:], "nextCursor": "next"}
                return {"data": features(fault == "paged-native" and thread == ROOT)["data"][:1]}
            return features(thread in (ROOT, CHILD))
        if method == "thread/loaded/list":
            return {"data": [ROOT, CHILD] + (["peer"] if fault == "more" else [])}
        assert method == "thread/turns/list"
        return {
            "data": [
                dict(
                    id="return",
                    rootTurnId="spawn",
                    status="completed",
                    items=[dict(type="userMessage" if fault == "unrelated" else "agentMessage")],
                ),
                dict(
                    id="spawn",
                    status="completed",
                    items=[
                        dict(kind="completed", agentThreadId=CHILD, id="subagent-completed-boot")
                    ],
                ),
            ]
        }

    t = SimpleNamespace(
        connection_healthy=lambda: fault != "rotated",
        lifetime=object(),
        _scope={"modelProvider": None if fault == "scope" else "verified"},
        _server=proc,
        _tui=proc,
        _verify_process=lambda p: None,
        executable_digest="1" * 64,
        single_level=fault != "inherited",
        _request=rpc,
        wake_proof=None,
        wake_observed=lambda *args: fault != "unchecked",
    )
    spec = {
        "wait_policy": "manual" if fault == "manual" else "auto",
        "slots": {"reviewer": {"activation": "startup"}},
    }
    t.wake_options = wake.options(t, spec)
    if fault == "manual":
        assert t.wake_options == {wake.OVERRIDE: False}
        return
    box = SimpleNamespace(spec=spec, transport=t, thread=ROOT)
    route = wake.route(
        box,
        dict(child=CHILD, boot_turn="other" if fault == "stale" else "boot", spawn_turn="spawn"),
    )
    assert route == {
        "proof": "native",
        "open": "open",
        "paged-off": "open",
        "paged-native": "native",
    }.get(fault, "manual")


@pytest.mark.parametrize(
    "fault",
    [
        "ok",
        "rotation",
        "skew",
        "foreign",
        "busy",
        "missing",
        "owner",
        "gap",
        "lost-child",
        "epoch",
        "lost",
        "grace",
    ],
)
def test_shared_exact_parent_only(tmp_path, fault):
    loaded = {CHILD}
    calls = []
    identity = [6, 7, 8, "server", "other" if fault == "skew" else "server", 2]
    if fault == "grace":
        loaded.add(ROOT)

    def owners(actor):
        if fault == "owner" and actor == CHILD:
            return {7}
        return {6} if actor in loaded else set()

    def rpc(method, args):
        if method == "thread/loaded/list":
            return {"data": list(loaded)}
        if method == "thread/read":
            who = args["threadId"]
            state = "idle" if who in loaded else "notLoaded"
            if who == CHILD and fault == "busy":
                state = "active"
            return {
                "thread": dict(
                    id=who if fault != "missing" else None,
                    parentThreadId=(ROOT if fault != "foreign" else "peer")
                    if who == CHILD
                    else None,
                    cwd=str(tmp_path),
                    status=dict(type=state),
                )
            }
        if method == "thread/resume":
            calls.append(args)
            assert args == {"threadId": ROOT, "config": {wake.OVERRIDE: True}, "excludeTurns": True}
            if fault != "lost":
                loaded.add(ROOT)
            return {"thread": {"id": ROOT}}
        assert method == "experimentalFeature/list"
        return features(ROOT in loaded)

    def run():
        with wake.shared_resume(
            rpc,
            lambda: tuple(identity),
            owners,
            root=ROOT,
            child=CHILD,
            worktree=tmp_path,
            generation=1 if fault == "epoch" else 2,
            timeout=0,
        ) as attached:
            if fault == "rotation":
                identity[2] += 1
            if fault == "lost-child":
                loaded.discard(CHILD)
            if fault == "gap":
                loaded.discard(ROOT)
            attached()

    if fault == "ok":
        run()
    else:
        with pytest.raises(store.StateConflict):
            run()
    assert len(calls) == int(fault in {"ok", "rotation", "gap", "lost", "lost-child"})


@pytest.mark.parametrize(
    "fault", ["none", "retained", "lost", "rotated", "foreign", "mismatch", "operator"]
)
def test_receiving_subscription(tmp_path, monkeypatch, fault):
    import contextlib
    import stat

    from harness import managed_wait

    original = SimpleNamespace(thread=ROOT, lineage="line", epoch=4)
    endpoint = ["disconnected"]
    proc = SimpleNamespace(
        pid=6,
        poll=lambda: None,
        stdin=SimpleNamespace(closed=False),
        stdout=SimpleNamespace(closed=False),
    )
    socket = SimpleNamespace(st_mode=stat.S_IFSOCK, st_uid=wake.os.getuid(), st_dev=1, st_ino=12)
    path = SimpleNamespace(lstat=lambda: socket)
    verified, calls, started = [], [], []
    loaded = {CHILD} if fault == "retained" else set()

    def rpc(method, params):
        if method == "thread/loaded/list":
            return {"data": list(loaded)}
        if method == "thread/read":
            actor = params["threadId"]
            return {
                "thread": dict(
                    id=actor,
                    parentThreadId=ROOT if actor == CHILD else None,
                    cwd=str(tmp_path),
                    status={"type": "idle" if actor in loaded else "notLoaded"},
                )
            }
        if method == "experimentalFeature/list":
            return features(False)
        assert method == "thread/resume" and params["threadId"] == ROOT
        calls.append(params)
        loaded.add(ROOT)
        return {"thread": {"id": ROOT}}

    t = SimpleNamespace(
        _request=rpc,
        _verify_process=verified.append,
        _server=proc,
        _tui=None,
        env={"CODEX_HOME": str(tmp_path)},
        executable_digest="build",
    )
    box = SimpleNamespace(
        previous=original,
        transport=t,
        worktree=tmp_path,
        connect=contextlib.nullcontext,
        started=started.append,
    )
    monkeypatch.setattr(managed_wait, "_endpoint", lambda db, root: endpoint[0])
    monkeypatch.setattr(
        wake,
        "lock_owners",
        lambda home, actor: (
            {7} if actor == CHILD and fault == "foreign" else {6} if actor in loaded else set()
        ),
    )
    params = {"threadId": ROOT, "excludeTurns": True, "config": {wake.OVERRIDE: False}}

    def run():
        with contextlib.ExitStack() as stack:
            sub = wake.ReceivingSubscription(
                box, stack, path, "other" if fault == "mismatch" else "build"
            )
            reply = sub.restore(CHILD, params)
            loaded.add(CHILD)
            t._tui = SimpleNamespace(poll=lambda: None)
            if fault == "lost":
                loaded.remove(ROOT)
            if fault == "rotated":
                socket.st_ino += 1
            if fault == "operator":
                endpoint[0] = "changed"
            sub.started(reply)

    if fault in {"none", "retained"}:
        run()
        assert started and t._tui in verified and proc in verified
    else:
        with pytest.raises(store.StateConflict):
            run()
        assert not started
    assert len(calls) == int(fault not in {"foreign", "mismatch"})
