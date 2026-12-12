"""Operator grants for directional links between registered local deployments."""

import json
import sqlite3
import time
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from . import discovery, mail, store

_FILE = "peer-links.sqlite3"
_SCHEMA = """CREATE TABLE peer_links (
    id TEXT PRIMARY KEY,
    source_deployment TEXT NOT NULL,
    source_lineage TEXT NOT NULL,
    source_epoch INTEGER NOT NULL CHECK(source_epoch > 0),
    source_writer TEXT NOT NULL,
    target_deployment TEXT NOT NULL,
    target_lineage TEXT NOT NULL,
    target_epoch INTEGER NOT NULL CHECK(target_epoch > 0),
    target_writer TEXT NOT NULL,
    created INTEGER NOT NULL,
    revoked INTEGER,
    CHECK(source_deployment <> target_deployment)
)"""
_PAIR = (
    "source_deployment, source_lineage, source_epoch, "
    "target_deployment, target_lineage, target_epoch"
)


@dataclass(frozen=True)
class Actor(mail.Root):
    """The current managed tool caller, including its launcher's receiving endpoint."""

    endpoint: str


class ReturnPending(store.StateConflict):
    """The original job return takes precedence over a peer notification."""


def verify_actor(db, actor):
    from .managed import DISCONNECTED, ENDPOINT_PREFIX

    if not isinstance(actor, Actor) or not isinstance(actor.endpoint, str):
        raise store.StateConflict("Cross-team mail requires the current connected writer.")
    mail._actor(db, actor)
    row = db.execute(
        "SELECT endpoint FROM generations WHERE lineage=? AND epoch=?",
        (actor.lineage, actor.epoch),
    ).fetchone()
    if (
        actor.endpoint != row["endpoint"]
        or not actor.endpoint.startswith(ENDPOINT_PREFIX)
        or actor.endpoint == DISCONNECTED
    ):
        raise store.StateConflict("Cross-team mail requires the current connected writer.")


def _uuid(value, name):
    try:
        if value == str(UUID(value)):
            return value
    except (TypeError, ValueError, AttributeError):
        pass
    raise ValueError(f"Use an exact {name} UUID.")


def _source(repo):
    from .graph import GraphError, require_private_path

    deployment = discovery.deployment_for(repo)
    if deployment is None:
        raise store.StateConflict("Run harness init in the current worktree first.")
    state = deployment.directory.parent.parent
    try:
        require_private_path(state)
    except GraphError:
        raise store.StateConflict("Keep private peer links outside Git workspaces.") from None
    return deployment, state


def configured(deployment):
    return discovery._private_node(deployment.directory.parent.parent / _FILE, directory=False)


def _registration(state, rows, deployment_id):
    row = rows.get(deployment_id)
    if row is None:
        raise store.StateConflict("Peer links require an exact local deployment registration.")
    try:
        deployment, common, worktrees = discovery.registered_worktrees(state, row)
    except (OSError, RuntimeError, discovery.DiscoveryConflict):
        raise store.StateConflict(
            "The peer deployment's Git registration could not be verified."
        ) from None
    return deployment, common, worktrees, (row["device"], row["inode"], row["object_format"])


def _writer(db, registered, lineage, epoch):
    from .managed import ENDPOINT_PREFIX, MODE

    row = db.execute(
        """SELECT g.native_thread,g.endpoint,g.policy,g.worktree
           FROM lineages l JOIN generations g ON (g.lineage,g.epoch)=(l.id,l.epoch)
           JOIN launch_intents i ON (i.lineage,i.epoch)=(g.lineage,g.epoch)
           WHERE l.id=? AND l.epoch=? AND l.retired=0 AND g.phase='active' AND i.phase='adopted'""",
        (lineage, epoch),
    ).fetchone()
    if row is None:
        raise store.StateConflict("The exact peer generation has no current adopted root.")
    try:
        policy = json.loads(row["policy"] or "null")
        thread = _uuid(row["native_thread"], "native thread")
    except ValueError:
        raise store.StateConflict("The peer's native binding could not be verified.") from None
    if (
        not isinstance(policy, dict)
        or policy.get("actor_mode") != MODE
        or policy.get("approval") != "on-request"
        or not (row["endpoint"] or "").startswith(ENDPOINT_PREFIX)
    ):
        raise store.StateConflict("Peer links require a verified managed root at both ends.")
    _, common, worktrees, identity = registered
    worktree = Path(row["worktree"])
    try:
        actual = discovery.discover(worktree)
        verified = (
            actual.worktree == worktree
            and worktree in worktrees
            and actual.common_dir == common
            and (str(actual.device), str(actual.inode), actual.object_format) == identity
        )
    except (OSError, RuntimeError, discovery.DiscoveryConflict):
        verified = False
    if not verified:
        raise store.StateConflict("The peer's adopted worktree no longer matches its registration.")
    return store.fingerprint(thread), row["endpoint"]


@contextmanager
def _bound_pair(state, pair):
    source, source_lineage, source_epoch, target, target_lineage, target_epoch = pair
    registry_state, rows = discovery.registrations()
    if registry_state != state:
        raise store.StateConflict("The local deployment registry changed.")
    rows = {row["deployment_id"]: row for row in rows}
    origin = _registration(state, rows, source)
    destination = _registration(state, rows, target)
    # All cross-team operations lock the two ledgers before opening the route
    # transaction. They never hold a route lock while waiting on a ledger.
    with ExitStack() as stack:
        databases = {
            dep.id: stack.enter_context(store.connect(dep.directory, dep.id, readonly=True))
            for dep in sorted((origin[0], destination[0]), key=lambda dep: dep.id)
        }
        first = _writer(databases[source], origin, source_lineage, source_epoch)
        second = _writer(databases[target], destination, target_lineage, target_epoch)
        if first[0] == second[0]:
            raise store.StateConflict("Peer links cannot address the same native writer.")
        yield databases, first, second


@contextmanager
def _links(state, *, write=False, create=False):
    path = state / _FILE
    if create:
        discovery._create_registry_file(path)
    if not discovery._private_node(path, directory=False):
        if create:
            raise store.StateConflict("The private peer-links database changed during creation.")
        yield None
        return
    if path.lstat().st_nlink != 1:
        raise store.StateConflict("The private peer-links database must have one hard link.")
    discovery._check_registry_journal(path)
    mode = "rw" if write else "ro"
    with closing(
        sqlite3.connect(path.as_uri() + f"?mode={mode}", uri=True, timeout=5, isolation_level=None)
    ) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        with store.transaction(db) if write else _read_transaction(db):
            schema = db.execute("PRAGMA user_version").fetchone()[0]
            if schema == 0 and not db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                if not create:
                    yield None
                    return
                db.execute(_SCHEMA)
                db.execute(
                    f"CREATE UNIQUE INDEX granted_pair ON peer_links({_PAIR}) WHERE revoked IS NULL"
                )
                db.execute("PRAGMA user_version=1")
            elif schema not in (1, 2):
                raise store.StateConflict("Unsupported private peer-links schema.")
            yield db


@contextmanager
def _read_transaction(db):
    db.execute("BEGIN")
    yield


def _project(row):
    return {
        "id": row["id"],
        "source": {k: row[f"source_{k}"] for k in ("deployment", "lineage", "epoch")},
        "target": {k: row[f"target_{k}"] for k in ("deployment", "lineage", "epoch")},
        "status": "granted" if row["revoked"] is None else "revoked",
    }


def create(repo, *, source_lineage, source_epoch, target_deployment, target_lineage, target_epoch):
    """Pair the exact two current managed generations without delivering anything."""
    _uuid(source_lineage, "source lineage")
    _uuid(target_deployment, "target deployment")
    _uuid(target_lineage, "target lineage")
    if any(
        type(epoch) is not int or not 1 <= epoch < 2**63 for epoch in (source_epoch, target_epoch)
    ):
        raise ValueError("Use the exact positive generation epochs.")
    source, state = _source(repo)
    if source.id == target_deployment:
        raise store.StateConflict("Peer links require two distinct deployments.")
    pair = (
        source.id,
        source_lineage,
        source_epoch,
        target_deployment,
        target_lineage,
        target_epoch,
    )
    with _bound_pair(state, pair) as (_, source_writer, target_writer):
        first, second = source_writer[0], target_writer[0]
        with _links(state, write=True, create=True) as db:
            row = db.execute(
                f"""SELECT * FROM peer_links WHERE ({_PAIR}) = (?,?,?,?,?,?)
                    ORDER BY revoked IS NULL DESC LIMIT 1""",
                pair,
            ).fetchone()
            if row is not None:
                if (row["source_writer"], row["target_writer"]) != (first, second):
                    raise store.StateConflict("A paired native writer changed without a new epoch.")
                if row["revoked"] is None:
                    return _project(row)
            link = store.new_id()
            db.execute(
                f"""INSERT INTO peer_links(id,{_PAIR},source_writer,target_writer,created)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (link, *pair, first, second, time.time_ns()),
            )
            return _project(db.execute("SELECT * FROM peer_links WHERE id=?", (link,)).fetchone())


@contextmanager
def authorized(repo, root, link_id, *, side, for_notice=False, check=None):
    """Hold both enrolled writers and the grant stable through a mailbox operation."""
    if side not in ("source", "target"):
        raise ValueError("Invalid peer link direction.")
    _uuid(link_id, "peer link")
    deployment, state = _source(repo)
    lookup = f"""SELECT * FROM peer_links WHERE id=? AND revoked IS NULL
        AND {side}_deployment=? AND {side}_lineage=? AND {side}_epoch=? AND {side}_writer=?"""
    params = (link_id, deployment.id, root.lineage, root.epoch, store.fingerprint(root.thread))
    with _links(state) as db:
        saved = db.execute(lookup, params).fetchone() if db is not None else None
    if saved is None:
        raise store.StateConflict("No current peer grant for this managed root.")
    pair = tuple(saved[k] for k in _PAIR.split(", "))
    with _bound_pair(state, pair) as (databases, first, second):
        verify_actor(databases[deployment.id], root)
        with _links(state, write=True) as db:
            current = db.execute(lookup, params).fetchone() if db is not None else None
            if (
                current is None
                or tuple(current[k] for k in _PAIR.split(", ")) != pair
                or (current["source_writer"], current["target_writer"]) != (first[0], second[0])
            ):
                raise store.StateConflict("The peer grant or a pinned writer has changed.")
            if for_notice:
                if side != "target":
                    raise ValueError("Only the receiving writer can notify.")
                if mail.notice_blocked(databases[deployment.id], root):
                    raise ReturnPending("The receiving root has an outstanding job return.")
            if check:
                check(databases, current)
            yield db, current, second[1]


def remove(repo, link_id):
    """Revoke one known link from either endpoint without changing its history."""
    _uuid(link_id, "peer link")
    deployment, state = _source(repo)
    with _links(state, write=True) as db:
        row = (
            db.execute(
                "SELECT * FROM peer_links WHERE id=? AND ? IN (source_deployment,target_deployment)",
                (link_id, deployment.id),
            ).fetchone()
            if db is not None
            else None
        )
        if row is None:
            raise store.StateConflict("No matching peer link for this deployment.")
        if row["revoked"] is None:
            db.execute("UPDATE peer_links SET revoked=? WHERE id=?", (time.time_ns(), link_id))
            row = db.execute("SELECT * FROM peer_links WHERE id=?", (link_id,)).fetchone()
        return _project(row)


def list_links(repo):
    """Read grant decisions, including revocations, without asserting current connectivity."""
    deployment, state = _source(repo)
    with _links(state) as db:
        if db is None:
            return []
        return [
            _project(row)
            for row in db.execute(
                """SELECT * FROM peer_links WHERE ? IN (source_deployment,target_deployment)
                   ORDER BY created,id""",
                (deployment.id,),
            )
        ]
