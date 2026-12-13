import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from harness import codex_compat as compat
from harness import codex_downgrade, store
from harness import managed_bootstrap as boot
from harness.managed_policy import RootPermissions
from harness.managed_transport import ManagedTransport, ManagedTransportError


def build(path, version, payload):
    path.write_bytes(payload)
    path.chmod(0o700)
    return {
        "entry": str(path.resolve()),
        "entry_sha256": hashlib.sha256(payload).hexdigest(),
        "launcher": str(path),
        "version": version,
        "adapter": "codex-v1",
    }


def test_receipts_follow_actual_bytes_and_operations(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    calls = []

    def probe(directory, source, candidate, model, effort, mode, operations, sample):
        calls.append((source, candidate, mode, tuple(operations), sample is not None))
        thread = str(uuid4())
        record = json.dumps(
            {"type": "session_meta", "timestamp": "2026-12-01T00:00:00Z", "payload": {"id": thread}}
        )
        return thread, thread, record.encode()

    monkeypatch.setattr(compat, "_roundtrip", probe)
    old = build(tmp_path / "orig", "0.174.0", b"old")
    mid = build(tmp_path / "installed", "0.175.0", b"new")
    spec = {"model": "model", "effort": "high"}

    def check(b, previous=None):
        return compat.qualify(tmp_path, b, spec, previous=previous)

    with ThreadPoolExecutor(max_workers=4) as workers:
        keys = list(workers.map(check, [old] * 4))
    assert len(set(keys)) == len(calls) == 1
    Path(old["entry"]).unlink()
    upgraded = check(mid, old)
    assert calls[-1][-1] is True
    moved = build(tmp_path / "moved", mid["version"], b"new")
    assert check(moved, old) == upgraded and len(calls) == 2
    future = build(tmp_path / "future", "1.99.1", b"future")
    assert check(future, mid) != upgraded
    changed = build(tmp_path / "future", "1.99.1", b"different")
    assert check(changed, mid) != check(mid, old)
    for feature in ("managed_wait_reviewer", "managed_graph", "managed_mail_handlers"):
        options = {**spec, feature: True}
        optional = compat.qualify(tmp_path, changed, options)
        assert optional != check(changed)
    spec["managed_workspace_write"] = True
    check(changed, mid)
    assert calls[-1][2] == "workspace-write"


def test_fallback_requires_confirmation_and_actual_store_check(tmp_path, monkeypatch):
    old = build(tmp_path / "retained", "0.174.0", b"old")
    new = build(tmp_path / "installed", "0.175.0", b"new")
    checks = []

    def qualify(directory, b, spec, **kwargs):
        if b == new:
            raise compat.Incompatible("thread/list unsupported")
        return "retained-check"

    def downgrade(b, spec, mode, thread, *, directory):
        checks.append((b, mode, thread))
        raise compat.Incompatible("Retained reader and current native store migrations differ.")

    monkeypatch.delenv("HARNESS_CODEX_EXECUTABLE", raising=False)
    monkeypatch.setattr(compat, "qualify", qualify)
    monkeypatch.setattr(codex_downgrade, "verify", downgrade)
    root = SimpleNamespace(thread=str(uuid4()))

    def choose(fallback):
        return compat.choose(
            tmp_path, new, {}, root, old, development=False, allowed_fallback=fallback
        )

    with pytest.raises(compat.Incompatible, match="thread/list"):
        choose(None)
    assert checks == []
    with pytest.raises(compat.Incompatible, match="migrations"):
        choose(old)
    assert checks == [(old, "read-only", root.thread)]
    monkeypatch.setattr(codex_downgrade, "verify", lambda *args, **kw: None)
    assert choose(old) == (old, "retained-check", "thread/list unsupported")


def test_ready_requires_original_spawn_and_separate_policy(tmp_path):
    root, child, turn, item, boot_id = [str(uuid4()) for _ in range(5)]
    spec = {
        "slots": {
            "reviewer": {
                "model": "luna",
                "effort": "medium",
                "role": "review",
                "role_revision": "original",
            }
        }
    }
    profile = "original-review-role"
    row = {
        "id": child,
        "parentThreadId": root,
        "agentRole": profile,
        "status": {"type": "idle"},
        "turns": [
            {
                "id": boot_id,
                "status": "completed",
                "items": [{"type": "agentMessage", "text": "READY"}],
            }
        ],
    }
    result = {
        "cwd": str(tmp_path),
        "thread": row,
        "model": "luna",
        "reasoningEffort": "medium",
        "approvalPolicy": "on-request",
        "sandbox": {"type": "readOnly"},
        "activePermissionProfile": {"id": ":read-only"},
    }

    def request(method, params):
        if method == "thread/list":
            return {"data": [row]}
        if method == "thread/read":
            return {"thread": row}
        assert method == "thread/resume" and params == {"threadId": child, "excludeTurns": True}
        return result

    def completed_child_history(parent, ident, count):
        assert (parent, ident, count) == (root, child, 1)
        return row["turns"]

    native = SimpleNamespace(
        _request=request,
        _spawn_evidence=ManagedTransport._spawn_evidence,
        completed_child_history=completed_child_history,
    )
    spawned = {
        "id": turn,
        "items": [
            {
                "type": "subAgentActivity",
                "kind": "started",
                "agentThreadId": child,
                "agentPath": "/root/reviewer",
                "id": item,
                "model": "luna",
                "reasoningEffort": "medium",
            }
        ],
    }

    def verify():
        return boot.ready(
            native,
            root,
            spec,
            "reviewer",
            profile,
            spawned,
            [],
            RootPermissions(tmp_path),
            lambda *_: None,
        )

    receipt = verify()
    assert receipt["boot_turn"] == boot_id and receipt["spawn_item"] == item
    result["sandbox"]["type"] = "workspaceWrite"
    with pytest.raises(ManagedTransportError, match="effective permissions"):
        verify()
    result["sandbox"]["type"] = "readOnly"
    spawned["items"][0]["agentThreadId"] = str(uuid4())
    with pytest.raises(ManagedTransportError, match="spawn item"):
        verify()
    row["turns"][0]["items"] = [{"type": "commandExecution", "text": "READY"}]
    assert not boot.message(row["turns"][0], "READY")


def test_uncertain_bootstrap_never_starts_twice(tmp_path):
    import subprocess
    from unittest.mock import patch

    from harness.cli import main
    from harness.discovery import deployment_for, discover

    project = tmp_path / "project"
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    with patch.dict("os.environ", {"XDG_STATE_HOME": str(tmp_path / "private")}):
        with pytest.MonkeyPatch.context() as m:
            m.chdir(project)
            assert main(["init", "--json"]) == 0
        deployment = deployment_for(discover(project))
        with store.connect(deployment.directory, deployment.id) as db:
            res = store.reserve_launch(
                db,
                "engine",
                expected_epoch=0,
                config_digest="config",
                role_revision="role",
                worktree=str(project),
                spec={},
            )
            store.launch_attempt(db, res)
        boot.journal(deployment.directory, deployment.id, res, "root-start-attempt", {})
        boot.journal(
            deployment.directory, deployment.id, res, "root-observed", {"root": str(uuid4())}
        )
        with pytest.raises(store.UnresolvedEffect, match="existing native startup"):
            boot.journal(deployment.directory, deployment.id, res, "root-start-attempt", {})


def test_development_family_keeps_native_tool_inheritance_in_thread_config(tmp_path):
    policy = RootPermissions(tmp_path, "development", (tmp_path / ".git",), True)
    setup = boot.SetupTransport(
        "/codex", tmp_path, target=policy, role_files={}, executable_digest=None
    )
    writer = ManagedTransport("/codex", tmp_path, root_permissions=policy, settings=setup.settings)
    config = {"model_reasoning_effort": "medium"}
    expected = policy.start_params(config)
    plain = deepcopy(expected)
    expected["config"]["features"].update(multi_agent_v2=True, multi_agent_v2_dynamic_tools=True)
    assert setup.permission_params(config) == expected
    fixed = writer._fixed_start({"model": "model", "config": config})
    assert fixed["config"] == expected["config"]
    assert config == {"model_reasoning_effort": "medium"}
    assert (
        ManagedTransport("/codex", tmp_path, root_permissions=policy).permission_params(config)
        == plain
    )


def test_setup_reads_nullable_native_profile_without_relaxing_policy(tmp_path):
    from harness.managed_bootstrap import SetupTransport

    target = RootPermissions(tmp_path, "harness_development_test", (tmp_path / ".git",), True)
    setup = SetupTransport(
        str(tmp_path / "codex"), tmp_path, target=target, role_files={}, executable_digest=None
    )
    writer = ManagedTransport(
        str(tmp_path / "codex"), tmp_path, root_permissions=target, restore_profile=True
    )
    assert writer.server_profile == setup.server_profile
    assert 'default_permissions=":read-only"' in writer._server_arguments()
    assert target.server_profile_argument(setup.server_profile) in writer._server_arguments()
    profile = deepcopy(setup.server_profile)
    profile.update(credentials=None, description=None, workspace_roots=None)
    profile["filesystem"]["glob_scan_max_depth"] = None
    profile["network"].update(
        mitm=None, mode=None, proxy_url=None, socks_url=None, transparent_tcp=None
    )
    config = {
        "config": {"features": {"network_proxy": True}, "permissions": {target.name: profile}}
    }
    check = writer._development_config_matches
    assert check(config, {"requirements": None})
    assert check(config, {"requirements": {"network": None}})
    assert not check(config, {"requirements": {"network": {"enabled": True}}})
    assert not check(config, {})
    for section, key, value in (
        ("network", "proxy_url", "http://example.invalid"),
        ("network", "enabled", None),
        ("network", "enabled", 1),
        ("network", "unexpected", None),
        ("filesystem", str(tmp_path / ".env"), "read"),
    ):
        changed = deepcopy(config)
        changed["config"]["permissions"][target.name][section][key] = value
        assert not check(changed, {"requirements": None})
    del profile["filesystem"][str(tmp_path)]
    assert not check(config, {"requirements": None})

    config["config"]["permissions"].clear()
    assert not check(config, {"requirements": None})


def test_setup_waits_for_its_original_turn_before_reading_full_history(monkeypatch, tmp_path):
    target = RootPermissions(tmp_path, "development", (tmp_path / ".git",), True)
    native = boot.SetupTransport(
        str(tmp_path / "codex"), tmp_path, target=target, role_files={}, executable_digest=None
    )
    root, turn_id = str(uuid4()), str(uuid4())
    native._server = object()
    native._thread = root
    turn = SimpleNamespace(completed=False, writer="controller")
    native._turns[turn_id] = turn

    def complete(predicate, timeout):
        assert not predicate() and timeout > 0
        turn.completed = True
        return predicate()

    monkeypatch.setattr(native._state, "wait_for", complete)
    row = {"id": turn_id, "status": "completed", "itemsView": "full", "items": []}

    def read(method, params):
        assert turn.completed and method == "thread/turns/list"
        assert params == {
            "threadId": root,
            "limit": 1,
            "sortDirection": "desc",
            "itemsView": "full",
        }
        return {"data": [row]}

    monkeypatch.setattr(native, "_request", read)
    assert native.completed_turn(root, turn_id, "reviewer") == row
    turn.completed = False
    row["id"] = str(uuid4())
    with pytest.raises(ManagedTransportError, match="original turn"):
        native.completed_turn(root, turn_id, "reviewer")
    turn.completed = False
    turn.writer = "terminal"
    with pytest.raises(ManagedTransportError, match="original setup connection"):
        native.completed_turn(root, turn_id, "reviewer")


@pytest.fixture
def historical_family(tmp_path, monkeypatch):
    root, child, turn, item, first = [str(uuid4()) for _ in range(5)]
    slot = {
        "activation": "startup",
        "count": 1,
        "role": "review",
        "role_revision": "r1",
        "model": "luna",
        "effort": "medium",
    }
    original = SimpleNamespace(lineage="l", epoch=1, thread=root)
    spec = {"model": "root-model", "effort": "high", "slots": {"reviewer": slot}}
    current_root_settings = ("current-root-model", "medium")
    child_row = {"id": child, "parentThreadId": root, "status": {"type": "notLoaded"}}
    event = {
        "type": "subAgentActivity",
        "id": item,
        "kind": "started",
        "agentThreadId": child,
        "agentPath": "/root/reviewer",
        "model": "luna",
        "reasoningEffort": "medium",
    }
    opening = {"id": turn, "status": "completed", "items": [event]}
    answer = {"type": "agentMessage", "text": "Ready."}
    boot_turn = {"id": first, "status": "completed", "items": [{"type": "userMessage"}, answer]}
    resumed = {
        "thread": child_row,
        "model": "luna",
        "reasoningEffort": "medium",
        "cwd": str(tmp_path),
        "approvalPolicy": "on-request",
        "sandbox": {"type": "readOnly"},
        "activePermissionProfile": {"id": ":read-only"},
    }

    parent_loaded = False
    root_row = {"id": root, "parentThreadId": None, "status": {"type": "notLoaded"}}

    inventory = [child_row]
    saved = {
        "turn_id": first,
        "model": slot["model"],
        "effort": slot["effort"],
        "approval_policy": "on-request",
        "active_permission_profile": {"id": ":read-only"},
    }

    home = (tmp_path / "native-home").resolve()
    sessions = home / "sessions"
    sessions.mkdir(parents=True, mode=0o700)
    rollout = sessions / f"rollout-{child}.jsonl"
    header = json.dumps({"type": "session_meta", "payload": {"id": child}})
    context = json.dumps({"type": "turn_context", "payload": saved})
    rollout.write_text(f"{header}\n{context}\n")
    rollout.chmod(0o600)
    with closing(sqlite3.connect(home / "state_1.sqlite")) as index:
        index.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, rollout_path TEXT)")
        index.execute("INSERT INTO threads VALUES (?,?)", (child, str(rollout)))
        index.commit()
    monkeypatch.setenv("CODEX_HOME", str(home))

    def request(method, params):
        nonlocal parent_loaded
        if method == "thread/read":
            assert params["includeTurns"] is False
            if params["threadId"] == root:
                return {"thread": root_row}
            assert params["threadId"] == child
            return {"thread": child_row}
        if method == "thread/resume" and params == {"threadId": root, "excludeTurns": True}:
            parent_loaded = True
            return {
                **resumed,
                "thread": {**root_row, "status": {"type": "idle"}},
                "model": current_root_settings[0],
                "reasoningEffort": current_root_settings[1],
            }
        if method == "thread/list":
            assert params["parentThreadId"] == root
            return {"data": inventory}
        if method == "thread/turns/list":
            assert params["itemsView"] == "full"
            if params["threadId"] == root:
                return {"data": [opening]}
            assert params["threadId"] == child and params["limit"] == 1
            return {"data": [boot_turn]}
        assert (
            parent_loaded
            and method == "thread/resume"
            and params == {"threadId": child, "excludeTurns": True}
        )
        return {**resumed, "thread": {**child_row, "status": {"type": "idle"}}}

    native = SimpleNamespace(_request=request, _spawn_evidence=ManagedTransport._spawn_evidence)
    store.initialize(tmp_path, "team")

    def observe(root_settings=current_root_settings):
        nonlocal parent_loaded
        parent_loaded = False
        return boot.verify_legacy_children(
            native,
            original,
            spec,
            tmp_path,
            "team",
            RootPermissions(tmp_path),
            root_settings=root_settings,
        )

    return SimpleNamespace(
        native=native,
        observe=observe,
        slot=slot,
        root=root,
        child=child,
        turn=turn,
        item=item,
        first=first,
        spec=spec,
        answer=answer,
        boot_turn=boot_turn,
        resumed=resumed,
        event=event,
        settings=current_root_settings,
        inventory=inventory,
        rollout=rollout,
    )


def test_only_auto_reconnect_recognizes_the_original_reviewer_delay(historical_family):
    f = historical_family
    f.spec["managed_wait_reviewer"] = f.inventory[0]["agentRole"] = "native-reviewer"
    delay = dict(type="sleep", id="call", durationMs=1000, startedAtMs=4000, completedAtMs=5001)
    f.answer.update(text="READY", phase="final_answer", startedAtMs=5010)
    f.boot_turn.update(
        itemsView="full", rootTurnId=f.turn, items=[dict(type="reasoning"), delay, f.answer]
    )
    assert not boot.message(f.boot_turn, "READY")
    for policy in ("guarded", "open", "manual"):
        f.spec["wait_policy"] = policy
        with pytest.raises(ManagedTransportError, match="original READY"):
            f.observe()
    original = f.native._request
    receipt = dict(turnId=f.first, item=delay)

    def request(method, params):
        if method == "thread/items/read":
            assert params == dict(threadId=f.child, turnId=f.first, itemIds=["call"])
            return {"data": [receipt]}
        return original(method, params)

    f.native._request = request
    f.spec["wait_policy"] = "auto"
    f.native.wake_proof = None
    (observed,) = f.observe()
    assert observed["boot_turn"] == f.first and observed["child"] == f.child
    assert f.native.wake_proof is None
    receipt["turnId"] = str(uuid4())
    with pytest.raises(ManagedTransportError, match="original READY"):
        f.observe()


def test_grant_reader_requires_original_header(historical_family):
    family = historical_family
    path = family.rollout
    header, grant = path.read_bytes().splitlines()
    wrong_header = header.replace(family.child.encode(), str(uuid4()).encode())
    path.write_bytes(wrong_header + b"\n" + grant + b"\n")
    with pytest.raises(compat.Incompatible):
        codex_downgrade.saved_context(family.child)


@pytest.mark.parametrize("size", [32 * 1024**2, 32 * 1024**2 + 1, 114621372])
def test_complete_rollout_copy_at_historical_sizes(historical_family, tmp_path, size):
    path = historical_family.rollout
    home = path.parents[1]
    record = b'{"type":"event_msg","payload":"fixture"}'
    with path.open("ab") as stream:
        while (remaining := size - stream.tell()) > 1024 * 1024:
            stream.write(record.ljust(1023 * 1024) + b"\n")
        stream.write(record.ljust(remaining - 1) + b"\n")
    copied = tmp_path / "copy.jsonl"
    with copied.open("wb") as out:
        first = codex_downgrade._stream_rollout(home, historical_family.child, out)
    assert first[1] == size
    with path.open("rb") as stream:
        assert first[2] == hashlib.file_digest(stream, "sha256").hexdigest()
    header = codex_downgrade._verified_copy_header(copied, first[2])
    assert json.loads(header)["payload"]["id"] == historical_family.child
    assert codex_downgrade._stream_rollout(home, historical_family.child) == first


@pytest.mark.parametrize("change", ["append", "truncate", "rewrite", "replace", "reindex", "space"])
def test_reject_changed_history_or_short_scratch(historical_family, tmp_path, monkeypatch, change):
    family = historical_family
    path = family.rollout
    binary = build(tmp_path / "codex", "0.175.0", b"fixture")
    directory = tmp_path / "scratch"
    directory.mkdir()

    def read_copy(work, source, host, model, effort, mode, ops, sample):
        assert sample["path"].read_bytes() == path.read_bytes()
        if change == "reindex":
            target = path.with_name("moved-" + path.name)
            path.rename(target)
            with closing(sqlite3.connect(path.parents[1] / "state_1.sqlite")) as db:
                db.execute("UPDATE threads SET rollout_path=?", (str(target),))
                db.commit()
        elif change == "replace":
            other = path.with_suffix(".tmp")
            other.write_bytes(path.read_bytes())
            other.replace(path)
        elif change == "truncate":
            path.write_bytes(path.read_bytes()[:-1])
        elif change == "rewrite":
            with path.open("r+b") as stream:
                stream.seek(path.stat().st_size // 2)
                stream.write(b"X")
        else:
            with path.open("ab") as stream:
                stream.write(b" ")
        return family.child, None, None

    def no_space(*args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(codex_downgrade, "_roundtrip", read_copy)
    if change == "space":
        monkeypatch.setattr(codex_downgrade, "_stream_rollout", no_space)
    with pytest.raises(compat.Incompatible):
        codex_downgrade.verify(
            binary, {"model": "m", "effort": "high"}, "read-only", family.child, directory=directory
        )
    assert not list(directory.iterdir())


def test_reject_invalid_private_copy_records(tmp_path, monkeypatch):
    copied = tmp_path / "rollout"
    monkeypatch.setattr(codex_downgrade, "_MAX_CONTEXT_RECORD", 256)
    for data in (b"{}", b'{"type":"event_msg"}\nnot-json', b" " * 257):
        copied.write_bytes(data)
        with pytest.raises(ValueError):
            codex_downgrade._verified_copy_header(copied, hashlib.sha256(data).hexdigest())


def test_private_copy_rejects_substituted_uuid_before_native_resume(tmp_path):
    thread = str(uuid4())
    copied = tmp_path / "original.jsonl"
    header = json.dumps({"type": "session_meta", "payload": {"id": str(uuid4())}}).encode()
    copied.write_bytes(header)
    with pytest.raises(compat.Incompatible, match="thread ID differ"):
        compat._roundtrip(
            tmp_path,
            None,
            None,
            "model",
            "high",
            "read-only",
            sample={"thread": thread, "path": copied, "header": header},
        )
    assert copied.read_bytes() == header


def test_generated_canary_retains_its_separate_size_limit(tmp_path):
    path = tmp_path / "canary.jsonl"
    with path.open("wb") as stream:
        stream.truncate(1024**2 + 1)
    with pytest.raises(compat.Incompatible, match="storage sample is invalid"):
        compat._capsule(path)


@pytest.mark.parametrize("change", ["append", "replace", "reindex"])
def test_grant_lookup_holds_when_rollout_changes(historical_family, monkeypatch, change):
    family = historical_family
    scan = codex_downgrade._events_from_end

    def changing(stream, start, end):
        event = next(scan(stream, start, end))
        path = family.rollout
        if change == "append":
            with path.open("ab") as writer:
                writer.write(b"\n")
        elif change == "replace":
            replacement = path.with_suffix(".new")
            replacement.write_bytes(path.read_bytes())
            replacement.replace(path)
        else:
            moved = path.with_name("replacement-" + path.name)
            moved.write_bytes(path.read_bytes())
            with closing(sqlite3.connect(path.parents[1] / "state_1.sqlite")) as index:
                index.execute(
                    "UPDATE threads SET rollout_path=? WHERE id=?", (str(moved), family.child)
                )
                index.commit()
        yield event

    monkeypatch.setattr(codex_downgrade, "_events_from_end", changing)
    with pytest.raises(compat.Incompatible):
        codex_downgrade.saved_context(family.child)


def test_legacy_startup_requires_native_spawn_and_completed_original_child_reply(historical_family):
    family = historical_family
    observe, spec, answer = family.observe, family.spec, family.answer
    boot_turn, resumed = family.boot_turn, family.resumed
    with pytest.raises(ManagedTransportError, match="original model, effort"):
        observe((spec["model"], spec["effort"]))
    for text in (
        "Ready.",
        "READY — Reviewer startup complete.",
        "READY. I have read the assigned role.",
    ):
        answer["text"] = text
        (observation,) = observe()
        assert (
            observation["ready"],
            observation["thread"],
            observation["boot_turn"],
            observation["spawn_turn"],
            observation["spawn_item"],
        ) == ("ordinary", family.child, family.first, family.turn, family.item)
    spec["managed_wait_reviewer"] = "native-reviewer"
    with pytest.raises(ManagedTransportError, match="original READY"):
        observe()
    answer["text"] = "READY"
    with pytest.raises(ManagedTransportError, match="original enrolled reviewer profile"):
        observe()
    family.inventory[0]["agentRole"] = spec["managed_wait_reviewer"]
    (receipt,) = observe()
    assert receipt["ready"] == "exact"
    assert (receipt["child"], receipt["profile"], receipt["task_path"]) == (
        family.child,
        "native-reviewer",
        "/root/reviewer",
    )
    assert (receipt["model"], receipt["effort"], receipt["approval_policy"]) == (
        family.slot["model"],
        family.slot["effort"],
        "on-request",
    )
    del spec["managed_wait_reviewer"]
    for text in ("Not ready.", "readying", "The assignment requests READY", "Ready?"):
        answer["text"] = text
        with pytest.raises(ManagedTransportError, match="original READY"):
            observe()
    answer["text"] = "Ready."
    boot_turn["status"] = "interrupted"
    with pytest.raises(ManagedTransportError, match="original child turn"):
        observe()
    boot_turn["status"] = "completed"
    resumed["approvalPolicy"] = "never"
    with pytest.raises(ManagedTransportError, match="original model, effort, approval"):
        observe()
    resumed["approvalPolicy"] = "on-request"
    resumed["activePermissionProfile"] = {"id": ":workspace"}
    with pytest.raises(ManagedTransportError, match="effective permissions"):
        observe()
    resumed["activePermissionProfile"] = {"id": ":read-only"}
    resumed["model"] = family.settings[0]
    with pytest.raises(ManagedTransportError, match="original model, effort"):
        observe()
    resumed["model"] = family.slot["model"]
    family.event["agentThreadId"] = str(uuid4())
    with pytest.raises(ManagedTransportError, match="original native startup edge"):
        observe()


@pytest.mark.parametrize(
    ("case", "refusal"),
    [
        ("legacy-idle", None),
        ("enrolled-reviewer", None),
        ("legacy-active", "idle original reviewer"),
        ("extra-active", "accounted original direct-child inventory"),
        ("empty-local-extra-idle", "accounted original direct-child inventory"),
        ("empty-family", None),
        ("registered-demand", None),
        ("unregistered-demand", "accounted original direct-child inventory"),
        ("unknown-status", "idle original reviewer"),
        ("missing-grant", "original child's saved grant"),
        ("long-history", None),
        ("long-history-stale", "original child turn and effective settings"),
        ("long-history-malformed", "original child's saved grant"),
        ("new-child-during-check", "accounted original direct-child inventory"),
    ],
)
def test_historical_session_admission(case, refusal, historical_family, tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    from harness import jobs, launch, mail, managed, managed_transport, slots

    family = historical_family
    spec = family.spec
    worktree = tmp_path
    dep = SimpleNamespace(directory=tmp_path, id="team")
    spec.update(role="lead", role_revision="v1", instruction_digests={})
    if case.startswith("empty-"):
        spec["slots"] = {}
    if case.endswith("-demand"):
        family.slot["activation"] = "demand"
    for role, revision in (("lead", "v1"), ("review", "r1")):
        directory = tmp_path / "role-snapshots" / revision
        directory.mkdir(parents=True, mode=0o700)
        (directory / (role + ".md")).write_text(role)
        spec["instruction_digests"][role] = store.fingerprint(role)
    if case == "enrolled-reviewer":
        from harness.managed_delegation import profile_names

        spec["managed_wait_reviewer"] = profile_names(spec, names=("reviewer",))["reviewer"]
        family.inventory[0]["agentRole"] = spec["managed_wait_reviewer"]
        family.answer["text"] = "READY"
    if case == "empty-family":
        family.inventory.clear()
    if case in ("legacy-active", "unknown-status"):
        family.inventory[0]["status"]["type"] = "active" if case == "legacy-active" else "unknown"
    extra = {"id": str(uuid4()), "parentThreadId": family.root, "status": {"type": "active"}}
    if case == "extra-active":
        family.inventory.append(extra)
    if case == "missing-grant" or case.startswith("long-history"):
        header, context = family.rollout.read_bytes().splitlines()
        with family.rollout.open("wb") as stream:
            stream.write(header + b"\n")
            if case.startswith("long-history"):
                # A single older tool result larger than the entire allowed rollback sample.
                stream.write(b'{"type":"event_msg","payload":"')
                for _ in range(33):
                    stream.write(b"x" * 1024**2)
                stream.write(b'"}\n' + context + b"\n")
                if case == "long-history-stale":
                    latest = json.loads(context)
                    latest["payload"]["turn_id"] = str(uuid4())
                    stream.write(json.dumps(latest).encode() + b"\n")
                if case == "long-history-malformed":
                    stream.write(b'{"type":"turn_context","payload":null}\n')
                # The newest event spans scan blocks. Its text is not grant evidence.
                stream.write(b'{"type":"event_msg","payload":"' + b"x" * 70000 + b'"}\n')
    with store.connect(dep.directory, dep.id) as db:
        reservation = store.reserve_launch(
            db,
            "engine",
            expected_epoch=0,
            config_digest="fixture",
            role_revision="v1",
            worktree=str(worktree),
            spec=spec,
        )
        store.launch_attempt(db, reservation)
        store.commit_binding(
            db,
            reservation,
            parent=family.root,
            endpoint=managed.DISCONNECTED,
            policy=RootPermissions(worktree).binding(),
            children=[],
        )
        owner = mail.Root(reservation["lineage"], reservation["epoch"], family.root)
        if case == "registered-demand":
            intent = slots.request(db, owner, "reviewer")
            slots.adopt(
                db, owner, intent["intent"], {**intent, "child": family.child}, receipt=family.first
            )
        with store.transaction(db):
            db.execute(
                "INSERT INTO observed_settings VALUES(?,?,?,?,?)",
                (owner.lineage, owner.epoch, *family.settings, store.new_id()),
            )
        jobs.register_session(db, owner, "original-job", 734)
        jobs.record_session_result(db, owner, "original-job", 734, exit_code=0)

    def ownership():
        with store.connect(dep.directory, dep.id, readonly=True) as db:
            tables = (
                "lineages",
                "launch_specs",
                "observed_settings",
                "child_bindings",
                "child_slots",
                "child_duties",
                "jobs",
                "waits",
                "claims",
            )
            return {
                table: [tuple(r) for r in db.execute("SELECT * FROM " + table)] for table in tables
            }

    before = ownership()
    selected = {"entry": "/fixture/codex", "entry_sha256": "0" * 64, "version": "test"}
    monkeypatch.setattr(launch, "resume_hosts", lambda *_: (selected, None, None))
    monkeypatch.setattr(compat, "choose", lambda *_, **kw: (selected, "test", None))
    # Exercise the production session, ledger, role snapshots and admission callbacks.
    # Substitute the native wire and OS endpoints so active/unknown cases are deterministic.
    from tempfile import TemporaryDirectory

    monkeypatch.setattr(
        managed,
        "tempfile",
        SimpleNamespace(
            TemporaryDirectory=lambda **kw: TemporaryDirectory(prefix=kw["prefix"], dir=tmp_path)
        ),
    )
    monkeypatch.setattr(managed, "socket", MagicMock())
    managed.socket.socketpair.return_value = (MagicMock(), MagicMock())
    boundaries = []
    monkeypatch.setattr(managed, "_listen", lambda *_: boundaries.append("listener"))
    reads = []
    native = MagicMock()
    native.__enter__.return_value = native
    native._spawn_evidence = ManagedTransport._spawn_evidence

    def request(method, params):
        if method == "model/list":
            return {
                "data": [
                    {
                        "model": family.settings[0],
                        "supportedReasoningEfforts": [{"reasoningEffort": family.settings[1]}],
                    }
                ]
            }
        if method == "thread/list":
            reads.append(method)
            if case == "new-child-during-check" and len(reads) == 2:
                family.inventory.append(extra)
        return family.native._request(method, params)

    native._request = request
    native.root_settings.return_value = family.settings
    native.writer_for.return_value = "terminal"

    def open_terminal(*, on_started, resume_thread_id, **kwargs):
        boundaries.append("terminal")
        assert resume_thread_id == owner.thread
        on_started(
            {
                **family.resumed,
                "model": family.settings[0],
                "reasoningEffort": family.settings[1],
                "thread": {"id": owner.thread, "cwd": str(worktree)},
            }
        )
        native.on_admitted(owner.thread, str(uuid4()))
        if case == "enrolled-reviewer":
            box = on_started.__self__
            with pytest.raises(store.StateConflict, match="has not reported READY"):
                box.job_returns.prepare(
                    owner, str(uuid4()), {"action": "prepare", "due_in_seconds": 1}
                )
            (prior,) = native.ready_participants.call_args.args
            (receipt,) = prior
            assert receipt["parent"] == owner.thread and receipt["child"] == family.child
            assert receipt["profile"] == spec["managed_wait_reviewer"]
            assert (receipt["spawn_turn"], receipt["spawn_item"], receipt["boot_turn"]) == (
                family.turn,
                family.item,
                family.first,
            )
        return 0

    native.run_new_tui = open_terminal

    def transport(*_, on_admitted, **kw):
        native.on_admitted = on_admitted
        return native

    monkeypatch.setattr(managed_transport, "ManagedTransport", transport)

    def connect():
        return managed._run_session(
            dep,
            reservation,
            "engine",
            worktree,
            spec,
            [selected["entry"], "resume", owner.thread],
            owner,
            lambda _: boundaries.append("writer") or "verified",
        )

    if refusal:
        with pytest.raises(ManagedTransportError, match=refusal):
            connect()
        assert boundaries == []
    else:
        assert connect()["wake_mode"] == (
            "guarded-dispatch" if case == "enrolled-reviewer" else "manual"
        )
        assert sorted(boundaries) == ["listener", "terminal", "writer"]
    assert reads and ownership() == before
    with store.connect(dep.directory, dep.id, readonly=True) as db:
        assert db.execute("SELECT endpoint FROM generations").fetchone()[0] == managed.DISCONNECTED
        kinds = [r[0] for r in db.execute("SELECT kind FROM events")]
        assert kinds.count("codex-writer-opening") == 1
        assert kinds.count("codex-writer-admitted") == int(not refusal)


def test_copied_rollout_retries_only_original_missing_provider():
    from harness.managed_transport import ManagedRPCError

    original = "original.fixture"
    params = {"threadId": str(uuid4()), "config": {"model_reasoning_effort": "high"}}
    calls = []

    def request(method, body):
        calls.append(body)
        if len(calls) == 1:
            raise ManagedRPCError(
                method,
                {
                    "code": -32600,
                    "message": f"This chat uses model provider “{original}”, which is no longer configured. Restore this provider’s configuration to continue.",
                },
            )
        return {"modelProvider": original}

    native = SimpleNamespace(_request=request)
    compat._resume_sample(native, params, original)
    assert len(calls) == 2 and calls[1]["threadId"] == params["threadId"]
    assert calls[1]["config"] == {
        **params["config"],
        "model_providers": {
            original: {
                "name": original,
                "base_url": "http://127.0.0.1:1/v1",
                "wire_api": "responses",
            }
        },
    }
    assert "model_providers" not in params["config"]
    calls.clear()
    with pytest.raises(ManagedRPCError):
        compat._resume_sample(native, params, "different")
    assert len(calls) == 1
    with pytest.raises(compat.Incompatible, match="original model provider"):
        compat._resume_sample(
            SimpleNamespace(_request=lambda *_: {"modelProvider": "another"}), params, original
        )


def test_receiving_server_keeps_workspace_network_disabled(tmp_path):
    policy = RootPermissions(tmp_path, "harness_worktree_fixture")
    native = ManagedTransport(
        str(tmp_path / "codex"), tmp_path, root_permissions=policy, restore_profile=True
    )
    effective = deepcopy(native.server_profile)
    effective["network"].update(allow_local_binding=None, domains=None, unix_sockets=None)
    config = {"config": {"permissions": {policy.name: effective}}}
    assert native._development_config_matches(config, {"requirements": None})
    assert effective["network"]["enabled"] is False
    effective["network"]["domains"] = {"example.invalid": "allow"}
    assert not native._development_config_matches(config, {"requirements": None})


@pytest.mark.parametrize(
    "changed",
    [
        None,
        "saved-grant",
        "receiving-grant",
        "busy",
        "demand-ro",
        "demand-write",
        "unknown-demand",
        "busy-demand",
        "stale-demand",
    ],
)
def test_receiving_family_restores_original_reviewer_before_writable_copilot(
    tmp_path, changed, monkeypatch
):
    root, luna, sol = [str(uuid4()) for _ in range(3)]
    readonly = RootPermissions(tmp_path)
    writable = RootPermissions(tmp_path, "worktree")
    slots = {"reviewer": luna, "copilot": sol}
    spec = {"model": "root", "effort": "high", "managed_startup_roles": {}, "slots": {}}
    children = []
    receipts = []
    first_turns = {}
    for slot, child in slots.items():
        profile = "native-" + slot
        spec["managed_startup_roles"][slot] = profile
        spec["slots"][slot] = {"model": slot, "effort": "medium", "role_revision": "r1"}
        children.append(
            {
                "id": child,
                "parentThreadId": root,
                "agentRole": profile,
                "status": {"type": "notLoaded"},
            }
        )
        first_turns[child] = {
            "id": str(uuid4()),
            "status": "completed",
            "items": [{"type": "agentMessage", "text": "READY"}],
        }
        receipts.append(
            {
                "slot": slot,
                "child": child,
                "parent": root,
                "role_revision": "r1",
                "boot_turn": first_turns[child]["id"],
                "approval_policy": "on-request",
                "permission_profile": readonly.name if slot == "reviewer" else writable.name,
            }
        )
    demand = []
    extra = str(uuid4())
    if changed and "demand" in changed:
        spec["slots"]["extra"] = {
            "role": "extra",
            "model": "extra",
            "effort": "medium",
            "count": 1,
            "activation": "demand",
        }
        children.append(
            {
                "id": extra,
                "parentThreadId": root,
                "status": {"type": "active" if changed == "busy-demand" else "notLoaded"},
            }
        )
        first_turns[extra] = {"id": str(uuid4()), "status": "completed"}
        grant = writable if changed == "demand-write" else readonly
        if changed != "unknown-demand":
            demand.append(
                {
                    "slot": "extra",
                    "role": "extra",
                    "ordinal": 0,
                    "model": "extra",
                    "effort": "medium",
                    "parent": root,
                    "child": extra,
                }
            )
        context = {
            "model": "extra",
            "effort": "medium",
            "turn_id": first_turns[extra]["id"] if changed != "stale-demand" else str(uuid4()),
            "approval_policy": "on-request",
            "active_permission_profile": {"id": grant.name, "extends": readonly.name},
        }
        monkeypatch.setattr(
            codex_downgrade,
            "saved_context",
            lambda ident: context if ident == extra else pytest.fail(ident),
        )
    if changed == "saved-grant":
        receipts[0]["permission_profile"] = writable.name
    loaded = {}
    stages = []

    def request(method, params):
        ident = params.get("threadId")
        if method == "thread/list":
            return {"data": children}
        if method == "thread/turns/list":
            assert params["itemsView"] == "full"
            return {"data": [first_turns[ident]]}
        parent = None if ident == root else root
        status = "idle" if ident in loaded else "notLoaded"
        if ident == root and changed == "busy":
            status = "active"
        thread = {
            "id": ident,
            "parentThreadId": parent,
            "status": {"type": status},
            "cwd": str(tmp_path),
        }
        if method == "thread/read":
            return {"thread": thread}
        assert method == "thread/resume"
        if ident not in loaded:
            if ident == root:
                assert params["permissions"] == readonly.name
                loaded[root] = readonly
            else:
                loaded[ident] = loaded[root]
            stages.append(ident)
        grant = loaded[ident]
        if changed == "receiving-grant" and ident == luna and loaded[root] == writable:
            grant = writable
        model = {root: "root", luna: "reviewer", sol: "copilot", extra: "extra"}[ident]
        return {
            "thread": {**thread, "status": {"type": "idle"}},
            "cwd": str(tmp_path),
            "model": model,
            "reasoningEffort": "high" if ident == root else "medium",
            "approvalPolicy": "on-request",
            "activePermissionProfile": {"id": grant.name, "extends": readonly.name},
            "runtimeWorkspaceRoots": [str(tmp_path)],
            "sandbox": {"type": "readOnly"}
            if grant == readonly
            else {
                "type": "workspaceWrite",
                "writableRoots": [],
                "networkAccess": False,
                "excludeSlashTmp": True,
                "excludeTmpdirEnvVar": True,
            },
        }

    native = boot.FamilyTransport("/codex", tmp_path, root_permissions=writable)
    native._request = request

    def transition(ident):
        expected = {root: readonly, luna: readonly}
        if changed == "demand-ro":
            expected[extra] = readonly
        assert ident == native._thread == root and loaded == expected
        stages.append("transition")
        loaded[root] = writable

    native.transition = transition

    def restore():
        boot.verify(
            native, root, spec, list(reversed(receipts)), writable, receiving=True, demand=demand
        )

    if changed in ("demand-ro", "demand-write"):
        restore()
        assert loaded[extra] == (readonly if changed == "demand-ro" else writable)
        assert loaded[root] == loaded[sol] == writable and loaded[luna] == readonly
    elif changed:
        with pytest.raises(ManagedTransportError):
            restore()
        if changed in {"saved-grant", "busy"}:
            assert not loaded
    else:
        restore()
        assert stages == [root, luna, "transition", sol]
        assert loaded == {root: writable, luna: readonly, sol: writable}


def test_first_reconnect_retired_pre_probe_host_checks_original(tmp_path, monkeypatch):
    old = build(tmp_path / "previous", "0.174.0", b"old")
    candidate = build(tmp_path / "codex", "0.175.0", b"candidate")
    Path(old["entry"]).unlink()
    tmp_path.chmod(0o700)

    def roundtrip(*args):
        thread = str(uuid4())
        return thread, thread, b"storage-canary"

    monkeypatch.setattr(compat, "_roundtrip", roundtrip)
    checked = []
    monkeypatch.setattr(codex_downgrade, "verify", lambda b, s, m, t, **kw: checked.append((b, t)))
    original = SimpleNamespace(thread=str(uuid4()))
    spec = {"model": "root", "effort": "high"}
    for _ in range(2):
        assert (
            compat.choose(
                tmp_path, candidate, spec, original, old, development=False, allowed_fallback=None
            )[0]
            == candidate
        )
    assert checked == [(candidate, original.thread)] * 2


def test_known_mixed_store_requires_qualified_reader_and_exact_migrations():
    mod = codex_downgrade
    original = {k: values[0] for k, values in mod._COMPATIBLE_LAYOUTS.items()}
    mixed = {k: values[1] for k, values in mod._COMPATIBLE_LAYOUTS.items()} | mod._OPTIONAL_STORES
    assert mod._verify_layout(mixed, original)
    with pytest.raises(compat.Incompatible, match="thread_history"):
        mod._verify_layout(mixed | {"thread_history_1.sqlite": "required-extra-column"}, original)
    assert not mod._verify_layout(original, original)


def test_receiving_catalog_requires_selected_model_effort_and_tier():
    from harness import terminal_settings

    row = {
        "id": "original",
        "supportedReasoningEfforts": [{"reasoningEffort": "medium"}],
        "serviceTiers": [{"id": "priority"}],
    }
    native = SimpleNamespace(
        _request=lambda m, p: (
            {"data": [row]} if p.get("cursor") else {"data": [], "nextCursor": "page2"}
        )
    )
    terminal_settings.verify_available(native, ("original", "medium"), "priority")
    for pair, tier, reason in [
        (("missing", "medium"), None, "Model missing"),
        (("original", "xhigh"), None, "effort xhigh"),
    ]:
        with pytest.raises(terminal_settings.Unavailable, match=reason):
            terminal_settings.verify_available(native, pair, tier)
    row["serviceTiers"] = []
    with pytest.raises(terminal_settings.Unavailable, match="priority"):
        terminal_settings.verify_available(native, ("original", "medium"), "priority")


def test_mixed_store_receipt_tracks_unseen_reader_and_failed_probe(tmp_path, monkeypatch):
    from harness import codex_store_probe as probe

    calls = []

    def measure(tmp, original, seed, host, expected, fresh):
        calls.append((host["entry_sha256"], expected["state"]))
        if expected["state"] == "incompatible":
            raise compat.Incompatible("cold index unavailable")
        return str(uuid4()), str(uuid4())

    monkeypatch.setattr(probe, "_measure", measure)
    host = build(tmp_path / "future", "9.0", b"first")

    def check(shape):
        return probe.qualify_layout(
            tmp_path, tmp_path, tmp_path, host, {"state": shape}, {"state": "fresh"}
        )

    first = check("mixed")
    assert check("mixed") == first and len(calls) == 1
    host = build(tmp_path / "future", "9.0", b"changed")
    assert check("mixed") != first and len(calls) == 2
    assert check("another") != first and len(calls) == 3
    for _ in range(2):
        with pytest.raises(compat.Incompatible, match="cold index unavailable"):
            check("incompatible")
    assert len(calls) == 5
