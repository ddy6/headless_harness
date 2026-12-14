"""Resolve Git worktrees and bind their common directories to private deployments."""

import os
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import UUID, uuid4

from . import store

_GIT_REDIRECTS = {
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_DIR",
    "GIT_INDEX_FILE",
    "GIT_NAMESPACE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_QUARANTINE_PATH",
    "GIT_REPLACE_REF_BASE",
    "GIT_WORK_TREE",
}
_OID_LENGTH = {"sha1": 40, "sha256": 64}
_REGISTRY_SCHEMA = """
CREATE TABLE registrations (
    deployment_id TEXT PRIMARY KEY,
    common_dir BLOB NOT NULL UNIQUE,
    device TEXT NOT NULL,
    inode TEXT NOT NULL,
    object_format TEXT NOT NULL,
    UNIQUE (device, inode)
)
"""


class DiscoveryConflict(ValueError):
    """An unsafe or ambiguous repository or deployment cannot be bound."""


@dataclass(frozen=True)
class Repository:
    worktree: Path
    common_dir: Path
    object_format: str
    commit: str | None
    device: int | None = None
    inode: int | None = None
    worktrees: tuple[Path, ...] = ()
    partition: str | None = None


@dataclass(frozen=True)
class Deployment:
    id: str
    directory: Path


def _git(path: Path, *args: str, allowed: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess:
    env = {name: value for name, value in os.environ.items() if name not in _GIT_REDIRECTS}
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "-C", path, *args],
            capture_output=True,
            check=False,
            env=env,
        )
    except OSError as error:
        raise DiscoveryConflict(f"Could not run Git for {path}: {error}") from error
    if result.returncode not in allowed:
        detail = os.fsdecode(result.stderr).strip() or f"Git exited with {result.returncode}"
        raise DiscoveryConflict(f"Could not inspect Git worktree {path}: {detail}")
    return result


def _line(output: bytes) -> str:
    return os.fsdecode(output.removesuffix(b"\n"))


def _repository_fields(path: Path) -> tuple[str, Path, Path, str | None]:
    result = _git(
        path,
        "rev-parse",
        "--path-format=absolute",
        "--show-object-format=storage",
        "--show-toplevel",
        "--git-common-dir",
        "--verify",
        "--quiet",
        "HEAD^{commit}",
        allowed=(0, 1),
    )
    fields = result.stdout.removesuffix(b"\n").split(b"\n")
    has_commit = result.returncode == 0
    if len(fields) == (4 if has_commit else 3) and all(fields):
        object_format, top, common = map(os.fsdecode, fields[:3])
        commit = os.fsdecode(fields[3]) if has_commit else None
    else:
        # Git cannot NUL-frame these rev-parse fields. Read them separately if a
        # path contains LF, including a trailing LF, or the batch is incomplete.
        top = _line(_git(path, "rev-parse", "--show-toplevel").stdout)
        common = _line(_git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout)
        object_format = _line(_git(path, "rev-parse", "--show-object-format=storage").stdout)
        head = _git(path, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", allowed=(0, 1))
        commit = _line(head.stdout) if head.returncode == 0 else None
    if object_format not in _OID_LENGTH:
        raise DiscoveryConflict(f"Unsupported Git storage object format: {object_format!r}")
    if commit is not None and (
        len(commit) != _OID_LENGTH[object_format]
        or any(c not in "0123456789abcdef" for c in commit)
    ):
        raise DiscoveryConflict("Git returned an invalid storage-format HEAD object ID.")
    top, common = Path(top), Path(common)
    if not top.is_absolute() or not common.is_absolute():
        raise DiscoveryConflict("Git did not return absolute repository paths.")
    return object_format, top, common, commit


def _verify_unborn(worktree: Path, common_dir: Path, object_format: str, listing: bytes) -> None:
    # A failed peel may instead be a detached missing object or a broken ref.
    # Git already resolved the symbolic chain in the worktree listing. Reuse
    # only the exact single main worktree record with an unborn HEAD. For
    # linked, ambiguous or unfamiliar records ask Git about HEAD directly.
    fields = listing.split(b"\0")
    if (
        common_dir == worktree / ".git"
        and len(fields) == 5
        and fields[0] == b"worktree " + os.fsencode(worktree)
        and fields[1] == b"HEAD " + b"0" * _OID_LENGTH[object_format]
        and fields[2].startswith(b"branch refs/heads/")
        and fields[3:] == [b"", b""]
    ):
        ref = os.fsdecode(fields[2].removeprefix(b"branch "))
    else:
        symbolic = _git(worktree, "symbolic-ref", "--quiet", "HEAD", allowed=(0, 1))
        ref = _line(symbolic.stdout) if symbolic.returncode == 0 else ""
    if ref.startswith("refs/heads/"):
        exists = _git(worktree, "show-ref", "--verify", "--quiet", ref, allowed=(0, 1))
        if exists.returncode == 1:
            return
    raise DiscoveryConflict(f"HEAD is neither a commit nor an unborn branch in {worktree}")


def discover(path: Path) -> Repository:
    """Read Git's canonical worktree, common directory and storage-format revision."""
    try:
        path = path.resolve(strict=True)
        if not path.is_dir():
            raise DiscoveryConflict(f"Git discovery requires a directory: {path}")
        object_format, top, common, commit = _repository_fields(path)
        worktree = top.resolve(strict=True)
        if not path.is_relative_to(worktree):
            raise DiscoveryConflict(
                f"Git reported a worktree outside the requested directory: {worktree}"
            )
        common_dir = common.resolve(strict=True)
        identity = common_dir.stat()
        if not stat.S_ISDIR(identity.st_mode):
            raise DiscoveryConflict(f"Git common directory is not a directory: {common_dir}")
        output = _git(worktree, "worktree", "list", "--porcelain", "-z").stdout
        if commit is None:
            _verify_unborn(worktree, common_dir, object_format, output)
        worktrees = tuple(
            Path(os.fsdecode(record.removeprefix(b"worktree "))).resolve()
            for record in output.split(b"\x00")
            if record.startswith(b"worktree ")
        )
    except (OSError, RuntimeError) as error:
        raise DiscoveryConflict(f"Could not resolve Git worktree {path}: {error}") from error
    return Repository(
        worktree,
        common_dir,
        object_format,
        commit,
        identity.st_dev,
        identity.st_ino,
        worktrees,
    )


def _state_directory(repo: Repository | None = None) -> Path:
    override = os.environ.get("XDG_STATE_HOME")
    if override:
        base = Path(override)
        if not base.is_absolute() or base.is_symlink():
            raise DiscoveryConflict("XDG_STATE_HOME must be an absolute directory, not a symlink")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path.home() / ".local" / "state"
    target = base / "headless-harness"
    if target.is_symlink():
        raise DiscoveryConflict(f"Harness private state directory is a symlink: {target}")
    state = target.resolve()
    if repo is not None and any(
        state.is_relative_to(path) for path in (repo.worktree, repo.common_dir, *repo.worktrees)
    ):
        raise DiscoveryConflict(
            "Harness private state must be outside all repository worktrees and the Git common directory"
        )
    return state


def _private_node(path: Path, *, directory: bool) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    mode = 0o700 if directory else 0o600
    if not kind(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != mode:
        raise DiscoveryConflict(
            f"Unsafe private state path {path}. Expected an owner-only {'directory' if directory else 'file'} with mode {mode:04o}"
        )
    return True


def _make_private_directory(path: Path) -> None:
    if _private_node(path, directory=True):
        return
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.mkdir(exist_ok=True, mode=0o700)
    _private_node(path, directory=True)


def _create_registry_file(path: Path) -> None:
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return
    os.close(descriptor)


def _schema_ready(connection: sqlite3.Connection, create: bool) -> bool:
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version in (1, 2):
        return True
    if version != 0 or connection.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
        raise DiscoveryConflict("Unrecognized deployment registry schema")
    if not create:
        return False
    connection.execute(_REGISTRY_SCHEMA)
    connection.execute("PRAGMA user_version = 1")
    return True


def _lookup(
    connection: sqlite3.Connection, repo: Repository, identity: os.stat_result
) -> str | None:
    path = os.fsencode(repo.common_dir)
    device, inode = str(identity.st_dev), str(identity.st_ino)
    match = connection.execute(
        "SELECT deployment_id, device, inode, object_format FROM registrations WHERE common_dir = ?",
        (path,),
    ).fetchone()
    if match is not None:
        deployment_id, old_device, old_inode, old_format = match
        if (device, inode, repo.object_format) != (old_device, old_inode, old_format):
            raise DiscoveryConflict(
                f"Git common directory was replaced at {repo.common_dir}. Explicit rebind required"
            )
        return deployment_id
    previous = connection.execute(
        "SELECT common_dir FROM registrations WHERE device = ? AND inode = ?", (device, inode)
    ).fetchone()
    if previous is not None:
        raise DiscoveryConflict(
            f"Git common directory moved from {os.fsdecode(previous[0])} to {repo.common_dir}. Explicit rebind required"
        )
    return None


def _registered_deployment(state: Path, deployment_id: str) -> Deployment:
    try:
        canonical_id = str(UUID(deployment_id))
    except (AttributeError, TypeError, ValueError) as error:
        raise DiscoveryConflict("Malformed deployment ID in the private registry") from error
    if deployment_id != canonical_id:
        raise DiscoveryConflict("Malformed deployment ID in the private registry")
    deployments = state / "deployments"
    directory = deployments / deployment_id
    if not _private_node(deployments, directory=True) or not _private_node(
        directory, directory=True
    ):
        raise DiscoveryConflict(f"Registered deployment directory is missing: {directory}")
    return Deployment(deployment_id, directory)


def _resolve_deployment(
    connection: sqlite3.Connection,
    state: Path,
    repo: Repository,
    identity: os.stat_result,
    create: bool,
) -> Deployment | None:
    if not _schema_ready(connection, create):
        return None
    deployment_id = _lookup(connection, repo, identity)
    if repo.partition:
        if not deployment_id or connection.execute("PRAGMA user_version").fetchone()[0] != 2:
            raise DiscoveryConflict("Independent registration unavailable.")
        match = connection.execute(
            "SELECT checkout, device, inode FROM sidecars WHERE parent=? AND deployment_id=?",
            (deployment_id, repo.partition),
        ).fetchone()
        st = repo.worktree.stat()
        if match != (os.fsencode(repo.worktree), str(st.st_dev), str(st.st_ino)):
            raise DiscoveryConflict("The independent registration changed checkout.")
        return _registered_deployment(state, repo.partition)
    if deployment_id is not None:
        return _registered_deployment(state, deployment_id)
    if not create:
        return None

    deployments = state / "deployments"
    _make_private_directory(deployments)
    deployment_id = str(uuid4())
    directory = deployments / deployment_id
    # Materialize before commit so a visible registration always has its state directory.
    directory.mkdir(mode=0o700)
    _private_node(directory, directory=True)
    connection.execute(
        "INSERT INTO registrations VALUES (?, ?, ?, ?, ?)",
        (
            deployment_id,
            os.fsencode(repo.common_dir),
            str(identity.st_dev),
            str(identity.st_ino),
            repo.object_format,
        ),
    )
    return Deployment(deployment_id, directory)


def _common_identity(repo: Repository) -> os.stat_result:
    try:
        current = repo.common_dir.resolve(strict=True)
        identity = current.stat()
    except (OSError, RuntimeError) as error:
        raise DiscoveryConflict(
            f"Git common directory is unavailable since discovery: {error}"
        ) from error
    if current != repo.common_dir or not stat.S_ISDIR(identity.st_mode):
        raise DiscoveryConflict("Git common directory changed since discovery")
    if repo.device is not None and (identity.st_dev, identity.st_ino) != (repo.device, repo.inode):
        raise DiscoveryConflict(
            "Git common directory changed since discovery. Explicit rebind required"
        )
    return identity


def deployment_for(repo: Repository, *, create: bool = False) -> Deployment | None:
    """Look up a deployment, or serialize an explicit private registration."""
    try:
        identity = _common_identity(repo)
        state = _state_directory(repo)
        if create:
            _make_private_directory(state)
        elif not _private_node(state, directory=True):
            return None
        registry = state / "registry.sqlite3"
        if create:
            _create_registry_file(registry)
        if not _private_node(registry, directory=False):
            return None
        if not create:
            # Harness registries use rollback journals. Opening an externally converted
            # WAL registry even with mode=ro can create shared-memory sidecars.
            _check_registry_journal(registry)
        mode = "rw" if create else "ro"
        with closing(
            sqlite3.connect(registry.as_uri() + f"?mode={mode}", uri=True, timeout=5)
        ) as connection:
            connection.execute("BEGIN IMMEDIATE" if create else "BEGIN")
            with connection:
                return _resolve_deployment(connection, state, repo, identity, create)
    except (OSError, RuntimeError, sqlite3.Error) as error:
        raise DiscoveryConflict(f"Could not access private deployment registry: {error}") from error


def _check_registry_journal(registry):
    with registry.open("rb") as stream:
        stream.seek(18)
        if 2 in stream.read(2):
            raise DiscoveryConflict("Registry WAL mode is unsupported for inspection")


def registrations():
    """Snapshot only this install's existing registration rows, without creating state."""
    state = _state_directory()
    registry = state / "registry.sqlite3"
    if not _private_node(state, directory=True) or not _private_node(registry, directory=False):
        return state, []
    _check_registry_journal(registry)
    with closing(sqlite3.connect(registry.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if not _schema_ready(db, create=False):
            return state, []
        rows = [dict(row) for row in db.execute("SELECT * FROM registrations ORDER BY common_dir")]
        if db.execute("PRAGMA user_version").fetchone()[0] == 2:
            parents = {r["deployment_id"]: r for r in rows}
            for side in db.execute("SELECT * FROM sidecars ORDER BY deployment_id"):
                parent = parents.get(side["parent"])
                if not parent or side["deployment_id"] in parents:
                    raise DiscoveryConflict("Ambiguous independent registration.")
                parent.setdefault("excluded", []).append(side["alias"])
                rows.append(
                    dict(
                        deployment_id=side["deployment_id"],
                        common_dir=parent["common_dir"],
                        device=parent["device"],
                        inode=parent["inode"],
                        object_format=parent["object_format"],
                        independent=side["alias"],
                        checkout=side["checkout"],
                        checkout_device=side["device"],
                        checkout_inode=side["inode"],
                    )
                )
        return state, rows


def registered_worktrees(state, row):
    """Verify the registered common directory before asking Git about its own worktrees."""
    common = Path(os.fsdecode(row["common_dir"]))
    info = common.stat()
    if common.resolve(strict=True) != common or (str(info.st_dev), str(info.st_ino)) != (
        row["device"],
        row["inode"],
    ):
        raise DiscoveryConflict("The registered Git directory moved or changed identity.")
    dep = _registered_deployment(state, row["deployment_id"])
    args = ("--git-dir", str(common))
    if (
        _line(_git(common, *args, "rev-parse", "--show-object-format=storage").stdout)
        != row["object_format"]
    ):
        raise DiscoveryConflict("The registered Git object format changed.")
    records = _git(common, *args, "worktree", "list", "--porcelain", "-z").stdout.split(b"\x00")
    paths = [Path(os.fsdecode(record[9:])) for record in records if record.startswith(b"worktree ")]
    if any(state.is_relative_to(p.resolve()) for p in (common, *paths)):
        raise DiscoveryConflict("Private state must be outside every worktree.")
    if "independent" in row:
        checkout = Path(os.fsdecode(row["checkout"]))
        st = checkout.stat()
        if (
            checkout not in paths
            or checkout.resolve(strict=True) != checkout
            or (str(st.st_dev), str(st.st_ino)) != (row["checkout_device"], row["checkout_inode"])
        ):
            raise DiscoveryConflict("The independent checkout is no longer registered.")
        paths = [checkout]
    return dep, common, paths


def _require_absent(previous: Path) -> None:
    if not previous.is_absolute() or previous.resolve() != previous:
        raise DiscoveryConflict("Previous Git common directory must be the exact canonical path")
    try:
        previous.lstat()
    except FileNotFoundError:
        return
    raise DiscoveryConflict(
        "Previous Git common directory still exists. Rebind requires an absent prior location"
    )


def rebind_deployment(
    repo: Repository, *, previous_common_dir: Path, expected_id: str
) -> Deployment:
    """Move an unused deployment's binding after verifying a same-filesystem move."""
    try:
        _require_absent(previous_common_dir)
        identity = _common_identity(repo)
        state = _state_directory(repo)
        registry = state / "registry.sqlite3"
        if not _private_node(state, directory=True) or not _private_node(registry, directory=False):
            raise DiscoveryConflict("No private registration is available to rebind")
        previous = os.fsencode(previous_common_dir)
        target = os.fsencode(repo.common_dir)
        with closing(
            sqlite3.connect(registry.as_uri() + "?mode=rw", uri=True, timeout=5)
        ) as connection:
            connection.execute("BEGIN IMMEDIATE")
            with connection:
                if not _schema_ready(connection, create=False):
                    raise DiscoveryConflict("No private registration is available to rebind")
                old_record = connection.execute(
                    "SELECT deployment_id, device, inode, object_format FROM registrations WHERE common_dir = ?",
                    (previous,),
                ).fetchone()
                if old_record is None or old_record[0] != expected_id:
                    raise DiscoveryConflict(
                        "Previous common directory and expected deployment ID do not match a registration"
                    )
                if connection.execute(
                    "SELECT 1 FROM registrations WHERE common_dir = ?", (target,)
                ).fetchone():
                    raise DiscoveryConflict(
                        "Destination Git common directory already has a deployment binding"
                    )
                if old_record[1:] != (
                    str(identity.st_dev),
                    str(identity.st_ino),
                    repo.object_format,
                ):
                    raise DiscoveryConflict(
                        "Destination does not match the previous filesystem identity and Git object format"
                    )

                if (
                    connection.execute("PRAGMA user_version").fetchone()[0] == 2
                    and connection.execute(
                        "SELECT 1 FROM sidecars WHERE parent=?", (expected_id,)
                    ).fetchone()
                ):
                    raise DiscoveryConflict(
                        "Reconcile independent registrations before moving this deployment."
                    )
                deployment = _registered_deployment(state, expected_id)
                with (
                    store.connect(deployment.directory, deployment.id) as db,
                    store.transaction(db),
                ):
                    if db.execute("SELECT 1 FROM generations LIMIT 1").fetchone():
                        raise DiscoveryConflict(
                            "Rebind is unavailable for a deployment with recorded generations"
                        )
                    if any(
                        db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
                        for table in ("launch_intents", "child_bindings", "effects")
                    ):
                        raise DiscoveryConflict(
                            "Rebind is held by unreconciled deployment resources"
                        )
                    _require_absent(previous_common_dir)
                    current = _common_identity(repo)
                    if (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino):
                        raise DiscoveryConflict(
                            "Destination Git common directory changed during rebind"
                        )
                    connection.execute(
                        "UPDATE registrations SET common_dir = ? WHERE deployment_id = ?",
                        (target, expected_id),
                    )
                    # Publish the move while launch and effect writers remain fenced out.
                    connection.commit()
                return deployment
    except (OSError, RuntimeError, sqlite3.Error, store.StateConflict) as error:
        raise DiscoveryConflict(
            f"Could not reconcile private deployment state for rebind: {error}"
        ) from error


def membership(deployment):
    _, rows = registrations()
    return next((r for r in rows if r["deployment_id"] == deployment.id), {})


def shared(deployment):
    if not deployment:
        return False
    row = membership(deployment)
    return bool(row.get("independent") or row.get("excluded"))


def for_seat(repo, alias):
    """Select a registered seat partition. Never fall back from a stale independent binding."""
    _, rows = registrations()
    matches = [
        r
        for r in rows
        if r.get("independent") == alias and os.fsdecode(r["common_dir"]) == str(repo.common_dir)
    ]
    if not matches and not repo.partition:
        return repo
    if len(matches) != 1 or repo.partition not in (None, matches[0]["deployment_id"]):
        raise DiscoveryConflict("This seat belongs to another registration.")
    selected = replace(repo, partition=matches[0]["deployment_id"])
    if not deployment_for(selected):
        raise DiscoveryConflict("Independent registration unavailable.")
    return selected


def register_independent(repo, parent, alias):
    """Called under the names and original ledger locks, before first use only."""
    state = _state_directory(repo)
    path = state / "registry.sqlite3"
    _check_registry_journal(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not _schema_ready(db, False) or _lookup(db, repo, _common_identity(repo)) != parent.id:
            raise DiscoveryConflict("Original deployment changed.")
        if db.execute("PRAGMA user_version").fetchone()[0] == 1:
            db.execute("""CREATE TABLE sidecars(
                deployment_id TEXT PRIMARY KEY, parent TEXT NOT NULL REFERENCES registrations(deployment_id),
                alias TEXT NOT NULL, checkout BLOB NOT NULL, device TEXT NOT NULL, inode TEXT NOT NULL,
                UNIQUE(parent,alias))""")
            # An old client must not open a moved seat in the primary ledger.
            db.execute("PRAGMA user_version=2")
        if db.execute(
            "SELECT 1 FROM sidecars WHERE parent=? AND alias=?", (parent.id, alias)
        ).fetchone():
            raise DiscoveryConflict("Independent seat already registered.")
        identifier = str(uuid4())
        directory = parent.directory.parent / identifier
        directory.mkdir(mode=0o700)
        store.initialize(directory, identifier)
        st = repo.worktree.stat()
        db.execute(
            "INSERT INTO sidecars VALUES(?,?,?,?,?,?)",
            (
                identifier,
                parent.id,
                alias,
                os.fsencode(repo.worktree),
                str(st.st_dev),
                str(st.st_ino),
            ),
        )
    return identifier
