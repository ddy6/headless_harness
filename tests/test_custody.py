import copy
import json
import socket
import sqlite3
import subprocess
import threading
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest

from harness import custody as c
from harness import custody_gateway as gateway
from harness import store
from harness.cli import main

conflict = store.StateConflict


def turn(text):
    return dict(
        id=str(uuid4()),
        status="completed",
        itemsView="full",
        items=[dict(type="agentMessage", text=text)],
    )


class Owner:
    def __init__(self, project):
        self.messages = {}
        self.rows = {}
        self.loaded = set()
        self.calls = []
        self.after_resume = None
        self.foreign = False
        self.done = True
        self.paginate = False
        actors = []
        for slot, life in [
            ("root", "active"),
            ("review", "active"),
            ("helper", "optional"),
            ("previous", "historical"),
            ("retired", "retired"),
        ]:
            thread = str(uuid4())
            parent = {
                "previous": None,
                "root": None,
                "retired": actors[-1].thread if actors else None,
            }.get(slot, actors[0].thread if actors else None)
            data = turn("private-history-" + slot)
            self.messages[thread] = [data]
            self.rows[thread] = dict(
                id=thread,
                parentThreadId=parent,
                source="cli",
                cwd=str(project),
                createdAt=500,
                modelProvider="local",
                ephemeral=False,
                forkedFromId=None,
                attachedToThreadId=None,
            )
            actors.append(
                c.Actor(
                    thread,
                    parent,
                    slot,
                    life,
                    500,
                    "cli",
                    "read-" + slot,
                    (c.turn_digest(data),),
                    life == "retired",
                )
            )
        family = c.Family(
            "forest", 2, "original", "local", str(project), *c.workspace(project), tuple(actors)
        )
        self.base = family
        self.obs = c.Observation(
            family,
            42,
            "instance",
            "v1",
            "v1",
            {a.thread: a.profile for a in actors},
            True,
            True,
            True,
            True,
            {"model": "before", "effort": "high", "tier": None},
        )
        self.loaded.add(actors[1].thread)

    def boundary(self, name):
        return nullcontext()

    def observe(self, name):
        return self.obs

    def owners(self, t):
        if self.foreign:
            return {123}
        return {42} if t in self.loaded else set()

    def rpc(self, method, p):
        self.calls.append((method, p))
        t = p.get("threadId")
        if method == "thread/read":
            return {
                "thread": dict(
                    self.rows[t], status={"type": "idle" if t in self.loaded else "notLoaded"}
                )
            }
        if method == "thread/resume":
            assert p == {"threadId": self.base.root, "excludeTurns": True}
            self.loaded.add(t)
            if self.after_resume:
                self.after_resume()
            return {
                "thread": self.rows[t],
                "cwd": self.base.checkout,
                "modelProvider": self.base.provider,
            }
        if method == "thread/loaded/list":
            rows = sorted(self.loaded)
        elif method == "thread/turns/list":
            rows = list(reversed(self.messages[t]))
        else:
            assert method == "thread/list"
            rows = [
                r
                for k, r in self.rows.items()
                if (k == self.base.actors[-1].thread) == p["archived"]
            ]
            if "ancestorThreadId" in p:
                rows = [r for r in rows if r["parentThreadId"] == p["ancestorThreadId"]]
            else:
                rows = [r for r in rows if r["id"] in p["includedThreadIds"]]
        if self.paginate and len(rows) > 1:
            if p.get("cursor") == "remaining":
                return dict(data=rows[1:], nextCursor=None)
            return dict(data=rows[:1], nextCursor="remaining")
        return dict(data=rows, nextCursor=None)

    def interact(self, key, root, receipt):
        assert self.registry.status(key)["receipt"] == receipt
        self.messages[root].append(turn("new"))
        self.loaded.remove(root)
        return self.done

    def request(self, action="preview", ticket=None):
        return self.registry.request(self, "Forest", action, ticket)

    def prepare(self):
        return self.request("prepare", self.request()["review"])["receipt"]

    def transfer(self):
        return self.request("adopt", self.prepare())["receipt"]


@pytest.fixture
def owner(tmp_path):
    project = tmp_path / "project"
    subprocess.run(["git", "init", "--template=", "-q", project], check=True)
    host = Owner(project)
    home = tmp_path / "private"
    home.mkdir(mode=0o700)
    host.registry = c.Registry.provision(home, [host.base])
    return host


def test_paged_preview_and_original_access(owner):
    owner.paginate = True
    path = owner.registry.path
    before = path.read_bytes()
    result = owner.request()
    assert result["owner"] == "original" and len(result["actors"]) == 5
    assert [a["status"] for a in result["actors"]].count("idle") == 1
    assert all(not m.endswith("resume") for m, _ in owner.calls)
    assert "private-history" not in json.dumps(result)
    assert path.read_bytes() == before
    owner.registry.original(owner, "forest", result["review"])
    assert owner.request()["actors"][0]["turns"] == 2
    assert b"private-history" not in path.read_bytes()


def test_settings_are_not_identity(owner):
    p = owner.request()

    def settings(model, effort, tier):
        owner.obs = replace(owner.obs, preferences=dict(model=model, effort=effort, tier=tier))

    settings("newer", None, "fast")
    prep = owner.request("prepare", p["review"])
    settings("third", "low", None)
    receipt = owner.request("adopt", prep["receipt"])
    assert receipt["binding"] == p["binding"]
    after = owner.request()
    settings("fourth", "high", "default")
    result = owner.request("resume", after["review"])
    assert result["preferences"] == result["at_resume"] == owner.obs.preferences
    assert result["owner"] == "harness" and result["phase"] == "available"
    assert owner.request()["actors"][0]["turns"] == 2


def test_restore_cancel_and_replay(owner):
    initial = owner.request()
    prep = owner.prepare()
    with pytest.raises(conflict):
        owner.registry.original(owner, "forest", initial["review"])
    with pytest.raises(conflict):
        owner.request("cancel", "wrong")
    owner.registry = c.Registry(owner.registry.path.parent)
    assert owner.request("cancel", prep)["owner"] == "original"
    with pytest.raises(conflict):
        owner.request("adopt", prep)
    with pytest.raises(conflict):
        owner.request("prepare", initial["review"])
    transferred = owner.transfer()
    owner.registry = c.Registry(owner.registry.path.parent)
    with pytest.raises(conflict):
        owner.registry.original(owner, "forest", owner.request()["review"])
    assert owner.request("restore", transferred)["owner"] == "original"
    with pytest.raises(conflict):
        owner.request("restore", transferred)
    assert not any(m.endswith("resume") for m, _ in owner.calls)
    owner.registry.original(owner, "forest", owner.request()["review"])


@pytest.mark.parametrize(
    "field",
    [
        "exclusive",
        "complete",
        "settled",
        "supported",
        "server_instance",
        "server_pid",
        "client_build",
        "effective_profiles",
    ],
)
def test_changes_at_confirmation(owner, field):
    prep = owner.prepare()
    owner.obs = replace(
        owner.obs,
        **{
            field: {
                "server_instance": "another",
                "server_pid": 43,
                "client_build": "v2",
                "effective_profiles": {},
            }.get(field, False)
        },
    )
    with pytest.raises(conflict):
        owner.request("adopt", prep)
    assert owner.request("status")["phase"] == "prepared"
    assert owner.request("cancel", prep)["owner"] == "original"


@pytest.mark.parametrize(
    "change", ["generation", "authority", "provider", "name", "worktree", "common", "actors"]
)
def test_generation_and_authority(owner, change):
    prep = owner.prepare()
    value = dict(
        generation=3,
        authority="different",
        name="elsewhere",
        provider="different",
        worktree=("other", 1, 2),
        common=("other", 2, 3),
        actors=owner.base.actors[:1],
    )
    owner.obs = replace(owner.obs, family=replace(owner.base, **{change: value[change]}))
    with pytest.raises(conflict):
        owner.request("adopt", prep)


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "wrong-parent",
        "source",
        "clock",
        "history",
        "extra",
        "new",
        "fork",
        "ephemeral",
        "alias",
        "lock",
        "page",
        "stale",
        "busy",
        "wrong-loaded",
        "short",
        "unavailable",
    ],
)
def test_native_holds(owner, fault, tmp_path):
    prep = owner.prepare()
    t = owner.base.actors[1].thread
    row = owner.rows[t]
    rpc = owner.rpc
    if fault == "missing":
        del owner.rows[t]
    if fault == "wrong-parent":
        row["parentThreadId"] = None
    if fault == "clock":
        row["createdAt"] += 1
    if fault == "source":
        row["source"] = "unknown"
    if fault == "history":
        owner.messages[t][0]["items"][0]["text"] = "tamper"
    if fault == "new":
        owner.messages[t].append(turn("unexpected"))
    if fault == "extra":
        other = str(uuid4())
        owner.rows[other] = dict(row, id=other)
    if fault == "fork":
        row["forkedFromId"] = str(uuid4())
    if fault == "ephemeral":
        row["ephemeral"] = True
    if fault == "alias":
        alias = tmp_path / "alias"
        alias.symlink_to(tmp_path)
        row["cwd"] = str(alias)
    if fault == "lock":
        owner.foreign = True
    if fault == "short":
        owner.messages[t] = []
    if fault == "page":
        owner.rpc = lambda m, p: dict(data=[], nextCursor="again")
    if fault == "busy":
        owner.rpc = lambda m, p: (
            dict(thread=dict(row, status={"type": "active"}))
            if m == "thread/read" and p["threadId"] == t
            else rpc(m, p)
        )
    if fault == "wrong-loaded":
        owner.owners = lambda t: set()
    if fault == "unavailable":
        owner.rpc = lambda m, p: (_ for _ in ()).throw(OSError("private sentinel"))
    if fault == "stale":
        original = owner.observe

        def change(name):
            value = original(name)
            owner.obs = replace(value, server_instance="rotated")
            return value

        owner.observe = change
    with pytest.raises(conflict) as exc:
        owner.request("adopt", prep)
    assert "sentinel" not in str(exc.value)
    assert owner.request("status")["receipt"] == prep
    assert not any(m.endswith("resume") for m, _ in owner.calls)


@pytest.mark.parametrize("fault", ["exception", "unknown", "wrong", "rotated", "lost"])
def test_uncertain_attempt_no_replay(owner, fault):
    transfer = owner.transfer()
    review = owner.request()["review"]

    def interrupt():
        if fault == "exception":
            raise ConnectionError
        if fault == "wrong":
            owner.rows[owner.base.root]["id"] = str(uuid4())
        if fault == "rotated":
            owner.obs = replace(owner.obs, server_instance="different")
        if fault == "lost":
            owner.loaded.clear()
        if fault == "unknown":
            owner.done = False

    owner.after_resume = interrupt
    with pytest.raises(conflict):
        owner.request("resume", review)
    owner.registry = c.Registry(owner.registry.path.parent)
    h = owner.request("status")
    assert h["owner"] == "harness" and h["phase"] == "opening"
    for action, ticket in [("resume", review), ("restore", transfer), ("recover", h["receipt"])]:
        with pytest.raises(conflict):
            owner.request(action, ticket)
    assert sum(m == "thread/resume" for m, _ in owner.calls) == 1
    if fault == "wrong":
        return
    owner.obs = replace(owner.obs, reconciled_attempt=h["receipt"])
    assert owner.request("recover", h["receipt"])["phase"] == "available"
    with pytest.raises(conflict):
        owner.request("recover", h["receipt"])
    with pytest.raises(conflict):
        owner.request("restore", transfer)


def test_concurrent_open_and_crash_after_commit(owner):
    prep = owner.prepare()

    def race(action, arg):
        gate = threading.Barrier(2)

        def invoke():
            gate.wait(timeout=4)
            try:
                return owner.request(action, arg)["owner"]
            except conflict:
                return "held"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(invoke) for _ in range(2)]
            assert sorted(r.result(timeout=12) for r in results) == ["harness", "held"]

    race("adopt", prep)
    owner.registry = c.Registry(owner.registry.path.parent)
    race("resume", owner.request()["review"])
    assert (
        len(owner.messages[owner.base.root]) == 2
        and sum(m == "thread/resume" for m, _ in owner.calls) == 1
    )


def test_two_names_one_checkout_and_shared_actor_refused(tmp_path):
    subprocess.run(["git", "init", "--template=", "-q", tmp_path / "project"], check=True)
    owner = Owner(tmp_path / "project")
    other = Owner(tmp_path / "project")
    both = tmp_path / "other"
    both.mkdir(mode=0o700)
    duplicate = replace(owner.base, name="park")
    with pytest.raises(conflict):
        c.Registry.provision(both, [owner.base, duplicate])
    second = replace(other.base, name="park")
    other.obs = replace(other.obs, family=second)
    registry = c.Registry.provision(both, [owner.base, second])
    owner.registry = registry
    other.registry = registry
    owner.transfer()
    assert registry.status("park")["owner"] == "original"
    assert registry.request(other, "park")["owner"] == "original"
    with pytest.raises(conflict):
        registry.request(owner, "park")
    with pytest.raises(conflict):
        registry.request(other, "forest")
    with pytest.raises(FileExistsError):
        c.Registry.provision(both, [owner.base])


def test_receipts_are_retained(owner):
    h = owner.transfer()
    with sqlite3.connect(owner.registry.path) as db:
        for stmt in ("DELETE FROM receipts", "UPDATE receipts SET body='{}'"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(stmt)
    assert owner.request("status")["receipt"] == h


def test_no_gateway_fails_closed(capsys):
    assert main(["team", "custody", "forest", "--json"]) == 3
    assert "original route" in capsys.readouterr().out


def test_operator_protocol(owner, capsys):
    def client(*flags, rc=0):
        server, client = socket.socketpair()
        with client, server, ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(gateway.serve, server, owner.registry, owner)
            result = main(
                ["team", "custody", "forest", "--owner-fd", str(client.fileno()), *flags, "--json"]
            )
            worker.result(timeout=5)
            reply = json.loads(capsys.readouterr().out)
            assert result == rc, reply
            return reply.get("custody")

    v = client()
    prep = client("--prepare", v["review"])
    assert client("--status") == prep
    ad = client("--adopt", prep["receipt"])
    client("--adopt", prep["receipt"], rc=3)
    review = ad.pop("next_review")
    assert client("--status") == ad
    done = client("--resume", review)
    assert done["action"] == "detached"
    again = client("--resume", done["next_review"])
    assert again["action"] == "detached"
    client("--resume", done["next_review"], rc=3)
    assert client("--status")["receipt"] == again["receipt"]


def test_compressed_backing_via_native_pages(owner):
    # Storage is private to this simulated provider. Only the API returns turns.
    blobs = {t: zlib.compress(json.dumps(rows).encode()) for t, rows in owner.messages.items()}
    owner.messages.clear()
    delegate = owner.rpc

    def compressed(method, params):
        if method == "thread/turns/list":
            history = json.loads(zlib.decompress(blobs[params["threadId"]]))
            return dict(data=list(reversed(history)), nextCursor=None)
        return delegate(method, params)

    def interact(key, root, receipt):
        rows = json.loads(zlib.decompress(blobs[root]))
        blobs[root] = zlib.compress(json.dumps(rows + [turn("after")]).encode())
        owner.loaded.remove(root)
        return True

    owner.rpc = compressed
    owner.interact = interact
    prior = blobs.copy()
    owner.transfer()
    owner.request("resume", owner.request()["review"])
    assert [a["turns"] for a in owner.request()["actors"]] == [2, 1, 1, 1, 1]
    assert all(blobs[k] == v for k, v in prior.items() if k != owner.base.root)
    del blobs[owner.base.actors[-1].thread]
    with pytest.raises(conflict):
        owner.request()


def test_preference_unavailable_then_supported_same_review(owner):
    owner.obs = replace(owner.obs, supported=False)
    preview = owner.request()
    assert preview["supported"] is False
    with pytest.raises(conflict, match="supported selection"):
        owner.request("prepare", preview["review"])
    owner.obs = replace(
        owner.obs, supported=True, preferences=dict(model="other", effort=None, tier="fast")
    )
    assert owner.request("prepare", preview["review"])["phase"] == "prepared"


def test_same_checkout_alias_and_changed_alias(owner, tmp_path):
    alias = tmp_path / "alias"
    alias.symlink_to(owner.base.checkout)
    for row in owner.rows.values():
        row["cwd"] = str(alias)
    prep = owner.prepare()
    alias.unlink()
    alias.symlink_to(tmp_path)
    with pytest.raises(conflict):
        owner.request("adopt", prep)


@pytest.mark.parametrize("fault", ["missing-cursor", "archive", "new-child", "role", "profile"])
def test_incomplete_inventory_after_review(owner, fault):
    view = owner.request()
    child = owner.base.actors[1]
    delegate = owner.rpc

    def inconsistent(method, params):
        reply = delegate(method, params)
        if method == "thread/list":
            if fault == "missing-cursor":
                del reply["nextCursor"]
            if fault == "archive" and params["archived"]:
                reply["data"].append(owner.rows[child.thread])
            if fault == "new-child" and "ancestorThreadId" in params:
                reply["data"].append(dict(id=str(uuid4())))
        return reply

    owner.rpc = inconsistent
    if fault in ("role", "profile"):
        changed = replace(child, **{"slot" if fault == "role" else "profile": "changed"})
        fam = replace(owner.base, actors=(owner.base.actors[0], changed, *owner.base.actors[2:]))
        owner.obs = replace(
            owner.obs, family=fam, effective_profiles={a.thread: a.profile for a in fam.actors}
        )
    with pytest.raises(conflict):
        owner.request("prepare", view["review"])
    assert owner.request("status")["receipt"] == view["receipt"]


def test_original_open_fences_preparation(owner):
    review = owner.request()["review"]

    def interleave():
        assert owner.request("status")["phase"] == "opening"
        with pytest.raises(conflict):
            owner.request("prepare", review)

    owner.after_resume = interleave
    owner.registry.original(owner, "forest", review)
    with pytest.raises(conflict):
        owner.request("prepare", review)
    assert owner.request("status")["owner"] == "original"


_IMMUTABLE = (
    "id",
    "parentThreadId",
    "source",
    "createdAt",
    "modelProvider",
    "cwd",
    "ephemeral",
    "forkedFromId",
    "attachedToThreadId",
)


def _change_identity(row, field, missing):
    if missing:
        del row[field]
    else:
        row[field] = {
            "createdAt": row.get("createdAt", 0) + 1,
            "source": "exec",
            "modelProvider": "other",
            "cwd": str(Path(row["cwd"]).parent),
            "ephemeral": True,
        }.get(field, str(uuid4()))


@pytest.mark.parametrize("field", _IMMUTABLE)
@pytest.mark.parametrize("missing", [False, True])
def test_conflicting_child_listing_cannot_transfer(owner, field, missing):
    prep = owner.prepare()
    before = owner.request("status")
    child = owner.base.actors[1].thread
    rpc = owner.rpc

    def listing(method, params):
        result = rpc(method, params)
        if method == "thread/list":
            result = copy.deepcopy(result)
            for row in result["data"]:
                if row["id"] == child:
                    _change_identity(row, field, missing)
        return result

    owner.rpc = listing
    with pytest.raises(conflict):
        owner.request("adopt", prep)
    assert owner.request("status") == before
    assert owner.request("cancel", prep)["owner"] == "original"
    assert all(m != "thread/resume" for m, _ in owner.calls)


@pytest.mark.parametrize("actor", range(5))
def test_each_roster_member_checked_before_preview(owner, actor):
    owner.paginate = True
    before = owner.registry.path.read_bytes()
    rpc = owner.rpc

    def listing(method, params):
        result = rpc(method, params)
        if method == "thread/list":
            result = copy.deepcopy(result)
            for row in result["data"]:
                if row["id"] == owner.base.actors[actor].thread:
                    row["createdAt"] += 1
        return result

    owner.rpc = listing
    with pytest.raises(conflict, match="creation time"):
        owner.request()
    assert owner.registry.path.read_bytes() == before


@pytest.mark.parametrize("route", ["original", "harness"])
@pytest.mark.parametrize("field", [*_IMMUTABLE, "outer.cwd", "outer.modelProvider"])
@pytest.mark.parametrize("missing", [False, True])
def test_conflicting_resume_cannot_interact(owner, route, field, missing):
    if route == "harness":
        owner.transfer()
    preview = owner.request()
    rpc = owner.rpc

    def reply(method, params):
        result = rpc(method, params)
        if method == "thread/resume":
            result = copy.deepcopy(result)
            envelope, _, key = field.rpartition(".")
            _change_identity(result if envelope else result["thread"], key, missing)
        return result

    owner.rpc = reply
    owner.interact = lambda *args: pytest.fail("No foreground turn after identity conflict")

    def attempt():
        if route == "original":
            owner.registry.original(owner, "forest", preview["review"])
        else:
            owner.request("resume", preview["review"])

    with pytest.raises(conflict):
        attempt()
    owner.registry = c.Registry(owner.registry.path.parent)
    intent = owner.request("status")
    assert intent["phase"] == "opening" and intent["owner"] == route
    assert intent["previous"] == preview["receipt"]
    with pytest.raises(conflict):
        attempt()
    with pytest.raises(conflict):
        owner.request("recover", intent["receipt"])
    assert owner.request("status") == intent
    assert sum(m == "thread/resume" for m, _ in owner.calls) == 1
    owner.obs = replace(owner.obs, reconciled_attempt=intent["receipt"])
    assert owner.request("recover", intent["receipt"])["owner"] == route
    assert len(owner.messages[owner.base.root]) == 1


def test_supported_changes_in_native_replies_keep_same_root(owner, tmp_path):
    initial = owner.request()
    alias = tmp_path / "alias"
    alias.symlink_to(owner.base.checkout)
    rpc = owner.rpc

    def updated(method, params):
        result = copy.deepcopy(rpc(method, params))
        rows = []
        if method == "thread/list":
            rows = result["data"]
        elif method in ("thread/read", "thread/resume"):
            rows = [result["thread"]]
            if method == "thread/resume":
                rows.append(result)
        for row in rows:
            row.update(model="another", reasoningEffort="low", serviceTier="fast", cwd=str(alias))
        return result

    owner.rpc = updated
    prep = owner.request("prepare", initial["review"])
    owner.request("adopt", prep["receipt"])
    owner.obs = replace(owner.obs, preferences=dict(model="another", effort="low", tier="fast"))
    result = owner.request("resume", owner.request()["review"])
    assert result["binding"] == initial["binding"]
    assert result["at_resume"] == owner.obs.preferences
    assert len(owner.messages[owner.base.root]) == 2


@pytest.mark.parametrize("after_open", [False, True])
@pytest.mark.parametrize(
    "fault",
    [
        "authority",
        "history",
        "clock",
        "locked",
        "pending",
        "instance",
        "build",
        "offline",
        "unsupported",
    ],
)
def test_next_review_requires_fresh_inspection(owner, after_open, fault):
    ticket = owner.request("adopt", owner.prepare())["next_review"]
    if after_open:
        ticket = owner.request("resume", ticket)["next_review"]
    assert ticket == owner.request()["review"]
    old = owner.registry.path.read_bytes()
    root = owner.base.root
    if fault == "authority":
        owner.obs = replace(owner.obs, effective_profiles={})
    elif fault == "history":
        owner.messages[root][-1] = turn("rewritten")
    elif fault == "clock":
        owner.rows[root]["createdAt"] += 1
    elif fault == "locked":
        owner.foreign = True
    elif fault == "pending":
        owner.obs = replace(owner.obs, settled=False)
    elif fault == "instance":
        owner.obs = replace(owner.obs, server_instance="new-writer")
    elif fault == "build":
        owner.obs = replace(owner.obs, client_build="v2", server_build="v2")
    elif fault == "offline":

        def unavailable(*_):
            raise ConnectionError

        owner.rpc = unavailable
    else:
        owner.obs = replace(owner.obs, supported=False)
    owner.registry = c.Registry(owner.registry.path.parent)
    with pytest.raises(conflict):
        owner.request("resume", ticket)
    assert owner.registry.path.read_bytes() == old
    assert sum(m == "thread/resume" for m, _ in owner.calls) == int(after_open)


def test_return_after_interrupted_detach_needs_owner_reconciliation(owner):
    adoption = owner.request("adopt", owner.prepare())
    owner.done = False
    with pytest.raises(conflict):
        owner.request("resume", adoption["next_review"])
    owner.registry = c.Registry(owner.registry.path.parent)
    intent = owner.request("status")
    assert intent["phase"] == "opening" and "next_review" not in intent
    with pytest.raises(conflict):
        owner.request("resume", adoption["next_review"])
    owner.obs = replace(owner.obs, reconciled_attempt=intent["receipt"])
    recovered = owner.request("recover", intent["receipt"])
    assert "next_review" not in recovered
    with pytest.raises(conflict):
        owner.request("resume", adoption["next_review"])
    assert sum(m == "thread/resume" for m, _ in owner.calls) == 1
    assert owner.request()["actors"][0]["turns"] == 2


def test_independent_families_share_checkout_without_sharing_returns(tmp_path):
    project = tmp_path / "project"
    subprocess.run(["git", "init", "--template=", "-q", project], check=True)
    paths = [tmp_path / "original", tmp_path / "candidate"]
    groups = []
    for path in paths:
        path.mkdir(mode=0o700)
        hosts = {}
        for name in ("cedar", "palm", "alder", "willow", "maple"):
            h = Owner(project)
            h.base = replace(h.base, name=name)
            h.obs = replace(h.obs, family=h.base)
            h.paginate = True
            hosts[name] = h
        ledger = c.Registry.provision(path, [h.base for h in hosts.values()])
        for h in hosts.values():
            h.registry = ledger
        groups.append(hosts)
    original, candidate = groups
    for i, name in enumerate(candidate):
        ref, h = original[name], candidate[name]
        ledger = h.registry
        before = {n: ledger.status(n) for n in candidate if n != name}

        def request(action="preview", ticket=None):
            return ledger.request(h, name, action, ticket)

        start = request()
        assert start["owner"] == "original" and ref.base.root != h.base.root
        change = dict(model=f"alternate-{i}", effort=None, tier="fast")
        h.obs = replace(h.obs, preferences=change)
        prepared = request("prepare", start["review"])
        h.obs = replace(h.obs, supported=False)
        with pytest.raises(conflict):
            request("adopt", prepared["receipt"])
        parked = dict(model="compatible", effort="high", tier="default")
        h.obs = replace(h.obs, preferences=parked, supported=True)
        transfer = request("adopt", prepared["receipt"])
        other = next(iter(before))
        with pytest.raises(conflict):
            ledger.request(candidate[other], other, "resume", transfer["next_review"])
        with pytest.raises(conflict):
            ledger.original(h, name, transfer["next_review"])
        ticket = transfer["next_review"]
        for choice in (parked, change):
            ref.obs = replace(ref.obs, preferences=choice)
            h.obs = replace(h.obs, preferences=choice)
            old = ref.registry.original(ref, name, ref.registry.request(ref, name)["review"])
            ledger = h.registry = c.Registry(paths[1])
            new = request("resume", ticket)
            assert "next_review" not in old
            assert old["at_resume"] == new["at_resume"] == new["preferences"] == choice
            assert old["action"] == new["action"] == "detached"
            assert new["binding"] == start["binding"]
            assert [a["turns"] for a in ref.registry.request(ref, name)["actors"]] == [
                a["turns"] for a in request()["actors"]
            ]
            with pytest.raises(conflict):
                request("resume", ticket)
            ticket = new["next_review"]
        for host in (ref, h):
            for actor in host.base.actors:
                records = host.messages[actor.thread]
                assert c.turn_digest(records[0]) == actor.history[0]
                assert len(records) == (3 if actor.parent is None and actor.slot == "root" else 1)
        assert {n: ledger.status(n) for n in before} == before
