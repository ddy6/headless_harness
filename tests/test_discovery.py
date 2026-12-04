import json
import sqlite3
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

import pytest

from harness import discovery, store
from harness.discovery import DiscoveryConflict, deployment_for, discover, rebind_deployment


def git(path, *args, input=None):
    result = subprocess.run(
        ["git", "-C", path, *args], input=input, capture_output=True, text=True, check=True
    )
    return result.stdout.rstrip("\n")


def make_repo(directory, object_format="sha1"):
    directory.mkdir()
    git(directory, "init", "--quiet", "-b", "main", f"--object-format={object_format}")
    return directory


def add_commit(repo):
    tree = git(repo, "mktree", input="")
    commit = git(
        repo,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit-tree",
        tree,
        input="discovery fixture\n",
    )
    git(repo, "update-ref", "refs/heads/main", commit)
    return commit


@pytest.fixture
def state_home(tmp_path, monkeypatch):
    state_home = tmp_path / "state-home"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    return state_home


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_discovers_unborn_revision_and_shared_linked_worktrees(tmp_path, state_home, object_format):
    path = make_repo(tmp_path / "main worktree", object_format)
    nested = path / "nested"
    nested.mkdir()
    initial = discover(nested)
    assert initial.worktree == path.resolve()
    assert initial.common_dir == (path / ".git").resolve()
    assert initial.object_format == object_format
    assert initial.commit is None

    initial_deployment = deployment_for(initial, create=True)
    commit = add_commit(path)
    linked = tmp_path / "linked worktree"
    git(path, "worktree", "add", "--quiet", "--detach", linked)
    main = discover(path)
    sibling = discover(linked)
    assert sibling.worktree == linked.resolve()
    assert sibling.common_dir == main.common_dir == initial.common_dir
    assert (sibling.device, sibling.inode) == (main.device, main.inode)
    assert main.commit == sibling.commit == commit
    assert sibling.object_format == main.object_format == object_format
    assert set(sibling.worktrees) == {path.resolve(), linked.resolve()}
    assert deployment_for(main) == deployment_for(sibling) == initial_deployment


def test_lookup_is_write_free_before_and_after_explicit_registration(
    tmp_path, state_home, monkeypatch
):
    repo = discover(make_repo(tmp_path / "repo"))
    assert deployment_for(repo) is None
    assert not state_home.exists()
    deployment = deployment_for(repo, create=True)
    state = state_home / "headless-harness"
    registry = state / "registry.sqlite3"
    assert deployment.directory == state / "deployments" / deployment.id
    for directory in (state, state / "deployments", deployment.directory):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(registry.stat().st_mode) == 0o600
    snapshot = sorted(state.rglob("*")), registry.read_bytes(), registry.stat().st_mtime_ns
    original_connect = discovery.sqlite3.connect

    def read_only(database_uri, **options):
        assert database_uri.endswith("?mode=ro")
        return original_connect(database_uri, **options)

    monkeypatch.setattr(discovery.sqlite3, "connect", read_only)
    assert deployment_for(repo) == deployment
    assert (
        sorted(state.rglob("*")),
        registry.read_bytes(),
        registry.stat().st_mtime_ns,
    ) == snapshot


def test_clone_and_cross_format_import_get_distinct_deployments(tmp_path, state_home):
    original_path = make_repo(tmp_path / "original")
    commit = add_commit(original_path)
    clone_path = tmp_path / "clone"
    git(tmp_path, "clone", "--quiet", "--local", original_path, clone_path)
    imported_path = make_repo(tmp_path / "shell-import", "sha256")
    imported_commit = add_commit(imported_path)
    original, clone, imported = (
        discover(path) for path in (original_path, clone_path, imported_path)
    )
    assert clone.commit == original.commit == commit
    assert imported.commit == imported_commit and imported.object_format == "sha256"
    assert git(original_path, "ls-tree", "HEAD") == git(imported_path, "ls-tree", "HEAD")
    primary = deployment_for(original, create=True)
    assert deployment_for(clone) is None
    assert deployment_for(imported) is None
    assert (
        len(
            {
                primary.id,
                deployment_for(clone, create=True).id,
                deployment_for(imported, create=True).id,
            }
        )
        == 3
    )


def test_moved_or_replaced_repository_requires_explicit_rebind(tmp_path, state_home):
    original = make_repo(tmp_path / "original")
    registered = discover(original)
    previous = deployment_for(registered, create=True)
    moved = original.rename(tmp_path / "moved")
    for create in (False, True):
        with pytest.raises(DiscoveryConflict, match="moved .* Explicit rebind required"):
            deployment_for(discover(moved), create=create)

    make_repo(original)
    with pytest.raises(DiscoveryConflict, match="changed since discovery"):
        deployment_for(registered, create=True)
    for create in (False, True):
        with pytest.raises(DiscoveryConflict, match="replaced .* Explicit rebind required"):
            deployment_for(discover(original), create=create)
    assert list((state_home / "headless-harness" / "deployments").iterdir()) == [previous.directory]


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_rebind_commits_the_verified_move_under_the_ledger_writer_reservation(
    tmp_path, state_home, monkeypatch, object_format
):
    original = make_repo(tmp_path / "original", object_format)
    prior = discover(original)
    deployment = deployment_for(prior, create=True)
    store.initialize(deployment.directory, deployment.id)
    moved = discover(original.rename(tmp_path / "moved"))
    prior_transaction = store.transaction
    observed = []

    @contextmanager
    def check_commit_before_release(db):
        with prior_transaction(db):
            yield
            assert deployment_for(moved) == deployment
            ledger = deployment.directory / "state.sqlite3"
            with closing(sqlite3.connect(ledger, timeout=0)) as competitor:
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    competitor.execute("BEGIN IMMEDIATE")
            observed.append(True)

    monkeypatch.setattr(store, "transaction", check_commit_before_release)
    result = rebind_deployment(
        moved, previous_common_dir=prior.common_dir, expected_id=deployment.id
    )
    assert observed == [True]
    assert result == deployment_for(moved) == deployment
    assert list((state_home / "headless-harness" / "deployments").iterdir()) == [
        deployment.directory
    ]


def test_rebind_requires_exact_unoccupied_prior_path_id_and_unbound_same_identity_destination(
    tmp_path, state_home
):
    original = make_repo(tmp_path / "original")
    prior = discover(original)
    deployment = deployment_for(prior, create=True)
    store.initialize(deployment.directory, deployment.id)
    moved = discover(original.rename(tmp_path / "moved"))

    for old_path, expected_id in (
        (prior.common_dir, str(uuid4())),
        (tmp_path / "absent-but-wrong", deployment.id),
    ):
        with pytest.raises(DiscoveryConflict, match="do not match a registration"):
            rebind_deployment(moved, previous_common_dir=old_path, expected_id=expected_id)
    with pytest.raises(DiscoveryConflict, match="exact canonical path"):
        rebind_deployment(moved, previous_common_dir=Path("relative"), expected_id=deployment.id)

    unrelated = discover(make_repo(tmp_path / "unrelated", "sha256"))
    with pytest.raises(DiscoveryConflict, match="filesystem identity and Git object format"):
        rebind_deployment(
            unrelated, previous_common_dir=prior.common_dir, expected_id=deployment.id
        )
    deployment_for(unrelated, create=True)
    with pytest.raises(DiscoveryConflict, match="already has a deployment binding"):
        rebind_deployment(
            unrelated, previous_common_dir=prior.common_dir, expected_id=deployment.id
        )

    make_repo(original)
    with pytest.raises(DiscoveryConflict, match="still exists"):
        rebind_deployment(moved, previous_common_dir=prior.common_dir, expected_id=deployment.id)
    with pytest.raises(DiscoveryConflict, match="moved .* Explicit rebind required"):
        deployment_for(moved)


@pytest.mark.parametrize("ledger_state", ["uninitialized", "active", "unreconciled"])
def test_rebind_refuses_uninitialized_active_or_unreconciled_ledger(
    tmp_path, state_home, ledger_state
):
    original = make_repo(tmp_path / "original")
    prior = discover(original)
    deployment = deployment_for(prior, create=True)
    if ledger_state != "uninitialized":
        store.initialize(deployment.directory, deployment.id)
    if ledger_state == "active":
        with store.connect(deployment.directory, deployment.id) as db:
            reservation = store.reserve_launch(
                db,
                "engine",
                expected_epoch=0,
                config_digest="test-spec",
                role_revision="test-role",
                worktree=str(original),
            )
            store.launch_attempt(db, reservation)
            store.commit_binding(
                db,
                reservation,
                parent="fixture-parent",
                endpoint="fixture-endpoint",
                policy={"kind": "fixture"},
                children=[],
            )
    elif ledger_state == "unreconciled":
        # Simulate an orphan intent in a previously damaged local ledger.
        with closing(sqlite3.connect(deployment.directory / "state.sqlite3")) as db, db:
            db.execute(
                "INSERT INTO launch_intents VALUES ('held', 'missing', 1, 'nonce-hash', 'attempted')"
            )

    moved = discover(original.rename(tmp_path / "moved"))
    reasons = {
        "uninitialized": "reconcile private deployment state",
        "active": "recorded generations",
        "unreconciled": "unreconciled deployment resources",
    }
    with pytest.raises(DiscoveryConflict, match=reasons[ledger_state]):
        rebind_deployment(moved, previous_common_dir=prior.common_dir, expected_id=deployment.id)
    with pytest.raises(DiscoveryConflict, match="moved .* Explicit rebind required"):
        deployment_for(moved)


def test_independent_processes_race_one_registration_across_linked_worktrees(tmp_path, state_home):
    path = make_repo(tmp_path / "main")
    add_commit(path)
    linked = tmp_path / "linked"
    git(path, "worktree", "add", "--quiet", "--detach", linked)
    src = Path(discovery.__file__).resolve().parents[1]
    script = """
import json
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from harness.discovery import discover, deployment_for
deployment = deployment_for(discover(Path(sys.argv[2])), create=True)
print(json.dumps({'id': deployment.id, 'directory': str(deployment.directory)}))
"""

    def register(worktree):
        result = subprocess.run(
            [sys.executable, "-B", "-c", script, src, worktree],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        return json.loads(result.stdout)

    with ThreadPoolExecutor(max_workers=4) as workers:
        receipts = list(workers.map(register, (path, linked, path, linked)))
    assert all(receipt == receipts[0] for receipt in receipts)
    assert len(list((state_home / "headless-harness" / "deployments").iterdir())) == 1


def test_git_environment_cannot_redirect_discovery(tmp_path, monkeypatch):
    requested = make_repo(tmp_path / "requested", "sha256")
    other = make_repo(tmp_path / "other")
    commit = add_commit(requested)
    add_commit(other)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_COMMON_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    discovered = discover(requested)
    assert discovered.worktree == requested.resolve()
    assert discovered.object_format == "sha256"
    assert discovered.commit == commit


@pytest.mark.parametrize("location", ["main", "common", "linked"])
def test_private_state_is_disjoint_from_common_dir_and_all_worktrees(
    tmp_path, monkeypatch, location
):
    path = make_repo(tmp_path / "main")
    add_commit(path)
    linked = tmp_path / "linked"
    git(path, "worktree", "add", "--quiet", "--detach", linked)
    repo = discover(path)
    forbidden = {"main": path, "common": repo.common_dir, "linked": linked}[location] / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(forbidden))
    for create in (False, True):
        with pytest.raises(DiscoveryConflict, match="private state must be outside"):
            deployment_for(repo, create=create)
    assert not forbidden.exists()


def test_symlinked_registry_and_deployment_directory_are_rejected(tmp_path, state_home):
    repo = discover(make_repo(tmp_path / "repo"))
    deployment = deployment_for(repo, create=True)
    registry = state_home / "headless-harness" / "registry.sqlite3"
    backup = registry.rename(tmp_path / "registry-backup.sqlite3")
    registry.symlink_to(backup)
    with pytest.raises(DiscoveryConflict, match="Unsafe private state path"):
        deployment_for(repo)
    registry.unlink()
    backup.rename(registry)

    relocated = deployment.directory.rename(tmp_path / "deployment-backup")
    deployment.directory.symlink_to(relocated, target_is_directory=True)
    with pytest.raises(DiscoveryConflict, match="Unsafe private state path"):
        deployment_for(repo, create=True)


def test_insecure_state_mode_and_symlinked_state_home_are_rejected(
    tmp_path, state_home, monkeypatch
):
    repo = discover(make_repo(tmp_path / "repo"))
    deployment_for(repo, create=True)
    state = state_home / "headless-harness"
    state.chmod(0o755)
    with pytest.raises(DiscoveryConflict, match="owner-only directory"):
        deployment_for(repo)
    alias = tmp_path / "state-alias"
    alias.symlink_to(state_home, target_is_directory=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(alias))
    with pytest.raises(DiscoveryConflict, match="XDG_STATE_HOME"):
        deployment_for(repo, create=True)


@pytest.mark.parametrize(
    ("platform", "suffix"), [("darwin", "Library/Application Support"), ("linux", ".local/state")]
)
def test_platform_default_state_path(tmp_path, monkeypatch, platform, suffix):
    repo = discover(make_repo(tmp_path / "repo"))
    user_home = tmp_path / "user-home"
    user_home.mkdir(mode=0o700)
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: user_home))
    monkeypatch.setattr(discovery.sys, "platform", platform)
    deployment = deployment_for(repo, create=True)
    assert deployment.directory == (
        user_home / suffix / "headless-harness" / "deployments" / deployment.id
    )


def test_discovery_requires_a_git_worktree(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(DiscoveryConflict, match="inspect Git worktree"):
        discover(plain)
    bare = tmp_path / "bare"
    git(tmp_path, "init", "--quiet", "--bare", bare)
    with pytest.raises(DiscoveryConflict, match="inspect Git worktree"):
        discover(bare)
