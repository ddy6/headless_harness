import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
import test_named
from test_named import checkout

from harness import (
    discovery,
    domains,
    managed,
    migration,
    named,
    peer_links,
    repository_access,
    store,
    teams,
    terminal_open,
)
from harness.managed import DISCONNECTED, MODE

env = test_named.env


def setup(env, tmp_path):
    path = checkout(tmp_path / "project")
    env(path, "init", "--name", "main", "--seat", "engine")
    return path


def split(env, path):
    review = env(path, "team", "sidecar", "review")["sidecar"]["review"]
    return env(path, "team", "sidecar", "review", "--confirm", review)["sidecar"]["independent"]


def test_separate_registered_scope(env, tmp_path):
    p = setup(env, tmp_path)
    root = named.resolve("main")[0]
    before = discovery.registrations()
    env(p, "team", "sidecar", "engine", code=3)
    env(p, "team", "sidecar", "review", "--confirm", "stale", code=3)
    assert discovery.registrations() == before
    dep = split(env, p)
    env(p, "team", "sidecar", "review", code=3)
    env(p, "team", "name", "MAIN", "--seat", "review", code=3)
    env(p, "team", "name", "service", "--seat", "review")
    repo, proof = named.resolve("service")
    assert proof["identity"]["deployment"] == dep == repo.partition
    assert repo.worktree == root.worktree == p and named.resolve("main")[0] == root
    assert discovery.deployment_for(root).id != dep
    with pytest.raises(discovery.DiscoveryConflict):
        discovery.for_seat(repo, "engine")
    v = env(tmp_path, "team", "status", "service")["shortcut"]
    assert v["identity"]["deployment"] == dep and v["generation"] is None
    env(tmp_path, "team", "resume", "service", "--dry-run", code=3)
    env(p, "access", "preview", "review", "git-sync", code=3)
    assert env(tmp_path, "peers", "--team", "service", "links")["links"] == []
    roster = {t["deployment"]: [r["alias"] for r in t["seats"]] for t in teams.inventory()["teams"]}
    assert roster[dep] == ["review"] and "review" not in roster[discovery.deployment_for(root).id]
    assert len(discovery.registrations()[1]) == 2


def bind(repo, seat):
    dep = discovery.deployment_for(repo)
    with store.connect(dep.directory, dep.id) as db:
        r = store.reserve_launch(
            db,
            seat,
            expected_epoch=0,
            config_digest="standin",
            role_revision="v1",
            worktree=str(repo.worktree),
        )
        store.launch_attempt(db, r)
        thread = store.new_id()
        store.commit_binding(
            db,
            r,
            parent=thread,
            endpoint=DISCONNECTED,
            policy={"actor_mode": MODE, "approval": "on-request"},
            children=[],
        )
    return dep, r["lineage"], thread


def test_bidirectional_and_revoke(env, tmp_path):
    p = setup(env, tmp_path)
    split(env, p)
    env(p, "team", "name", "service", "--seat", "review")
    src = named.resolve("service")[0]
    dst = named.resolve("main")[0]
    source, a, _ = bind(src, "review")
    dest, b, _ = bind(dst, "engine")
    for repo, origin, target, recipient in [(src, a, dest, b), (dst, b, source, a)]:
        peer_links.create(
            repo,
            source_lineage=origin,
            source_epoch=1,
            target_deployment=target.id,
            target_lineage=recipient,
            target_epoch=1,
        )
    assert len(peer_links.list_links(src)) == len(peer_links.list_links(dst)) == 2
    for link in peer_links.list_links(src):
        peer_links.remove(dst, link["id"])
    assert {r["status"] for r in peer_links.list_links(src)} == {"revoked"}


def test_sidecar_held_after_use(env, tmp_path):
    p = setup(env, tmp_path)
    bind(discovery.discover(p), "review")
    env(p, "team", "sidecar", "review", code=3)


def save(path, data):
    path.write_text(json.dumps(data))
    path.chmod(0o600)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def packet(tmp_path):
    target = migration.inspect("main")["target_sha256"]
    refs = {
        k: dict(id=k, sha256=save(tmp_path / (k + ".json"), dict(key=k)))
        for k in migration.REQUIRED | {"release"}
    }
    path = tmp_path / "mapping.json"
    data = dict(
        schema=1, predecessor="prior", route="released", pending=[], references=refs, target=target
    )
    save(path, data)
    return path, data


def test_compare_prepare_decline_and_activate(env, tmp_path):
    p = setup(env, tmp_path)
    repo, _ = named.resolve("main")
    dep = discovery.deployment_for(repo)
    path, data = packet(tmp_path)

    def snapshot():
        return {
            x.name: hashlib.sha256(x.read_bytes()).digest()
            for x in dep.directory.iterdir()
            if x.is_file()
        }

    before = snapshot()
    args = "team", "migration", "main", "--file", str(path)
    v = env(tmp_path, *args)["migration"]
    assert not v["blockers"] and before == snapshot()
    for update in [
        dict(route="import"),
        dict(route="live"),
        dict(pending=["unknown"]),
        dict(target="a" * 64),
    ]:
        save(path, data | update)
        held = env(tmp_path, *args)["migration"]
        assert held["blockers"]
        env(tmp_path, *args, "--prepare", held["review"], code=3)
    save(path, data)
    pending = env(tmp_path, *args, "--prepare", v["review"])["migration"]["current"]
    env(tmp_path, "team", "unlink", "main", code=3)
    assert named.status("main")["action"] == "held"
    env(tmp_path, "team", "migration", "main", "--withdraw", pending["ticket"])
    env(tmp_path, *args, "--prepare", v["review"], code=3)
    pending = migration.inspect("main", path, "prepare", migration.inspect("main", path)["review"])[
        "current"
    ]
    save(tmp_path / "release.json", {"other": True})
    env(tmp_path, *args, "--activate", pending["ticket"], code=3)
    save(tmp_path / "release.json", dict(key="release"))
    activated = migration.inspect("main", path, "activate", pending["ticket"])["current"]
    assert activated["phase"] == "activated"
    env(tmp_path, *args, "--activate", pending["ticket"], code=3)
    env(tmp_path, "team", "migration", "main", "--withdraw", activated["ticket"], code=3)
    with store.connect(dep.directory, dep.id, readonly=True) as db:
        assert migration.guard(db, "engine", repo) == activated["review"]
        assert not store.seats(db)
        save(tmp_path / "history.json", {})
        with pytest.raises(store.StateConflict):
            migration.guard(db, "engine", repo)
    assert not (p / "mapping.json").exists()


def test_private_files(env, tmp_path):
    p = setup(env, tmp_path)
    path, data = packet(tmp_path)
    alias = tmp_path / "alias.json"
    alias.symlink_to(path)
    with pytest.raises(store.StateConflict):
        migration.inspect("main", alias)
    save(p / "bad.json", data)
    with pytest.raises(ValueError):
        migration.inspect("main", p / "bad.json")
    os.link(path, tmp_path / "copy.json")
    with pytest.raises(store.StateConflict):
        migration.inspect("main", path)


@pytest.fixture
def access_host(monkeypatch):
    # Model the managed host locally while exercising the real access ticket checks.
    report = {
        "native_launch_available": True,
        "cli_version": "0.177.1",
        "cli_path": "/fixture/codex",
        "codex_build": {"entry_sha256": "a" * 64},
    }
    monkeypatch.setattr(managed, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(repository_access.host, "host_report", lambda: report)
    return report


def test_access_ticket_rechecks_host_and_build(env, tmp_path, access_host):
    setup(env, tmp_path)
    repo, _ = named.resolve("main")
    before = repository_access.inspect(repo, "engine")
    ticket = repository_access.preview(repo, "engine", "read-only")["ticket"]
    access_host["codex_build"]["entry_sha256"] = "b" * 64
    with pytest.raises(store.StateConflict, match="backend changed"):
        repository_access.finish(repo, "engine", ticket)
    ticket = repository_access.preview(repo, "engine", "read-only")["ticket"]
    access_host.update(native_launch_available=False, launch_problem="codex-not-found")
    with pytest.raises(store.StateConflict, match="codex-not-found"):
        repository_access.finish(repo, "engine", ticket)
    assert repository_access.inspect(repo, "engine") == before


def set_access(repo, mode):
    preview = repository_access.preview(repo, "engine", mode)
    repository_access.finish(repo, "engine", preview["ticket"])


def activate(tmp_path):
    path, data = packet(tmp_path)
    preview = migration.inspect("main", path)
    migration.inspect("main", path, "prepare", preview["review"])
    prepared = migration.inspect("main")["current"]
    migration.inspect("main", path, "activate", prepared["ticket"])
    return data, migration.inspect("main")["current"]


def replacement(tmp_path, data):
    path = tmp_path / "next.json"
    save(path, {**data, "target": migration.inspect("main")["target_sha256"]})
    return path


@pytest.mark.usefixtures("access_host")
@pytest.mark.parametrize("setting", ["access", "domains", "narrow", "reset"])
def test_reconcile_activated_before_first_launch(env, tmp_path, monkeypatch, setting):
    project = setup(env, tmp_path)
    split(env, project)
    env(project, "team", "name", "peer", "--seat", "review")
    peer = named.resolve("peer")
    peer_dep = discovery.deployment_for(peer[0])
    peer_files = {p: p.read_bytes() for p in peer_dep.directory.iterdir() if p.is_file()}
    repo, _ = named.resolve("main")
    dep = discovery.deployment_for(repo)
    if setting in ("access", "narrow"):
        set_access(repo, "workspace-write")
    data, old = activate(tmp_path)
    if setting == "domains":
        monkeypatch.setattr(domains, "_capability", lambda repo: {"fixture": True})
        for action in ("add", "remove"):
            domains.finish(repo, domains.preview(repo, action, "example.org")["ticket"])
    else:
        set_access(repo, "read-only")
        if setting == "access":
            set_access(repo, "workspace-write")
        if setting == "reset":
            set_access(repo, "reset")

    path = replacement(tmp_path, data)
    args = "team", "migration", "main", "--file", str(path)
    with store.connect(dep.directory, dep.id, readonly=True) as db:
        before = db.execute("SELECT count(*) FROM events").fetchone()[0]
        with pytest.raises(store.StateConflict):
            migration.guard(db, "engine", repo)
    preview = env(tmp_path, *args)["migration"]
    assert preview["current"] == old and not preview["blockers"]
    token = preview["reconcile_review"]
    for flag, value in [
        ("--prepare", token),
        ("--activate", token),
        ("--reconcile", old["ticket"]),
    ]:
        env(tmp_path, *args, flag, value, code=3)
    # Discard the result and recover the single decision by reading it again.
    env(tmp_path, *args, "--reconcile", token)
    current = env(tmp_path, "team", "migration", "main")["migration"]["current"]
    assert current["phase"] == "activated" and current["ticket"] != old["ticket"]
    assert current["supersedes"] == {"ticket": old["ticket"], "review": old["review"]}
    assert current["handoff"] == {**data, "target": preview["handoff"]["target"]}
    env(tmp_path, *args, "--reconcile", token, code=3)
    env(tmp_path, "team", "migration", "main", "--withdraw", current["ticket"], code=3)
    with store.connect(dep.directory, dep.id, readonly=True) as db:
        assert not store.seats(db)
        assert db.execute("SELECT count(*) FROM events").fetchone()[0] == before + 1
        assert migration.guard(db, "engine", repo) == current["review"]
    assert named.resolve("peer") == peer
    assert all(p.read_bytes() == value for p, value in peer_files.items())


@pytest.mark.usefixtures("access_host")
@pytest.mark.parametrize(
    "change",
    [
        "release",
        "pending",
        "owner",
        "evidence",
        "settings",
        "newer",
        "opening",
        "occupied",
        "reservation",
        "config",
    ],
)
def test_reconcile_revalidates_before_recording(env, tmp_path, change):
    setup(env, tmp_path)
    repo, _ = named.resolve("main")
    dep = discovery.deployment_for(repo)
    data, old = activate(tmp_path)
    set_access(repo, "read-only")
    path = replacement(tmp_path, data)
    preview = migration.inspect("main", path)
    ticket = preview["reconcile_review"]

    def refused():
        with pytest.raises(store.StateConflict):
            migration.inspect("main", path, "reconcile", ticket)
        assert migration.inspect("main")["current"] == old

    if change in ("release", "pending", "owner"):
        revised = preview["handoff"]
        if change == "release":
            revised["references"].pop("release")
        elif change == "pending":
            revised["pending"].append("unknown")
        else:
            revised["predecessor"] = "foreign"
        save(path, revised)
        assert migration.inspect("main", path)["blockers"]
    elif change == "evidence":
        save(tmp_path / "effects.json", {"other": True})
    elif change == "config":
        f = repo.worktree / ".harness/team.toml"
        # Root preferences do not grant authority. Instructions do.
        f.write_text(f.read_text().replace('effort = "xhigh"', 'effort = "high"', 1))
        assert migration.inspect("main")["target_sha256"] == preview["handoff"]["target"]
        with (f.parent / "roles/engineer.md").open("a") as instructions:
            instructions.write("Changed authority")
        assert migration.inspect("main")["target_sha256"] != preview["handoff"]["target"]
    elif change in ("opening", "occupied"):
        directory = terminal_open._paths(dep, "engine")
        if change == "occupied":
            with terminal_open._operation(directory / "operation.lock"):
                refused()
            return
        save(directory / "current.json", {"schema": 1})
    elif change == "reservation":
        with store.connect(dep.directory, dep.id) as db:
            store.reserve_launch(
                db,
                "engine",
                expected_epoch=0,
                config_digest="hold",
                role_revision="v1",
                worktree=str(repo.worktree),
            )
    else:
        set_access(repo, "workspace-write")
        if change == "settings":
            assert (
                "changed-seat-grant"
                in migration.inspect("main", replacement(tmp_path, data))["blockers"]
            )
        else:
            set_access(repo, "read-only")
    refused()


def test_initial_reconcile_one_winner_and_no_expanded_domains(env, tmp_path, monkeypatch):
    setup(env, tmp_path)
    repo, _ = named.resolve("main")
    path, data = packet(tmp_path)
    data.update(route="initial", predecessor=None)
    del data["references"]["release"]
    save(path, data)
    review = migration.inspect("main", path)["review"]
    prepared = migration.inspect("main", path, "prepare", review)["current"]
    old = migration.inspect("main", path, "activate", prepared["ticket"])["current"]
    monkeypatch.setattr(domains, "_capability", lambda repo: {"fixture": True})
    for action in ("add", "remove"):
        domains.finish(repo, domains.preview(repo, action, "example.org")["ticket"])
        revised = replacement(tmp_path, data)
        view = migration.inspect("main", revised)
        if action == "add":
            assert view["blockers"] == ["expanded-team-domains"]
    assert not view["blockers"]

    def confirm(_):
        try:
            return migration.inspect("main", revised, "reconcile", view["reconcile_review"])
        except store.StateConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        (winner,) = filter(None, pool.map(confirm, range(2)))
    assert winner["current"]["supersedes"]["ticket"] == old["ticket"]
    assert migration.inspect("main")["current"] == winner["current"]
    assert migration.inspect("main", revised)["blockers"] == ["already-activated"]
