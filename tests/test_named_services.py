import time

import pytest
import test_named
from test_migration import bind, save, setup, split
from test_peer_mail import connect

from harness import lanes, named, services, store

env = test_named.env


def register(env, tmp_path, independent):
    p = setup(env, tmp_path)
    if independent:
        split(env, p)
    env(p, "team", "name", "grove", "--seat", "review")
    teams = {}
    for name, seat in (("main", "engine"), ("grove", "review")):
        repo, _ = named.resolve(name)
        teams[name] = (repo, connect((repo, *bind(repo, seat))))
    return p, teams


@pytest.mark.parametrize("independent", [True, False])
def test_named_services(env, tmp_path, monkeypatch, independent):
    p, teams = register(env, tmp_path, independent)
    spec = tmp_path / "service.json"
    expiry = int(time.time()) + 300
    calls = []
    monkeypatch.setattr(services, "_socket", lambda path: [1, 2, 3])
    invoke = services._invoke

    def submit(g, args, check):
        check()
        calls.append(args["id"])
        if g["kind"] == "notify":
            return dict(accepted=args["id"])
        return invoke(g, args, check)

    monkeypatch.setattr(services, "_invoke", submit)

    def command(name, action="status", *args, code=0):
        result = env(tmp_path, "lanes", "--team", name, "service-" + action, *args, code=code)
        if not code:
            return result["coordination"]

    main, side = command("main"), command("grove")
    assert (main["deployment"] != side["deployment"]) == independent
    assert side["generation"] == named.resolve("grove")[1]["generation"]
    assert side["seat"] == "review" and not side["scopes"]
    assert env(p, "lineage", "history", "review")["history"][-1]["lineage"] == side["generation"][0]
    env(p, "inbox", "list", "review")
    env(p, "jobs", "review")
    env(p, "peers", "--from", "review")
    env(p, "usage", "--seat", "review")
    env(p, "lanes", "--team", "grove", "status", code=2)
    env(p, "lanes", "--team", "grove", "batch-status", code=2)
    save(spec, dict(kind="notify", seat="engine", expiry=expiry, socket="test"))
    command("grove", "grant", str(spec), code=3)
    assert command("grove") == side
    primary = env(p, "lanes", "service-grant", str(spec))["coordination"]["scopes"][0]["grant"]
    assert command("main")["scopes"][0]["grant"] == primary
    save(spec, dict(kind="notify", seat="review", expiry=expiry, socket="test"))
    if independent:
        env(p, "lanes", "service-grant", str(spec), code=3)
    grant = command("GROVE", "grant", str(spec))["scopes"][0]["grant"]
    assert len(command("grove", "grant", str(spec))["scopes"]) == 1
    event = dict(
        op="service", id="first", grant=grant, kind="notify", category="decision", text="ready"
    )
    with pytest.raises(store.StateConflict):
        lanes.operate(*teams["main"], event)
    assert lanes.operate(*teams["grove"], event)["state"] == "accepted"
    with pytest.raises(store.StateConflict):
        lanes.operate(*teams["grove"], event)
    assert not command("main")["events"]
    command("main", "ack", "first", code=3)
    command("main", "revoke", grant, code=3)
    command("grove", "revoke", primary, code=3)
    assert command("grove", "ack", "first")["events"][0]["state"] == "acknowledged"
    command("grove", "ack", "first", code=3)
    assert command("grove", "revoke", grant)["scopes"][0]["revoked"]
    with pytest.raises(store.StateConflict):
        lanes.operate(*teams["grove"], dict(event, id="second"))
    obj = tmp_path / "sample"
    sha = save(obj, {"sample": 1})
    save(
        spec,
        dict(
            kind="object",
            seat="review",
            expiry=expiry,
            path=str(obj),
            profile="fixture",
            sha256=sha,
        ),
    )
    scopes = command("grove", "grant", str(spec))["scopes"]
    (key,) = [s["grant"] for s in scopes if s["kind"] == "object"]
    read = dict(op="service", id="read", grant=key, kind="object")
    assert lanes.operate(*teams["grove"], read)["receipt"]["sha256"] == sha
    assert all(s["revoked"] for s in command("grove", "revoke", key)["scopes"])
    with pytest.raises(store.StateConflict):
        lanes.operate(*teams["grove"], dict(read, id="again"))
    assert calls == ["first", "read"]
    assert not command("main")["scopes"][0]["revoked"]
    if independent:
        with pytest.raises(store.StateConflict):
            lanes.operate(*teams["grove"], dict(op="pass", id="no-lane"))
        assert len(env(p, "lanes", "service-status")["coordination"]["scopes"]) == 1


def test_stale_service_selection(env, tmp_path):
    p, teams = register(env, tmp_path, True)
    from harness import cli, discovery

    repo, proof = named.resolve("grove")
    dep = discovery.deployment_for(repo)
    spec = tmp_path / "service.json"
    obj = tmp_path / "sample"
    save(
        spec,
        dict(
            kind="object",
            seat="review",
            expiry=int(time.time()) + 90,
            path=str(obj),
            profile="sample",
            sha256=save(obj, {"x": 1}),
        ),
    )
    args = cli.parser().parse_args(["lanes", "--team", "grove", "service-grant", str(spec)])
    for bad in (
        dict(proof, generation=[proof["generation"][0], 2, teams["grove"][1].thread]),
        dict(proof, identity=dict(proof["identity"], target=[str(p), 0, 0])),
        dict(
            proof,
            identity=dict(
                proof["identity"], deployment=named.resolve("main")[1]["identity"]["deployment"]
            ),
        ),
    ):
        with pytest.raises(store.StateConflict):
            lanes.dispatch(repo, args, proof=bad)
    with store.connect(dep.directory, dep.id, readonly=True) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='service_grants'").fetchone()
    p.rename(tmp_path / "moved")
    test_named.checkout(p)
    env(tmp_path, "lanes", "--team", "grove", "service-grant", str(spec), code=3)
    with store.connect(dep.directory, dep.id, readonly=True) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='service_grants'").fetchone()
