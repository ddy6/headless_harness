import json
import subprocess

import pytest

from harness import discovery, domains, store
from harness import repository_access as access
from harness.cli import main
from harness.managed_policy import RootPermissions


@pytest.fixture
def project(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    path = tmp_path / "checkout"
    subprocess.run(["git", "init", "--template=", "-q", path], check=True)
    monkeypatch.chdir(path)
    assert main(["init", "--template", "small-team", "--json"]) == 0
    capsys.readouterr()
    monkeypatch.setattr(domains, "_capability", lambda repo: {"entry_sha256": "a" * 64})
    return discovery.discover(path)


def test_private_seat_default_roundtrip(project):
    before = (project.worktree / ".harness/team.toml").read_bytes()
    first = access.preview(project, "engine", "workspace-write", ["github.com"])
    competing = access.preview(project, "engine", "workspace-write", ["api.github.com"])
    with pytest.raises(store.StateConflict, match="another target"):
        access.finish(project, "review", first["ticket"])
    assert access.finish(project, "engine", first["ticket"])["revision"] == 1
    assert access.inspect(project, "engine")["next_launch"]["domains"] == ["github.com"]
    assert access.inspect(project, "review")["default"] is None
    with pytest.raises(store.StateConflict, match="consumed"):
        access.finish(project, "engine", first["ticket"])
    with pytest.raises(store.StateConflict, match="changed"):
        access.finish(project, "engine", competing["ticket"])
    cancelled = access.preview(project, "engine", "reset")
    assert (
        access.finish(project, "engine", cancelled["ticket"], cancel=True)["state"] == "cancelled"
    )
    reset = access.preview(project, "engine", "reset")
    assert access.finish(project, "engine", reset["ticket"])["revision"] == 2
    assert access.inspect(project, "engine")["next_launch"]["mode"] == "read-only"
    assert (project.worktree / ".harness/team.toml").read_bytes() == before


def test_remote_transport_and_child_scope(project):
    git = ["git", "-C", str(project.worktree)]
    subprocess.run(
        [*git, "remote", "add", "origin", "https://fixture:value@github.com/org/repo"], check=True
    )
    subprocess.run(
        [*git, "remote", "set-url", "--push", "origin", "git@example.test:org/repo"], check=True
    )
    view = access.inspect(project, "engine")
    routes = view["topology"]["remotes"]["origin"]
    assert routes["fetch"][0]["github_https"] and routes["push"][0]["transport"] == "ssh"
    assert "fixture:value" not in json.dumps(view)
    base = RootPermissions.for_generation(
        project.worktree, {"lineage": "test", "epoch": 1}, {"managed_workspace_write": True}
    )
    root = base.for_seat({"mode": "workspace-write", "domains": ["api.github.com"], "revision": 1})
    assert root.child_scope == base
    assert root._workspace_scope()["config"]["permissions"][root.name]["network"]["domains"] == {
        "api.github.com": "allow"
    }
    assert base._workspace_scope()["config"]["permissions"][base.name]["network"] == {
        "enabled": False
    }
    with pytest.raises(ValueError):
        access.preview(project, "engine", "workspace-write", ["*.github.com"])


@pytest.fixture
def historical_opening(project, tmp_path, monkeypatch):
    import hashlib
    import os
    import sqlite3
    import uuid

    from harness import codex_compat, managed, terminal_open

    home = tmp_path / "native"
    logs = home / "sessions"
    logs.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(home))
    root, child, attempt = [str(uuid.uuid4()) for _ in range(3)]
    family = {}
    index = sqlite3.connect(home / "state_5.sqlite")
    index.execute("CREATE TABLE threads(id, rollout_path, archived)")
    index.execute("CREATE TABLE thread_spawn_edges(parent_thread_id,child_thread_id,status)")
    index.execute("INSERT INTO thread_spawn_edges VALUES(?,?,'open')", (root, child))
    for role, actor in (("root", root), ("reviewer", child)):
        source = (
            "cli" if actor == root else {"subagent": {"thread_spawn": {"parent_thread_id": root}}}
        )
        context = dict.fromkeys(
            (
                "model",
                "effort",
                "serviceTier",
                "service_tier",
                "approvals_reviewer",
                "active_permission_profile",
            )
        )
        context["turn_id"] = str(uuid.uuid4())
        boundary = {
            "type": "task_complete",
            "turn_id": context["turn_id"],
            "timestamp": "2026-01-01T00:00:00Z",
        }
        events = [
            {"type": "session_meta", "payload": {"id": actor, "source": source}},
            {"type": "turn_context", "payload": context},
            {"type": "event_msg", "timestamp": boundary["timestamp"], "payload": boundary},
        ]
        log = logs / ("rollout-" + actor + ".jsonl")
        log.write_text("".join(json.dumps(e) + "\n" for e in events))
        index.execute("INSERT INTO threads VALUES(?,?,0)", (actor, str(log)))
        family[role] = {
            "id": actor,
            "parent": root if actor != root else None,
            "context": context,
            "archived": False,
            "boundary": boundary,
        }
    index.commit()
    index.close()
    dep = discovery.deployment_for(project)
    build = {"version": "0.175.0", "entry_sha256": "a" * 64}
    with store.connect(dep.directory, dep.id) as db:
        reservation = store.reserve_launch(
            db,
            "engine",
            expected_epoch=0,
            config_digest="fixture",
            role_revision="fixture",
            worktree=str(project.worktree),
        )
        store.launch_attempt(db, reservation)
        store.commit_binding(
            db,
            reservation,
            parent=root,
            endpoint=managed.DISCONNECTED,
            policy={"profile": ":read-only"},
            children=[],
        )
        lineage, epoch = reservation["lineage"], reservation["epoch"]
        journal = []
        for kind, detail in [
            ("codex-writer-admitted", {"attempt": "prior", "thread": root, "build": build}),
            ("managed-role-title", {}),
            ("managed-disconnected", {}),
            ("codex-writer-opening", {"attempt": attempt, "build": build, "domain_revision": 0}),
        ]:
            store.event(db, kind, lineage, epoch, detail)
            seq = db.execute("SELECT max(seq) FROM events").fetchone()[0]
            journal.append({"kind": kind, "seq": seq, "attempt": detail.get("attempt")})
        with pytest.raises(store.UnresolvedEffect, match="unconfirmed"):
            codex_compat.check_opening(db, (lineage, epoch), root)
    token = "a" * 32
    directory = terminal_open._paths(dep, "engine")
    worker = {
        "pid": 2147483600,
        "tty": "/dev/ttys007",
        "server_pid": 2147483601,
        "finished": True,
        "session": "harness-" + store.fingerprint("engine")[:12] + "-" + token[:12],
    }
    terminal_open._write(
        directory / (token + ".worker"),
        {"pid": worker["pid"], "token": token, "finished": True, "tty": worker["tty"]},
    )
    state = {
        "seat": {
            "lineage": lineage,
            "epoch": epoch,
            "native_thread": root,
            "alias": "engine",
            "phase": "active",
            "binding": "verified",
            "mail_channel": "disconnected",
            "unresolved_effect_count": 0,
        },
        "deployment": dep.id,
        "jobs": 0,
        "ledger": {"jobs": {}, "waits": {}, "effects": {}, "outstanding_claims": 0},
        "native": family,
        "saved": {},
        "last_admission": {"event": journal[0]["seq"]},
        "original_worker": worker,
        "original_pids_now": [],
        "tmux": {"matching_client_ttys": [], "exit": 1, "diagnostic": "no server running"},
    }
    t1, t2, t3 = ["2026-01-01T00:0" + str(i) + ":00+00:00" for i in range(3)]
    packet = {
        "before": {**state, "as_of": t1},
        "settled": {**state, "as_of": t3},
        "closed": {
            "state": {**state, "as_of": t3},
            "events": journal,
            "stock_optional_update": {
                "skip_sent": False,
                "model_input_sent": False,
                "admission_turn_sent": False,
                "installed": build["version"],
                "offered": "0.177.0",
                "visible": [
                    "Update available · 0.175.0 → 0.177.0",
                    "2. Skip",
                    "3. Skip until next version",
                    "enter continue · esc skip",
                ],
            },
        },
        "intent": {
            "before": t2,
            "preview": {
                "generation": [lineage, epoch, root],
                "action": "resume",
                "worktree": str(project.worktree),
                "alias": "engine",
                "deployment": dep.id,
                "candidate_build": build,
            },
        },
    }
    packet["updater"] = {
        "stock_lines": packet["closed"]["stock_optional_update"]["visible"],
        "root": [lineage, epoch, root],
        "events_while_prompt": journal,
        "worker": {"token": token, "pid": worker["pid"], "tty": worker["tty"]},
        "physical": {"server": [2147483599], "frontend": [2147483598]},
    }
    packet["native_calls"] = {
        "physical_server_pid": 2147483599,
        "native_process_uuid": f"pid:2147483599:{uuid.uuid4()}",
        "physical_frontend_pid": 2147483598,
        "worker_pid": worker["pid"],
        "both_direct_children": True,
        "frontend_resume_root": root,
        "frontend_worktree": str(project.worktree),
        "entry_sha256": build["entry_sha256"],
        "request_counts": {"initialize": 1, "thread/resume": 3},
        "request_headers": [
            dict(method="initialize", connection=0, request=1),
            *(
                dict(method="thread/resume", connection=0, request=i, thread=actor)
                for i, actor in enumerate((root, child, child), 2)
            ),
        ],
        "original_thread_resumes": [
            dict(
                actor=role,
                thread=family[role]["id"],
                connection=0,
                request=i,
                active_turn_present=False,
                active_turn_id="None",
                active_turn_status="None",
            )
            for i, role in enumerate(("root", "reviewer", "reviewer"), 2)
        ],
    }
    evidence = tmp_path / "original.json"

    def save():
        evidence.write_text(json.dumps(packet))
        os.chmod(evidence, 0o600)
        return hashlib.sha256(evidence.read_bytes()).hexdigest()

    return packet, evidence, save


def test_opening_reconciliation_keeps_original_attempt(project, historical_opening, tmp_path):
    import sqlite3

    from harness import codex_compat, opening_recovery

    packet, evidence, save = historical_opening
    home = tmp_path / "native"
    dep = discovery.deployment_for(project)
    lineage, epoch, root = packet["updater"]["root"]
    attempt = packet["closed"]["events"][-1]["attempt"]
    build = packet["intent"]["preview"]["candidate_build"]
    digest = save()
    original = opening_recovery.reconcile(project, "engine", evidence, digest, False)
    assert original["attempt"] == attempt
    with sqlite3.connect(home / "state_5.sqlite") as index:
        index.execute("INSERT INTO thread_spawn_edges VALUES(?,?,'open')", (root, "unaccounted"))
    with pytest.raises(store.UnresolvedEffect, match="unaccounted"):
        opening_recovery.reconcile(project, "engine", evidence, digest, True)
    with sqlite3.connect(home / "state_5.sqlite") as index:
        index.execute("DELETE FROM thread_spawn_edges WHERE child_thread_id='unaccounted'")
    assert (
        opening_recovery.reconcile(project, "engine", evidence, digest, True)["state"]
        == "reconciled"
    )
    with store.connect(dep.directory, dep.id) as db:
        codex_compat.check_opening(db, (lineage, epoch), root)
        store.event(
            db,
            "codex-writer-opening",
            lineage,
            epoch,
            {"attempt": "new", "build": build, "domain_revision": 0},
        )
        with pytest.raises(store.UnresolvedEffect, match="unconfirmed"):
            codex_compat.check_opening(db, (lineage, epoch), root)


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "empty",
        "duplicate",
        "two",
        "server",
        "worker",
        "tmux",
        "foreign",
        "unknown",
        "live",
        "tty",
        "active",
        "busy-child",
        "unknown-status",
        "lost-repeat",
        "duplicate-reply",
        "foreign-request",
        "wrong-actor",
        "mixed",
        "missing-header",
        "wrong-root",
        "wrong-build",
        "unknown-parent",
        "empty-process-id",
        "missing-prompt",
        "same-version",
        "empty-offer",
        "wrong-version",
        "contradictory-visible",
        "settings",
        "protected",
        "foreign-attempt",
    ],
)
def test_unproven_opening_never_releases_guard(project, historical_opening, fault):
    import os

    from harness import codex_compat, opening_recovery

    packet, evidence, save = historical_opening
    observed = packet["updater"]
    lineage, epoch, root = observed["root"]
    physical = observed["physical"]
    calls = packet["native_calls"]
    replies = calls["original_thread_resumes"]
    front = calls["physical_frontend_pid"]
    replacements = {
        "server": physical["server"][0],
        "worker": observed["worker"]["pid"],
        "tmux": packet["settled"]["original_worker"]["server_pid"],
        "live": os.getpid(),
    }
    if fault in replacements:
        calls["physical_frontend_pid"] = replacements[fault]
        physical["frontend"] = [replacements[fault]]
    elif fault == "missing":
        del physical["frontend"]
    elif fault == "empty":
        physical["frontend"] = []
    elif fault == "duplicate":
        physical["frontend"].append(front)
    elif fault == "two":
        physical["frontend"].append(front - 1)
    elif fault == "foreign":
        physical["frontend"] = [front - 1]
    elif fault == "unknown":
        del calls["physical_frontend_pid"]
    elif fault == "tty":
        observed["worker"]["tty"] = "/dev/ttys008"
    elif fault == "active":
        replies[0]["active_turn_status"] = "running"
    elif fault == "busy-child":
        replies[-1]["active_turn_present"] = True
    elif fault == "unknown-status":
        del replies[-1]["active_turn_status"]
    elif fault == "lost-repeat":
        replies.pop()
    elif fault == "duplicate-reply":
        replies[-1] = replies[-2]
    elif fault == "foreign-request":
        replies[0]["connection"] = 1
    elif fault == "wrong-actor":
        replies[-1]["actor"] = "root"
    elif fault == "mixed":
        packet["qualified_receiver"] = {}
    elif fault == "missing-header":
        calls["request_headers"].pop()
    elif fault == "wrong-root":
        calls["frontend_resume_root"] = "foreign"
    elif fault == "wrong-build":
        calls["entry_sha256"] = "f" * 64
    elif fault == "unknown-parent":
        del calls["both_direct_children"]
    elif fault == "empty-process-id":
        calls["native_process_uuid"] = "pid:2147483599:"
    elif fault == "missing-prompt":
        observed["stock_lines"] = []
    elif fault in ("same-version", "empty-offer", "wrong-version"):
        packet["closed"]["stock_optional_update"]["offered"] = {
            "same-version": "0.175.0",
            "empty-offer": "",
            "wrong-version": "0.177.1",
        }[fault]
    elif fault == "contradictory-visible":
        observed["stock_lines"].reverse()
    elif fault in ("settings", "protected"):
        method = "turn/start" if fault == "protected" else "thread/settings/update"
        calls["request_counts"][method] = 1
        calls["request_headers"].append(dict(method=method, connection=0, request=5))
    else:
        packet["closed"]["events"][-1]["attempt"] = "foreign"
    digest = save()
    dep = discovery.deployment_for(project)
    for apply in (False, True):
        with pytest.raises(store.UnresolvedEffect):
            opening_recovery.reconcile(project, "engine", evidence, digest, apply)
        with store.connect(dep.directory, dep.id) as db:
            assert not db.execute(
                "SELECT 1 FROM events WHERE kind='codex-writer-opening-reconciled'"
            ).fetchone()
            with pytest.raises(store.UnresolvedEffect, match="unconfirmed"):
                codex_compat.check_opening(db, (lineage, epoch), root)


def test_opening_interruption_and_concurrent_apply(project, historical_opening, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from harness import managed, opening_recovery

    packet, evidence, save = historical_opening
    digest = save()
    dep = discovery.deployment_for(project)
    lineage = packet["updater"]["root"][0]

    def apply():
        return opening_recovery.reconcile(project, "engine", evidence, digest, True)["state"]

    with managed.seat_lock(dep.directory, lineage), pytest.raises(store.StateConflict):
        apply()
    event = store.event

    def interrupt(*args, **kwargs):
        event(*args, **kwargs)
        raise RuntimeError("simulated interruption")

    with monkeypatch.context() as patch:
        patch.setattr(store, "event", interrupt)
        with pytest.raises(RuntimeError, match="interruption"):
            apply()
    assert (
        opening_recovery.reconcile(project, "engine", evidence, digest, False)["state"]
        == "verified"
    )
    ready = Barrier(2)

    def compete(_):
        ready.wait(timeout=10)
        try:
            return apply()
        except (store.UnresolvedEffect, store.StateConflict):
            return "held"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(compete, range(2))) == ["held", "reconciled"]
    with pytest.raises(store.UnresolvedEffect):
        apply()
    with store.connect(dep.directory, dep.id) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM events WHERE kind='codex-writer-opening-reconciled'"
            ).fetchone()[0]
            == 1
        )


@pytest.mark.parametrize(
    "outcome,proof,eligible",
    [
        ("timeout-before-connect", "no-protected-write", True),
        ("exit-before-connect", "verified-family-restore", True),
        ("timeout-before-connect", "uncertain", False),
        ("connected", "no-protected-write", False),
    ],
)
def test_modern_frontend_disposition(project, outcome, proof, eligible):
    from harness import codex_compat

    dep = discovery.deployment_for(project)
    with store.connect(dep.directory, dep.id) as db:
        r = store.reserve_launch(
            db,
            "engine",
            expected_epoch=0,
            config_digest="c",
            role_revision="r",
            worktree=str(project.worktree),
        )
        key = (r["lineage"], r["epoch"])
        opening = {
            "attempt": "attempt",
            "domain_revision": 0,
            "build": {"entry_sha256": "c" * 64},
            "writer_pid": 320,
            "thread": "root",
        }
        store.event(db, "codex-writer-opening", *key, opening)
        refusal = {
            **opening,
            "selected_revision": 0,
            "proof": proof,
            "frontend_stop": {"reason": outcome, "pid": 321, "server_pid": 322, "exit_code": -15},
        }
        store.event(db, "codex-writer-opening-refused", *key, refusal)
        if eligible:
            codex_compat.check_opening(db, key, "root")
            store.event(db, "codex-writer-opening-refused", *key, {**refusal, "writer_pid": 999})
        with pytest.raises(store.UnresolvedEffect):
            codex_compat.check_opening(db, key, "root")


def test_preconnect_wait_requires_an_identified_foreground_frontend(monkeypatch, tmp_path):
    import os
    from types import SimpleNamespace

    from harness.managed_transport import ManagedTransport

    transport = ManagedTransport("/fixture/codex", tmp_path, executable_digest="a" * 64)
    transport._tui = SimpleNamespace(pid=777, poll=lambda: None)
    monkeypatch.setattr(os, "isatty", lambda fd: True)
    monkeypatch.setattr(os, "getsid", lambda pid: 55)
    monkeypatch.setattr(os, "getpgid", lambda pid: 77)
    monkeypatch.setattr(os, "tcgetpgrp", lambda fd: 77)
    assert transport._interactive_frontend_waiting()
    monkeypatch.setattr(os, "tcgetpgrp", lambda fd: 78)
    assert not transport._interactive_frontend_waiting()
    transport.executable_digest = None
    assert not transport._interactive_frontend_waiting()


@pytest.mark.parametrize(
    "mode,hosts",
    [("git-sync", []), ("development", ["github.com"]), ("development", ["api.github.com"])],
)
def test_first_launch_declares_both_scopes(project, mode, hosts):
    from harness.managed_bootstrap import SetupTransport

    (project.worktree / ".harness-scratch").mkdir(mode=0o700, exist_ok=True)
    (project.worktree / ".harness-scratch/tmp").mkdir(mode=0o700, exist_ok=True)
    base = RootPermissions.for_generation(
        project.worktree,
        {"lineage": "test", "epoch": 1},
        {"managed_workspace_write": True},
        development=True,
    )
    root = base.for_seat({"mode": mode, "domains": hosts, "revision": 1})
    setup = SetupTransport(
        "/mock/codex", project.worktree, target=root, role_files={}, executable_digest="a" * 64
    )
    config = setup.permission_params({})["config"]
    assert root.child_scope == base and root.name != base.name
    assert config["permissions"] == {
        **base.start_params({})["config"]["permissions"],
        **root.start_params({})["config"]["permissions"],
    }
    assert set(config["permissions"][base.name]["network"]["domains"]) == {"localhost", "127.0.0.1"}
    assert set(config["permissions"][root.name]["network"]["domains"]) == {
        "localhost",
        "127.0.0.1",
        *hosts,
    }


def test_single_reviewer_recovery_requires_complete_ordered_receiver():
    from harness.opening_recovery import _legacy_trace

    methods = "initialize config/read configRequirements/read model/list thread/list thread/turns/list thread/turns/list thread/read thread/resume thread/turns/list thread/read thread/resume thread/list".split()
    headers = [
        dict(request=i, connection=0, method=m, row=10 * i) for i, m in enumerate(methods, 1)
    ]
    root = dict(thread="root", connection=0, request=9, row=95)
    child = dict(
        thread="reviewer",
        connection=0,
        request=12,
        row=125,
        active_turn_present="false",
        active_turn_id="None",
        active_turn_status="None",
    )
    trace = dict(
        request_headers=headers,
        observed_root_spans=[root],
        observed_resume_responses=[child],
        actual_raw_root_reply_captured=False,
    )
    _legacy_trace(trace, "root", "reviewer")
    for change in [
        dict(request_headers=headers[:-1]),
        dict(request_headers=headers + [dict(headers[-1], method="turn/start")]),
        dict(observed_root_spans=[]),
        dict(observed_root_spans=[dict(root, thread="other")]),
        dict(observed_root_spans=[dict(root, row=101)]),
        dict(observed_resume_responses=[dict(child, connection=1)]),
        dict(observed_resume_responses=[dict(child, active_turn_present=True)]),
        dict(observed_resume_responses=[dict(child, row=131)]),
        dict(observed_resume_responses=[child, child]),
    ]:
        with pytest.raises(store.UnresolvedEffect):
            _legacy_trace({**trace, **change}, "root", "reviewer")


def test_review_shows_resolved_access_and_hosts(monkeypatch):
    from harness import dashboard_terminal as terminal

    settings = {"Workspace access": "development", "Seat HTTPS hosts": "api.github.com"}
    pin = dict(
        deployment="d",
        generation=None,
        config_worktree=["/repo"],
        target=["/repo"],
        settings=settings,
    )
    monkeypatch.setattr(terminal, "describe", lambda *a, **kw: dict(action="launch", pin=pin))
    review = terminal.review(None, ("d", "key"), "engine", base={}, team="team")
    assert review.proposal["seat_https_hosts"] == "api.github.com"
    assert review.proposal["access"] == "development"
    assert terminal.browser_preview(review)["details"].items() >= settings.items()


def test_review_separates_attached_cold_narrowed_and_future_access(monkeypatch):
    from harness import dashboard_terminal as terminal
    from harness import terminal_open as opener

    enrolled = dict(mode="git-sync", domains=["github.com"], revision=1)
    requested = dict(mode="development", domains=["api.github.com"], revision=2)
    row = dict(
        spec=dict(repository_access=enrolled, managed_workspace_write=True),
        policy='{"development": true}',
        native_thread="root",
        endpoint="writer",
    )
    admitted = dict(
        thread="root", endpoint="writer", build={"version": "0.177.1"}, repository_access=enrolled
    )
    saved = dict(revision=3, default=dict(mode="workspace-write", domains=[]))

    def check(action, mode, hosts):
        settings = opener._display_settings(row["spec"])
        opener._existing_access(settings, row, action, admitted, saved)
        pin = dict(
            deployment="d",
            generation=["lineage", 1, "root"],
            config_worktree=["/repo"],
            target=["/repo"],
            settings=settings,
        )
        monkeypatch.setattr(terminal, "describe", lambda *a, **kw: dict(action=action, pin=pin))
        review = terminal.review(None, ("d", "key"), "engine", base={}, team="team")
        assert review.proposal["access"] == (None if mode == "Unavailable" else mode)
        assert review.proposal["seat_https_hosts"] == hosts
        assert (
            review.proposal["saved_launch_default"]
            == "workspace-write · seat HTTPS hosts none · revision 3"
        )
        if row.get("root_permission"):
            assert review.proposal["root_permission"] == settings["Root permission"]
        assert terminal.browser_preview(review)["details"].items() >= settings.items()

    check("resume", "git-sync", "github.com")
    row["permission_request"] = dict(mode="development", repository_access=requested)
    check("reattach", "git-sync", "github.com")
    check("resume", "development", "api.github.com")
    admitted["endpoint"] = "stale"
    check("reattach", "Unavailable", "Unavailable")
    admitted["endpoint"] = "writer"
    row["root_permission"] = dict(
        mode="read-only", state="pending", effective="dev", requested=":read-only"
    )
    check("reattach", "git-sync", "github.com")
    check("resume", "read-only", "none")
    row["root_permission"].update(mode="enrolled", effective=":read-only", requested="dev")
    check("reattach", "read-only", "none")
    check("resume", "development", "api.github.com")


def test_web_review_names_current_generation_only_for_adoption(project):
    from harness import dashboard_forms

    view = access.inspect(project, "engine")
    view["active"] = {"generation": ["original", 7, "root"]}

    def review(operation):
        proposal = dict(operation=operation, before=view, after=view["next_launch"])
        return dashboard_forms.seat_access(view, review=dict(proposal=proposal, ticket="ticket"))

    adopt = review("adopt")
    assert "Current generation original · epoch 7 · root" in adopt
    assert "Request on next reconnect" in adopt and "Proposed default" not in adopt
    assert "Proposed default" in review("development")
    assert "Reset the next launch" in review("reset")
