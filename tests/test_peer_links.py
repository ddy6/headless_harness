import json
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier, Event

import pytest

from harness import discovery, peer_links, store
from harness.managed import DISCONNECTED, MODE


def initialize(path, *, bind=True):
    subprocess.run(["git", "init", "-q", path], check=True)
    repo = discovery.discover(path)
    deployment = discovery.deployment_for(repo, create=True)
    store.initialize(deployment.directory, deployment.id)
    thread = store.new_id()
    with store.connect(deployment.directory, deployment.id) as db:
        reservation = store.reserve_launch(
            db,
            "lead",
            expected_epoch=0,
            config_digest="fixture-config",
            role_revision="fixture-role",
            worktree=str(repo.worktree),
        )
        store.launch_attempt(db, reservation)
        if bind:
            store.commit_binding(
                db,
                reservation,
                parent=thread,
                endpoint=DISCONNECTED,
                policy={"actor_mode": MODE, "approval": "on-request"},
                children=[],
            )
    return repo, deployment, reservation["lineage"], thread


@pytest.fixture
def endpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private-state"))
    return initialize(tmp_path / "first"), initialize(tmp_path / "second")


def pair(source, target, **overrides):
    options = {
        "source_lineage": source[2],
        "source_epoch": 1,
        "target_deployment": target[1].id,
        "target_lineage": target[2],
        "target_epoch": 1,
    }
    return peer_links.create(source[0], **(options | overrides))


def test_pairing_is_directional_and_private(endpoints, tmp_path):
    first, second = endpoints
    foreign = initialize(tmp_path / "foreign")
    path = first[1].directory.parent.parent / "peer-links.sqlite3"
    assert first[0].common_dir != second[0].common_dir
    assert peer_links.list_links(first[0]) == []
    with pytest.raises(store.StateConflict, match="No matching peer link"):
        peer_links.remove(first[0], store.new_id())
    assert not path.exists()
    ledgers = [endpoint[1].directory / "state.sqlite3" for endpoint in endpoints]
    before = [ledger.read_bytes() for ledger in ledgers]

    grant = pair(first, second)
    assert grant == {
        "id": grant["id"],
        "source": {"deployment": first[1].id, "lineage": first[2], "epoch": 1},
        "target": {"deployment": second[1].id, "lineage": second[2], "epoch": 1},
        "status": "granted",
    }
    assert pair(first, second) == grant
    assert peer_links.list_links(first[0]) == peer_links.list_links(second[0]) == [grant]
    assert peer_links.list_links(foreign[0]) == []
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    raw = path.read_bytes()
    for endpoint in endpoints:
        assert str(endpoint[0].worktree).encode() not in raw
        assert endpoint[3].encode() not in raw
        assert store.fingerprint(endpoint[3]).encode() in raw
    assert [ledger.read_bytes() for ledger in ledgers] == before

    reverse = pair(second, first)
    assert reverse["id"] != grant["id"] and reverse["source"] == grant["target"]
    with pytest.raises(store.StateConflict, match="No matching peer link"):
        peer_links.remove(foreign[0], grant["id"])
    revoked = peer_links.remove(second[0], grant["id"])
    assert revoked == {**grant, "status": "revoked"}
    assert peer_links.remove(first[0], grant["id"]) == revoked
    fresh = pair(first, second)
    assert fresh["id"] not in (grant["id"], reverse["id"])
    assert peer_links.list_links(second[0]) == [revoked, reverse, fresh]


def test_normal_cli_links_are_separate_from_local_peers(endpoints, tmp_path):
    first, second = endpoints
    foreign = initialize(tmp_path / "foreign")
    entry = Path(peer_links.__file__).with_name("__main__.py")

    def cli(endpoint, *args, expected=0):
        result = subprocess.run(
            [sys.executable, "-IB", entry, "peers", *args, "--json"],
            cwd=endpoint[0].worktree,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == expected, result.stdout + result.stderr
        return json.loads(result.stdout)

    before = cli(first)
    assert [(row["alias"], row["lineage"]) for row in before["peers"]] == [("lead", first[2])]
    grant = cli(
        first,
        "link",
        "--source-lineage",
        first[2],
        "--source-epoch",
        "1",
        "--target-deployment",
        second[1].id,
        "--target-lineage",
        second[2],
        "--target-epoch",
        "1",
    )["link"]
    assert cli(second, "links")["links"] == [grant]
    assert cli(foreign, "links")["links"] == []
    cli(foreign, "unlink", grant["id"], expected=3)
    assert cli(first) == before
    revoked = cli(second, "unlink", grant["id"])["link"]
    assert revoked == {**grant, "status": "revoked"}
    assert cli(first, "links")["links"] == [revoked]


def test_pairing_refuses_ambiguous_stale_and_unbound_endpoints(endpoints, tmp_path):
    first, second = endpoints
    unbound = initialize(tmp_path / "unbound", bind=False)
    with pytest.raises(ValueError, match="exact target lineage UUID"):
        pair(first, second, target_lineage="lead")
    with pytest.raises(ValueError, match="positive generation epochs"):
        pair(first, second, target_epoch=True)
    with pytest.raises(store.StateConflict, match="distinct deployments"):
        pair(first, first)
    with pytest.raises(store.StateConflict, match="exact local deployment registration"):
        pair(first, second, target_deployment=store.new_id())
    for overrides in ({"source_epoch": 2}, {"target_epoch": 2}, {"target_lineage": first[2]}):
        with pytest.raises(store.StateConflict, match="exact peer generation"):
            pair(first, second, **overrides)
    with pytest.raises(store.StateConflict, match="exact peer generation"):
        pair(first, unbound)

    second[0].common_dir.rename(second[0].worktree / "old-git")
    subprocess.run(["git", "init", "-q", second[0].worktree], check=True)
    with pytest.raises(store.StateConflict, match="Git registration could not be verified"):
        pair(first, second)
    assert not (first[1].directory.parent.parent / "peer-links.sqlite3").exists()


def test_legacy_binding_cannot_receive_a_managed_link(endpoints):
    first, second = endpoints
    with store.connect(second[1].directory, second[1].id) as db, store.transaction(db):
        db.execute("UPDATE generations SET policy='{}' WHERE lineage=?", (second[2],))
    with pytest.raises(store.StateConflict, match="verified managed root"):
        pair(first, second)


def test_one_native_writer_cannot_be_both_endpoints(endpoints):
    first, second = endpoints
    with store.connect(second[1].directory, second[1].id) as db, store.transaction(db):
        db.execute("UPDATE generations SET native_thread=? WHERE lineage=?", (first[3], second[2]))
    with pytest.raises(store.StateConflict, match="same native writer"):
        pair(first, second)


def test_pairing_cannot_rebind_native_writer_within_an_epoch(endpoints):
    first, second = endpoints
    grant = pair(first, second)
    with store.connect(second[1].directory, second[1].id) as db, store.transaction(db):
        db.execute(
            "UPDATE generations SET native_thread=? WHERE lineage=?", (store.new_id(), second[2])
        )
    with pytest.raises(store.StateConflict, match="changed without a new epoch"):
        pair(first, second)
    peer_links.remove(first[0], grant["id"])
    with pytest.raises(store.StateConflict, match="changed without a new epoch"):
        pair(first, second)
    assert peer_links.list_links(first[0]) == [{**grant, "status": "revoked"}]


def test_concurrent_creation_and_revocation_use_one_grant(endpoints):
    first, second = endpoints
    barrier = Barrier(4)

    def create():
        barrier.wait(5)
        return pair(first, second)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: create(), range(4), timeout=15))
    assert results == [results[0]] * 4
    assert peer_links.list_links(first[0]) == [results[0]]

    link_id = results[0]["id"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        revoked = list(
            pool.map(lambda endpoint: peer_links.remove(endpoint[0], link_id), endpoints)
        )
    assert revoked == [{**results[0], "status": "revoked"}] * 2
    assert peer_links.list_links(first[0]) == [revoked[0]]


def test_pairing_commit_fences_concurrent_generation_write(endpoints, monkeypatch):
    first, second = endpoints
    ready, writer_waiting, changed, release = (Event() for _ in range(4))
    links = peer_links._links

    @contextmanager
    def at_pairing(*args, **kwargs):
        with links(*args, **kwargs) as db:
            ready.set()
            assert release.wait(5)
            yield db

    def retire():
        writer_waiting.set()
        with store.connect(second[1].directory, second[1].id) as db, store.transaction(db):
            db.execute("UPDATE lineages SET retired=1 WHERE id=?", (second[2],))
            changed.set()

    monkeypatch.setattr(peer_links, "_links", at_pairing)
    with ThreadPoolExecutor(max_workers=2) as pool:
        result = pool.submit(pair, first, second)
        try:
            assert ready.wait(5)
            mutation = pool.submit(retire)
            assert writer_waiting.wait(5)
            assert not changed.wait(0.15)
        finally:
            release.set()
        created = result.result(timeout=5)
        mutation.result(timeout=5)
    with pytest.raises(store.StateConflict, match="exact peer generation"):
        pair(first, second)
    assert peer_links.remove(first[0], created["id"])["status"] == "revoked"


def test_list_rejects_a_symlink_or_hardlink_to_other_state(endpoints, tmp_path):
    first, _ = endpoints
    path = first[1].directory.parent.parent / "peer-links.sqlite3"
    external = tmp_path / "unrelated.sqlite3"
    external.touch(mode=0o600)
    path.symlink_to(external)
    with pytest.raises(discovery.DiscoveryConflict, match="Unsafe private state path"):
        peer_links.list_links(first[0])
    path.unlink()
    path.hardlink_to(external)
    with pytest.raises(store.StateConflict, match="one hard link"):
        peer_links.list_links(first[0])
    assert external.stat().st_size == 0
