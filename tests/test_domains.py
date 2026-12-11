import json
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from harness import control_stdio, dashboard_forms, discovery, domains, store, teams
from harness.cli import main
from harness.managed_policy import RootPermissions


@pytest.mark.parametrize("setup", [False, True], ids=["reconnect", "bootstrap"])
def test_domain_confirmation_orders_opening_native_work(project, monkeypatch, setup):
    import fcntl

    from harness.managed import ManagedMailbox
    from harness.managed_bootstrap import SetupTransport
    from harness.managed_transport import ManagedTransport, ManagedTransportError, _Request

    dep = discovery.deployment_for(project)
    add = domains.preview(project, "add", "github.com")
    assert domains.finish(project, add["ticket"])["revision"] == 1
    removal = domains.preview(project, "remove", "github.com")
    policy = RootPermissions(project.worktree, "workspace").with_domains(1, ["github.com"])
    box = ManagedMailbox(dep, {}, "engine", project.worktree, {}, "fixture", permissions=policy)
    box.connection_receipt = {"domain_revision": 1}
    if setup:
        native = SetupTransport(
            "/fixture/codex",
            project.worktree,
            target=policy,
            role_files={},
            executable_digest=None,
            opening_dispatch=box.opening_dispatch,
        )
        initial = "thread/start"
    else:
        native = ManagedTransport(
            "/fixture/codex",
            project.worktree,
            root_permissions=policy,
            opening_dispatch=box.opening_dispatch,
        )
        initial = "thread/resume"

    native._server = object()
    native._thread = "original"
    consumed = threading.Event()
    entered_write = threading.Event()
    confirm_contended = threading.Event()
    sent = []
    original_flock = fcntl.flock

    def observe_lock(fd, mode):
        try:
            return original_flock(fd, mode)
        except BlockingIOError:
            if mode & fcntl.LOCK_EX:
                confirm_contended.set()
            raise

    def record_write(row):
        entered_write.set()
        assert confirm_contended.wait(3)
        sent.append(row["method"])

    monkeypatch.setattr(fcntl, "flock", observe_lock)
    monkeypatch.setattr(native, "_send", record_write)
    capability = domains._capability

    def recheck(repo):
        consumed.set()
        assert entered_write.wait(3)
        return capability(repo)

    monkeypatch.setattr(domains, "_capability", recheck)

    def submit(method):
        native._submit(_Request(method, {"threadId": "original"}, "controller"))

    # If the native write wins, a confirmation cannot commit between its check
    # and send. Neither side waits for a native reply.
    with ThreadPoolExecutor(max_workers=1) as pool:
        confirmation = pool.submit(domains.finish, project, removal["ticket"])
        assert consumed.wait(3)
        submit(initial)
        assert confirmation.result(timeout=3)["revision"] == 2

    # If removal wins, even the very first native request or a later bootstrap
    # turn under the stale profile must stop before reaching the recording pipe.
    for method in (initial, "thread/settings/update", "turn/start", "turn/steer"):
        with pytest.raises(ManagedTransportError, match="domains changed before native work"):
            submit(method)
    assert sent == [initial]


def test_opening_revision_refusal_keeps_original_binding(bound_team):
    from harness.managed import DISCONNECTED, ManagedMailbox
    from harness.managed_transport import ManagedTransportError

    directory, original, _ = bound_team
    dep = SimpleNamespace(directory=directory, id="team")
    scope = RootPermissions(directory, "workspace")
    box = ManagedMailbox(
        dep, {}, "engine", directory, {}, "managed-mail:receiving", original, permissions=scope
    )
    box.thread = original.thread
    box.transport = SimpleNamespace(
        writer_for=lambda *_: "terminal", root_settings=lambda _: None, domain_profiles={}
    )
    box.connection_receipt = {"domain_revision": 1, "attempt": "old"}
    with box.connect() as db, store.transaction(db):
        db.execute(
            "UPDATE generations SET endpoint=? WHERE lineage=?", (DISCONNECTED, original.lineage)
        )
        store.event(db, "network-domains-saved", None, None, {"revision": 2, "domains": []})
    for _ in range(2):
        with pytest.raises(store.StateConflict, match="domains changed during writer admission"):
            box.admitted(original.thread, "turn")
        assert box.root is None
    with box.connect() as db:
        assert (
            db.execute(
                "SELECT endpoint FROM generations WHERE lineage=?", (original.lineage,)
            ).fetchone()[0]
            == DISCONNECTED
        )
        assert not db.execute("SELECT 1 FROM events WHERE kind='codex-writer-admitted'").fetchone()

    with (
        pytest.raises(ManagedTransportError, match="domains changed before native work"),
        box.opening_dispatch(),
    ):
        pytest.fail("stale work reached native dispatch")

    box.connection_receipt = {"domain_revision": 2, "attempt": "current"}
    box.permissions = scope.with_domains(2, [])
    box.admitted(original.thread, "new-turn")
    assert box.root == original
    with box.connect() as db, store.transaction(db):
        store.event(
            db, "network-domains-saved", None, None, {"revision": 3, "domains": ["github.com"]}
        )
    with box.opening_dispatch():
        assert box.permissions.domain_revision == 2


@pytest.mark.parametrize(
    "boundary,proof",
    [
        ("before-resume", "no-protected-write"),
        ("before-turn", "verified-family-restore"),
        ("partial-restore", None),
        ("lost-resume-reply", None),
        ("partial-send", None),
        ("turn-sent", None),
        ("metadata", None),
        ("worker-alive", None),
    ],
)
def test_recover_original_after_domain_refusal(bound_team, boundary, proof):
    from uuid import uuid4

    from test_managed_transport import Broker

    from harness import codex_compat, mail, managed
    from harness.managed_transport import ManagedTransportError, _Request

    directory, _, _ = bound_team
    dep = SimpleNamespace(directory=directory, id="team")
    with store.connect(directory, dep.id) as db:
        original = store.seats(db)[0]["spec"]
        reservation = store.reserve_launch(
            db,
            "cold",
            expected_epoch=0,
            config_digest="test",
            role_revision=original["role_revision"],
            worktree=str(directory),
            spec=original,
        )
        store.launch_attempt(db, reservation)
        thread = str(uuid4())
        store.commit_binding(
            db,
            reservation,
            parent=thread,
            endpoint=managed.DISCONNECTED,
            policy=RootPermissions(directory).binding(),
            children=[],
        )
        root = mail.Root(reservation["lineage"], reservation["epoch"], thread)
    owner = (root.lineage, root.epoch)
    spec = {"provider_build": {"version": "launch"}}
    build = {"version": "last opened"}
    receipt = {"attempt": store.new_id(), "build": build, "domain_revision": 1}
    box = managed.ManagedMailbox(dep, {}, "engine", directory, spec, "receiving", root)
    b = Broker(directory, opening_dispatch=box.opening_dispatch)
    b.thread = b._resume_id = root.thread
    box.transport, box.connection_receipt = b, receipt
    with box.connect() as db, store.transaction(db):
        store.event(
            db, "network-domains-saved", None, None, {"revision": 1, "domains": ["github.com"]}
        )
        store.event(db, "codex-writer-opening", *owner, receipt)
        children = list(map(tuple, db.execute("SELECT * FROM child_bindings")))
    if boundary not in {"before-resume", "worker-alive"}:
        b._submit(_Request("thread/resume", {"threadId": root.thread}, "controller"))
        b.native_reply(b.start_result())
        if boundary != "partial-restore":
            b.domain_profiles[root.thread] = ":read-only"
            b.family_restored()
            if boundary == "partial-send":

                def broken_send(row):
                    raise ManagedTransportError("native pipe failed")

                b._send = broken_send
                with pytest.raises(ManagedTransportError, match="pipe failed"):
                    b.terminal_request("thread/resume", {"threadId": root.thread})
            else:
                b.terminal_request("thread/resume", {"threadId": root.thread})
                if boundary != "lost-resume-reply":
                    b.native_reply(b.start_result())
                    b.drain_actions()
                if boundary == "turn-sent":
                    b.terminal_request("turn/start", {"threadId": root.thread, "input": []})
                if boundary == "metadata":
                    b.terminal_request("thread/name/set", {"threadId": root.thread, "name": "new"})
    with box.connect() as db, store.transaction(db):
        store.event(db, "network-domains-saved", None, None, {"revision": 2, "domains": []})
    with pytest.raises(ManagedTransportError, match="domains changed before native work"):
        b._submit(_Request("thread/resume", {"threadId": root.thread}, "controller"))
    # A crash here leaves the original write-ahead opening unresolved.
    with pytest.raises(store.UnresolvedEffect, match="unconfirmed"):
        codex_compat.resume_origin(dep, root, spec)
    b._server = SimpleNamespace(poll=lambda: None if boundary == "worker-alive" else 0)
    b._closing.set()
    box.disconnected()
    with box.connect() as db:
        rows = [
            json.loads(r[0])
            for r in db.execute(
                "SELECT detail FROM events WHERE kind='codex-writer-opening-refused'"
            )
        ]
        assert list(map(tuple, db.execute("SELECT * FROM child_bindings"))) == children
        assert not db.execute("SELECT 1 FROM events WHERE kind='codex-writer-admitted'").fetchone()
        profiles = domains.prior_profiles(db, {"lineage": root.lineage, "epoch": root.epoch})
    assert profiles == (
        {(root.thread, ":read-only")} if proof == "verified-family-restore" else set()
    )
    if proof is None:
        assert rows == []
        with pytest.raises(store.UnresolvedEffect, match="unconfirmed"):
            codex_compat.resume_origin(dep, root, spec)
    else:
        assert len(rows) == 1
        assert (rows[0]["attempt"], rows[0]["thread"], rows[0]["proof"]) == (
            receipt["attempt"],
            root.thread,
            proof,
        )
        assert codex_compat.resume_origin(dep, root, spec) == build
        # The proof cannot release a later opening on the same original generation.
        with box.connect() as db, store.transaction(db):
            store.event(db, "codex-writer-opening", *owner, {**receipt, "attempt": store.new_id()})
        with pytest.raises(store.UnresolvedEffect, match="unconfirmed"):
            codex_compat.resume_origin(dep, root, spec)


@pytest.mark.parametrize(
    "value",
    [
        "*.github.com",
        "github.com..",
        "https://github.com",
        "git@github.com",
        "x/y",
        "github.com:443",
        "127.0.0.1",
        "0x7f.0x1",
        "[::1]",
        "github.com\n",
        "bad-.com",
        "x..com",
        "x.com ",
        "a" * 64 + ".com",
    ],
)
def test_only_exact_dns(value):
    with pytest.raises(ValueError):
        domains.hostname(value)


@pytest.fixture
def project(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "--template=", "-q", repo], check=True)
    monkeypatch.chdir(repo)
    assert main(["init", "--template", "small-team", "--json"]) == 0
    capsys.readouterr()
    monkeypatch.setattr(domains, "_capability", lambda repo: {"entry_sha256": "a" * 64})
    return discovery.discover(repo)


def test_domain_operator_controls(project, monkeypatch, capsys):
    repo = project

    def cli(*args, code=0):
        assert (
            main(
                [
                    "domains",
                    args[0],
                    "--json",
                    *(["--"] if args[0] in {"confirm", "cancel"} else []),
                    *args[1:],
                ]
            )
            == code
        )
        return json.loads(capsys.readouterr().out)

    initial = cli("list")
    dep, key = initial["deployment"], initial["worktree_key"]
    assert initial["revision"] == 0 and initial["domains"] == []
    raw = (repo.worktree / ".harness/team.toml").read_bytes()
    session = control_stdio.Session()
    count = 0

    def send(op, **fields):
        nonlocal count
        count += 1
        return session.handle({"schema": 1, "id": str(count), "op": op, **fields})

    assert send("hello")["result"]["network_domains"]
    fields = {"deployment": dep, "worktree_key": key}
    first = send("preview-domains", **fields, action="add", hostname="GitHub.COM.")["result"]
    other = cli("add", "api.github.com")
    assert first["proposal"]["add"] == ["github.com"] and first["proposal"]["deployment"] == dep
    assert "github.com" in dashboard_forms.domain_review(first)
    assert send("confirm-domains", **fields, ticket=first["ticket"])["result"]["revision"] == 1
    assert not send("confirm-domains", **fields, ticket=first["ticket"])["ok"]
    assert not cli("confirm", other["ticket"], code=3)["ok"]
    remove = cli("remove", "github.com")
    assert cli("cancel", remove["ticket"])["state"] == "cancelled"
    assert cli("list")["domains"] == ["github.com"]
    stale = cli("remove", "github.com")
    monkeypatch.setattr(domains, "_capability", lambda repo: {"entry_sha256": "b" * 64})
    assert not cli("confirm", stale["ticket"], code=3)["ok"]
    removal = cli("remove", "github.com")
    assert cli("confirm", removal["ticket"])["revision"] == 2
    assert (repo.worktree / ".harness/team.toml").read_bytes() == raw
    assert send("list-domains", **fields)["result"]["domains"] == []


def test_copyable_domain_tickets_with_option_prefix(project, monkeypatch, capsys):
    tickets = iter(("-" + "a" * 42, "-" + "b" * 42))
    monkeypatch.setattr(domains.secrets, "token_urlsafe", lambda _: next(tickets))
    for verb in ("cancel", "confirm"):
        assert main(["domains", "add", "github.com"]) == 0
        line = next(
            line
            for line in capsys.readouterr().out.splitlines()
            if f"harness domains {verb} -- -" in line
        )
        ticket = line.split()[-1]
        assert main(["domains", verb, "--json", "--", ticket]) == 0
        assert json.loads(capsys.readouterr().out)["ok"]
        assert main(["domains", verb, "--json", "--", ticket]) == 3
        capsys.readouterr()


def test_linked_and_second_team(project, tmp_path, monkeypatch, capsys):
    tree = project.worktree
    subprocess.run(["git", "-C", tree, "add", ".harness"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            tree,
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "template",
        ],
        check=True,
    )
    linked = tmp_path / "linked"
    subprocess.run(["git", "-C", tree, "worktree", "add", "--detach", "-q", linked], check=True)
    other = tmp_path / "other"
    subprocess.run(["git", "init", "--template=", "-q", other], check=True)
    monkeypatch.chdir(other)
    assert main(["init", "--template", "small-team", "--json"]) == 0
    ticket = domains.preview(project, "add", "github.com")["ticket"]
    for checkout in (other, linked):
        with pytest.raises(store.StateConflict):
            domains.finish(discovery.discover(checkout), ticket)
    domains.finish(project, ticket)
    assert domains.inspect(discovery.discover(linked))["domains"] == ["github.com"]
    assert domains.inspect(discovery.discover(other))["domains"] == []
    assert teams.worktree_key(tree) != teams.worktree_key(linked)
    rules = tree / ".codex" / "rules"
    rules.mkdir(parents=True, exist_ok=True)
    rule = rules / "trusted.rules"
    rule.write_text('network_rule(host="github.com", protocol="https", decision="allow")')
    review = domains.preview(project, "remove", "github.com")
    assert "https github.com allow" in review["proposal"]["project_rule_files"][0]
    rule.write_text('network_rule(host="api.github.com", protocol="https", decision="allow")')
    with pytest.raises(store.StateConflict):
        domains.finish(project, review["ticket"])


def test_scoped_grants_do_not_change_other_permissions(tmp_path):
    scope = RootPermissions(tmp_path, "workspace")
    before = scope._workspace_scope()["config"]["permissions"][scope.name]
    edited = scope.with_domains(1, ["github.com"])
    after = edited._workspace_scope()["config"]["permissions"][edited.name]
    assert after["filesystem"] == before["filesystem"]
    assert after["network"]["domains"] == {"github.com": "allow"}
    assert not after["network"]["allow_local_binding"]
    assert edited.binding() == scope.binding()
    removed = scope.with_domains(2, [], [("child", edited.name)])
    assert removed.name != edited.name and removed.original_profile("child", edited.name)
    assert not removed.original_profile("other", edited.name)
    assert removed._workspace_scope()["config"]["permissions"][removed.name] == before
    ro = RootPermissions(tmp_path)
    assert ro.with_domains(1, ["github.com"]) == ro


def test_actor_status_checks_writer_and_keeps_last_admission(bound_team, monkeypatch):
    from types import SimpleNamespace

    directory, root, _ = bound_team
    dep = SimpleNamespace(id="team", directory=directory)
    with store.connect(directory, "team") as db:
        endpoint = db.execute(
            "SELECT endpoint FROM generations WHERE lineage=? AND epoch=?",
            (root.lineage, root.epoch),
        ).fetchone()[0]
        detail = dict(
            attempt="old",
            build={"version": "0.174.0"},
            thread=root.thread,
            endpoint=endpoint,
            domain_revision=3,
            domain_profiles={root.thread: "workspace_domains_3"},
        )
        store.event(db, "codex-writer-admitted", root.lineage, root.epoch, detail)
        monkeypatch.setattr(domains.presence, "writer_connected", lambda *a: True)

        def actor():
            return next(a for a in domains._actors(db, dep, 4) if a["actor"] == root.thread)

        assert actor()["status"] == "pending" and actor()["effective_revision"] == 3
        store.event(
            db,
            "codex-writer-admitted",
            root.lineage,
            root.epoch,
            {**detail, "attempt": "new", "build": {"version": "0.175.0"}, "domain_profiles": {}},
        )
        assert actor()["effective_revision"] is None and actor()["last_verified_revision"] == 3
        store.event(
            db,
            "codex-writer-admitted",
            root.lineage,
            root.epoch,
            {
                **detail,
                "attempt": "third",
                "build": {"version": "0.175.0"},
                "domain_revision": 4,
                "domain_profiles": {root.thread: "workspace_domains_4"},
            },
        )
        assert actor()["status"] == "effective" and actor()["effective_revision"] == 4
        monkeypatch.setattr(domains.presence, "writer_connected", lambda *a: False)
        assert actor()["effective_revision"] is None and actor()["last_verified_revision"] == 4


def test_passive_actor_readback_and_invalidation(bound_team, monkeypatch):
    from types import SimpleNamespace

    from harness import codex_downgrade

    directory, root, _ = bound_team

    def connect():
        return store.connect(directory, "team")

    scope = RootPermissions(directory, "scope").with_domains(1, ["github.com"])
    mailbox = SimpleNamespace(
        root=root,
        connection_receipt={"attempt": "A"},
        permissions=scope,
        worktree=directory,
        endpoint="fixture",
        connect=connect,
    )
    detail = dict(
        attempt="A",
        build={"version": "0.175.0"},
        thread=root.thread,
        endpoint="fixture",
        domain_revision=1,
        domain_profiles={root.thread: scope.name},
    )
    with connect() as db:
        for revision, hosts in [(1, ["github.com"]), (2, [])]:
            store.event(db, domains._POLICY, None, None, {"revision": revision, "domains": hosts})
        store.event(db, "codex-writer-admitted", root.lineage, root.epoch, detail)
        child = db.execute(
            "SELECT child FROM child_bindings WHERE parent=? LIMIT 1", (root.thread,)
        ).fetchone()[0]
    monkeypatch.setattr(domains.presence, "writer_connected", lambda *a: True)

    def snapshot():
        with connect() as db:
            return {a["actor"]: a for a in domains._actors(db, SimpleNamespace(id="team"), 2)}

    def event(actor, method):
        domains.observe_actor(
            mailbox,
            {
                "method": method,
                "params": {"threadId": actor, "turn": {"id": "one", "status": "completed"}},
            },
        )

    assert snapshot()[root.thread]["retained_after_removal"] == ["github.com"]
    event(root.thread, "thread/settings/updated")
    assert snapshot()[root.thread]["effective_revision"] is None
    assert snapshot()[root.thread]["last_verified_revision"] == 1
    context = dict(
        turn_id="one",
        approval_policy="on-request",
        active_permission_profile={"id": ":read-only"},
        sandbox_policy={"type": "read-only"},
    )
    monkeypatch.setattr(codex_downgrade, "saved_context", lambda actor: context)
    event(child, "turn/completed")
    assert snapshot()[child]["status"] == "unavailable"
    event("unknown", "turn/completed")
    assert "unknown" not in snapshot()
    context["turn_id"] = "different"
    event(child, "turn/completed")
    assert snapshot()[child]["status"] == "pending"


def test_completed_workspace_turns_across_domain_revisions(bound_team, monkeypatch):
    from types import SimpleNamespace

    from harness import codex_downgrade

    directory, root, _ = bound_team

    def connect():
        return store.connect(directory, "team")

    base = RootPermissions(directory, "workspace")
    mailbox = SimpleNamespace(root=root, endpoint="fixture", worktree=directory, connect=connect)
    contexts = {}
    monkeypatch.setattr(codex_downgrade, "saved_context", contexts.__getitem__)
    monkeypatch.setattr(domains.presence, "writer_connected", lambda *args: True)
    with connect() as db:
        child = db.execute(
            "SELECT child FROM child_bindings WHERE parent=? LIMIT 1", (root.thread,)
        ).fetchone()[0]

    def save(revision, names):
        with connect() as db:
            store.event(db, domains._POLICY, None, None, dict(revision=revision, domains=names))

    def admit(revision, names):
        mailbox.permissions = base.with_domains(revision, names)
        mailbox.connection_receipt = dict(
            attempt=f"writer-{revision}",
            thread=root.thread,
            endpoint="fixture",
            build={"version": "0.175.0"},
            domain_revision=revision,
            domain_profiles={},
        )
        with connect() as db:
            store.event(
                db, "codex-writer-admitted", root.lineage, root.epoch, mailbox.connection_receipt
            )

    def view(actor):
        with connect() as db:
            actors = domains._actors(
                db, SimpleNamespace(id="team"), domains.desired(db)["revision"]
            )
        return next(row for row in actors if row["actor"] == actor)

    def complete(actor, turn_id, *, sandbox_changes=None, context_changes=None):
        sandbox = dict(
            type="workspace-write",
            network_access=bool(mailbox.permissions.domain_names),
            exclude_slash_tmp=True,
            exclude_tmpdir_env_var=True,
        )
        sandbox.update(sandbox_changes or {})
        contexts[actor] = dict(
            cwd=str(directory),
            turn_id=turn_id,
            approval_policy="on-request",
            active_permission_profile={"id": mailbox.permissions.name, "extends": ":read-only"},
            sandbox_policy=sandbox,
        )
        contexts[actor].update(context_changes or {})
        domains.observe_actor(
            mailbox,
            {
                "method": "turn/completed",
                "params": {"threadId": actor, "turn": {"id": turn_id, "status": "completed"}},
            },
        )
        return view(actor)

    for revision, names in [(1, ["github.com"]), (2, []), (3, ["github.com"])]:
        save(revision, names)
        if revision == 2:
            for actor in (root.thread, child):
                previous = complete(actor, "still-on-first-writer")
                assert previous["status"] == "pending" and previous["effective_revision"] == 1
                assert previous["retained_after_removal"] == ["github.com"]
        admit(revision, names)
        for actor in (root.thread, child):
            assert view(actor)["effective_revision"] is None
            for turn in ("first", "subsequent"):
                after = complete(actor, f"{actor}-{revision}-{turn}")
                assert after["effective_revision"] == revision and after["status"] == "effective"
                assert after["observation_attempt"] == f"writer-{revision}"
                assert (
                    after["last_verified_domains"] == names
                    and after["retained_after_removal"] == []
                )

    for changes in [
        {"writable_roots": None},
        {"writable_roots": [str(directory.parent)]},
        {"writableRoots": [str(directory.parent)]},
        {"type": "external-sandbox"},
        {"network_access": False},
        {"exclude_slash_tmp": False},
    ]:
        after = complete(child, "contradiction", sandbox_changes=changes)
        assert after["effective_revision"] is None and after["last_verified_revision"] == 3
    for changes in [
        {"cwd": str(directory.parent)},
        {"runtime_workspace_roots": [str(directory.parent)]},
        {"turn_id": "stale"},
        {"approval_policy": "never"},
        {"active_permission_profile": {"id": "unrelated"}},
    ]:
        assert (
            complete(root.thread, "mismatch", context_changes=changes)["effective_revision"] is None
        )

    # A development grant has additional required writable roots. Omission cannot prove them.
    mailbox.permissions = RootPermissions(directory, "development", development=True).with_domains(
        3, ["github.com"]
    )
    assert (
        complete(child, "dev", context_changes={"approvals_reviewer": "auto_review"})[
            "effective_revision"
        ]
        is None
    )
