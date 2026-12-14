import json
import os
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


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_discovery_batches_git_processes_for_unborn_and_committed_repos(
    tmp_path, monkeypatch, object_format
):
    path = make_repo(tmp_path / "base", object_format)
    calls = []
    original_git = discovery._git

    def count_git(path, *args, **kwargs):
        calls.append(args)
        return original_git(path, *args, **kwargs)

    monkeypatch.setattr(discovery, "_git", count_git)
    assert discover(path).commit is None
    assert [call[0] for call in calls] == ["rev-parse", "worktree", "show-ref"]
    assert calls[0][-1] == "HEAD^{commit}"
    assert calls[2] == ("show-ref", "--verify", "--quiet", "refs/heads/main")

    commit = add_commit(path)
    calls.clear()
    assert discover(path).commit == commit
    assert [call[0] for call in calls] == ["rev-parse", "worktree"]


@pytest.mark.parametrize("case", ["other-path", "extra-record", "nonzero", "detached", "truncated"])
def test_unborn_requires_exact_worktree_evidence_or_direct_head(tmp_path, monkeypatch, case):
    path = make_repo(tmp_path / "base").resolve()
    # A plausible but untrusted branch in a different record must never
    # substitute for this worktree's symbolic HEAD.
    fields = [b"worktree " + os.fsencode(path), b"HEAD " + b"0" * 40, b"branch refs/heads/other"]
    if case == "other-path":
        fields[0] += b"-other"
    elif case == "extra-record":
        fields.extend([b"", *fields])
    elif case == "nonzero":
        fields[1] = b"HEAD " + b"1" * 40
    elif case == "detached":
        fields[2] = b"detached"
    listing = b"\0".join(fields) + (b"\0" if case == "truncated" else b"\0\0")
    calls = []
    original = discovery._git

    def record(root, *args, **kwargs):
        calls.append(args)
        return original(root, *args, **kwargs)

    monkeypatch.setattr(discovery, "_git", record)
    discovery._verify_unborn(path, path / ".git", "sha1", listing)
    assert calls == [
        ("symbolic-ref", "--quiet", "HEAD"),
        ("show-ref", "--verify", "--quiet", "refs/heads/main"),
    ]


def test_discovery_keeps_embedded_and_trailing_newlines_in_paths(tmp_path):
    path = make_repo(tmp_path / "embedded\nnewline\n", "sha256")
    nested = path / "subdirectory"
    nested.mkdir()
    assert discover(nested).commit is None
    commit = add_commit(path)
    repo = discover(nested)
    assert repo.worktree == path.resolve()
    assert repo.common_dir == (path / ".git").resolve()
    assert repo.worktrees == (repo.worktree,)
    assert repo.object_format == "sha256" and repo.commit == commit


@pytest.mark.skipif(sys.platform == "darwin", reason="Darwin filesystems require UTF-8 path names")
def test_discovery_keeps_non_utf8_path_bytes(tmp_path):
    path = make_repo(tmp_path / os.fsdecode(b"raw-path-\xff"), "sha256")
    repo = discover(path)
    assert os.fsencode(repo.worktree.name) == b"raw-path-\xff"
    assert repo.common_dir == repo.worktree / ".git"
    assert repo.worktrees == (repo.worktree,)
    assert repo.commit is None


def test_git_batch_decodes_opaque_path_bytes_without_replacing_them(tmp_path, monkeypatch):
    root = os.fsencode(tmp_path) + b"/raw-\xff"
    common = root + b"/.git"
    oid = b"1" * 64
    stdout = b"\n".join([b"sha256", root, common, oid, b""])

    def batch(_, *args, **kwargs):
        assert args[-1] == "HEAD^{commit}"
        return subprocess.CompletedProcess(args, 0, stdout=stdout)

    monkeypatch.setattr(discovery, "_git", batch)
    object_format, worktree, common_dir, commit = discovery._repository_fields(tmp_path)
    assert object_format == "sha256" and commit == oid.decode("ascii")
    assert os.fsencode(worktree) == root and os.fsencode(common_dir) == common


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
@pytest.mark.parametrize(
    "case",
    ["broken-ref", "missing-object", "zero-ref", "detached-missing", "non-head-symref", "tree-tip"],
)
def test_discovery_rejects_noncommit_heads_that_are_not_unborn(tmp_path, object_format, case):
    path = make_repo(tmp_path / "repo", object_format)
    missing_oid = "9" * (40 if object_format == "sha1" else 64)
    gitdir = path / ".git"
    if case == "detached-missing":
        (gitdir / "HEAD").write_text(missing_oid + "\n", encoding="ascii")
    elif case == "non-head-symref":
        git(path, "symbolic-ref", "HEAD", "refs/remotes/fixture/missing")
    else:
        tip = {
            "broken-ref": "broken ref data",
            "missing-object": missing_oid,
            "zero-ref": "0" * len(missing_oid),
        }.get(case)
        if tip is None:
            tip = git(path, "mktree", input="")
        (gitdir / "refs/heads/main").write_text(tip + "\n", encoding="ascii")
    with pytest.raises(
        DiscoveryConflict,
        match="neither a commit nor an unborn branch|Could not inspect Git worktree",
    ):
        discover(path)


def test_discovery_peels_a_tag_and_accepts_an_unborn_branch_symref_chain(tmp_path):
    path = make_repo(tmp_path / "repo")
    git(path, "symbolic-ref", "refs/heads/other", "refs/heads/missing")
    git(path, "symbolic-ref", "HEAD", "refs/heads/other")
    assert discover(path).commit is None
    commit = add_commit(path)
    git(
        path,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "tag",
        "-a",
        "-m",
        "discovery fixture",
        "fixture-tag",
        commit,
    )
    assert git(path, "rev-parse", "refs/tags/fixture-tag") != commit
    git(path, "symbolic-ref", "HEAD", "refs/tags/fixture-tag")
    assert discover(path).commit == commit


def test_discovery_verifies_unborn_head_in_separate_git_directory(tmp_path):
    path = tmp_path / "project"
    path.mkdir()
    common = tmp_path / "separate Git data"
    git(path, "init", "-q", "-b", "main", "--separate-git-dir", common)
    repo = discover(path)
    assert repo.commit is None and repo.common_dir == common.resolve()
    assert repo.worktree == path.resolve()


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
