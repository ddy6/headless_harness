"""Private deployment state. Each external attempt has one committed reservation."""

import fcntl
import hashlib
import json
import os
import secrets
import sqlite3
import stat
import time
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4

from . import __version__
from .job_schema import SCHEMA as JOB_SCHEMA
from .lifecycle_schema import SCHEMA as LIFECYCLE_SCHEMA
from .mail_schema import SCHEMA as MAIL_SCHEMA
from .retention_schema import SCHEMA as RETENTION_SCHEMA
from .slot_schema import RECEIPTS as SLOT_RECEIPTS
from .slot_schema import SCHEMA as SLOT_SCHEMA
from .wait_schema import SCHEMA as WAIT_SCHEMA


class StateConflict(ValueError):
    """The expected identity, epoch or version differs from persisted state."""


class UnresolvedEffect(RuntimeError):
    """A previous outside attempt may have taken effect."""


MIGRATIONS = (
    (
        "CREATE TABLE deployment (id TEXT PRIMARY KEY)",
        """CREATE TABLE lineages (
            id TEXT PRIMARY KEY, alias TEXT NOT NULL, epoch INTEGER NOT NULL DEFAULT 0,
            retired INTEGER NOT NULL DEFAULT 0 CHECK (retired IN (0,1)))""",
        "CREATE UNIQUE INDEX live_alias ON lineages(alias) WHERE retired=0",
        """CREATE TABLE generations (
            lineage TEXT NOT NULL REFERENCES lineages(id), epoch INTEGER NOT NULL CHECK(epoch>0),
            phase TEXT NOT NULL CHECK(phase IN ('reserved','active','parked','retired','superseded')),
            config_digest TEXT NOT NULL, role_revision TEXT NOT NULL, worktree TEXT NOT NULL,
            native_thread TEXT UNIQUE, endpoint TEXT, policy TEXT, PRIMARY KEY(lineage, epoch))""",
        """CREATE TABLE launch_intents (
            id TEXT PRIMARY KEY, lineage TEXT NOT NULL, epoch INTEGER NOT NULL,
            nonce_hash TEXT NOT NULL, phase TEXT NOT NULL CHECK(phase IN ('reserved','attempted','adopted','failed')),
            UNIQUE(lineage,epoch), FOREIGN KEY(lineage,epoch) REFERENCES generations(lineage,epoch))""",
        """CREATE TABLE child_bindings (
            child TEXT PRIMARY KEY, parent TEXT NOT NULL, lineage TEXT NOT NULL, epoch INTEGER NOT NULL,
            slot TEXT NOT NULL, ordinal INTEGER NOT NULL CHECK(ordinal>=0), role TEXT NOT NULL,
            model TEXT NOT NULL, effort TEXT NOT NULL, UNIQUE(lineage,epoch,slot,ordinal),
            FOREIGN KEY(lineage,epoch) REFERENCES generations(lineage,epoch))""",
        """CREATE TABLE effects (
            id TEXT PRIMARY KEY, lineage TEXT NOT NULL, epoch INTEGER NOT NULL,
            kind TEXT NOT NULL, request_hash TEXT NOT NULL, status TEXT NOT NULL
            CHECK(status IN ('unknown','confirmed','denied')), receipt TEXT,
            FOREIGN KEY(lineage,epoch) REFERENCES generations(lineage,epoch))""",
        """CREATE TABLE events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, lineage TEXT REFERENCES lineages(id),
            epoch INTEGER, detail TEXT NOT NULL)""",
    ),
    (
        "CREATE INDEX effect_owner_status ON effects(lineage,epoch,status)",
        "CREATE INDEX event_owner_order ON events(lineage,seq)",
    ),
    (
        """CREATE TABLE launch_specs (
            intent TEXT PRIMARY KEY REFERENCES launch_intents(id),
            spec TEXT NOT NULL, cli_version TEXT)""",
    ),
    MAIL_SCHEMA,
    WAIT_SCHEMA,
    (*JOB_SCHEMA, *LIFECYCLE_SCHEMA),
    SLOT_SCHEMA,
    SLOT_RECEIPTS,
    RETENTION_SCHEMA,
)


def encoded(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def new_id() -> str:
    return str(uuid4())


def private_dir(directory: Path) -> None:
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise StateConflict("Deployment state requires an owner-only directory.")


_rollback_actions = ContextVar("rollback_actions", default=None)


def on_rollback(db, action, *args):
    """Tie a file reservation to the enclosing ledger write, including batched mail."""
    current = _rollback_actions.get()
    if current is None or current[0] is not db or not db.in_transaction:
        raise StateConflict("File publication requires the original ledger transaction.")
    current[1].append((action, args))


@contextmanager
def transaction(db: sqlite3.Connection):
    db.execute("BEGIN IMMEDIATE")
    actions = []
    token = _rollback_actions.set((db, actions))
    try:
        yield
        db.commit()
    except BaseException:
        # A lost commit response can leave a durable record. Only undo files
        # after a known rollback, still under the deployment writer lock.
        active = db.in_transaction
        db.rollback()
        if active:
            for action, args in reversed(actions):
                action(*args)
        raise
    finally:
        _rollback_actions.reset(token)


def event(db, kind: str, lineage: str | None, epoch: int | None, detail: dict) -> None:
    db.execute(
        "INSERT INTO events(kind,lineage,epoch,detail) VALUES(?,?,?,?)",
        (kind, lineage, epoch, encoded(detail)),
    )


def _backup(path: Path, version: int, deployment_id: str) -> None:
    directory = path.parent / "backups"
    directory.mkdir(mode=0o700, exist_ok=True)
    private_dir(directory)
    snapshot = directory / f"before-v{version}-migration-{new_id()}.pending"
    fd = os.open(snapshot, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    # The migrating connection holds a write reservation. A separate reader sees committed WAL state.
    with (
        closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as old,
        closing(sqlite3.connect(snapshot)) as backup,
    ):
        old.backup(backup)
        specs = [
            dict(zip(("lineage", "epoch", "config_digest", "role_revision"), row))
            for row in backup.execute(
                "SELECT lineage,epoch,config_digest,role_revision FROM generations ORDER BY lineage,epoch"
            )
        ]
    attachments = path.parent / "attachments"
    hashes = {}
    if attachments.exists():
        private_dir(attachments)
        for asset in sorted(attachments.iterdir()):
            if asset.is_symlink() or not asset.is_file():
                raise StateConflict("Unexpected attachment entry during migration backup.")
            with asset.open("rb") as stream:
                hashes[asset.name] = hashlib.file_digest(stream, "sha256").hexdigest()
    with snapshot.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    metadata = {
        "deployment": deployment_id,
        "harness_version": __version__,
        "from_version": version,
        "database_sha256": digest,
        "generation_specs": specs,
        "attachment_sha256": hashes,
    }
    fd = os.open(snapshot.with_suffix(".json"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(encoded(metadata) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    snapshot.replace(snapshot.with_suffix(".sqlite3"))


@contextmanager
def ledger_lock(directory: Path, *, readonly: bool):
    private_dir(directory)
    if not readonly and os.path.lexists(directory / "recovery.json"):
        raise StateConflict("This recovery image is isolated and read-only.")
    lock = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    mode = fcntl.LOCK_SH if readonly else fcntl.LOCK_EX
    deadline = time.monotonic() + 5
    try:
        while True:
            try:
                fcntl.flock(lock, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise StateConflict("The deployment ledger is busy.")
                time.sleep(0.02)
        yield
    finally:
        os.close(lock)


def initialize(directory: Path, deployment_id: str) -> None:
    """Initialize or migrate under a SQLite write reservation."""
    with ledger_lock(directory, readonly=False):
        _initialize(directory, deployment_id)


def _initialize(directory: Path, deployment_id: str) -> None:
    path = directory.resolve() / "state.sqlite3"
    marker = directory / "initialized.json"
    initialized = check_marker(marker, deployment_id)
    if initialized and not path.is_file():
        raise StateConflict("The initialized deployment database is missing. Reconcile its backup.")
    flags = os.O_RDWR | os.O_NOFOLLOW
    fd = os.open(path, flags if initialized else flags | os.O_CREAT, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise StateConflict("Deployment database requires an owner-only regular file.")
    finally:
        os.close(fd)
    with closing(sqlite3.connect(path, timeout=5, isolation_level=None)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=5000")
        with transaction(db):
            current = db.execute("PRAGMA user_version").fetchone()[0]
            if initialized and current == 0:
                raise StateConflict(
                    "The initialized ledger lost its schema. Reconcile it before writing."
                )
            if current == 0 and db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                raise StateConflict("Unrecognized unversioned database in this deployment.")
            if current > len(MIGRATIONS):
                raise StateConflict("The database needs a newer Harness version.")
            if current and db.execute("SELECT id FROM deployment").fetchall() != [(deployment_id,)]:
                raise StateConflict("The registered deployment does not match this database.")
            if 0 < current < len(MIGRATIONS):
                _backup(path, current, deployment_id)
            for number, statements in enumerate(MIGRATIONS[current:], current + 1):
                for statement in statements:
                    db.execute(statement)
                db.execute(f"PRAGMA user_version={number}")
            if current == 0:
                db.execute("INSERT INTO deployment VALUES(?)", (deployment_id,))
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise StateConflict("Deployment storage must support SQLite WAL.")
        if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            raise UnresolvedEffect(
                "A live SQLite reader or writer prevented ledger reconciliation."
            )
    if not initialized:
        temporary = directory / f".initialized-{new_id()}"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(encoded({"deployment": deployment_id}) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(marker)


def _marker_bytes(marker: Path) -> bytes | None:
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise StateConflict("Unsafe deployment initialization receipt.")
    return marker.read_bytes()


def check_marker(marker: Path, deployment_id: str) -> bool:
    actual = _marker_bytes(marker)
    if actual is None:
        return False
    if actual != (encoded({"deployment": deployment_id}) + "\n").encode():
        raise StateConflict(
            "The initialization receipt names a different deployment or is damaged."
        )
    return True


@contextmanager
def read_locked_ledger(directory: Path):
    """Read the ledger under an existing directory lock, including graph-only stores."""
    marker = _marker_bytes(directory / "initialized.json")
    if marker is None:
        if os.path.lexists(directory / "state.sqlite3"):
            raise StateConflict("Reconcile the missing deployment receipt before applying a graph.")
        yield None
        return
    try:
        deployment_id = json.loads(marker)["deployment"]
    except (ValueError, TypeError, KeyError) as exc:
        raise StateConflict("Damaged deployment initialization receipt.") from exc
    if not isinstance(deployment_id, str):
        raise StateConflict("Damaged deployment initialization receipt.")
    with _connection(directory, deployment_id, readonly=True) as db:
        yield db


@contextmanager
def connect(directory: Path, deployment_id: str, *, readonly: bool = False):
    """Open an existing verified deployment. Creation and migrations are explicit."""
    with (
        ledger_lock(directory, readonly=readonly),
        _connection(directory, deployment_id, readonly=readonly) as db,
    ):
        yield db


@contextmanager
def _connection(directory: Path, deployment_id: str, *, readonly: bool):
    if not check_marker(directory / "initialized.json", deployment_id):
        raise StateConflict("Run harness init to complete deployment initialization.")
    path = directory.resolve() / "state.sqlite3"
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise StateConflict("Unsafe deployment database.")
    # SQLite may create WAL and shared-memory files even on a mode=ro open. The
    # directory lock excludes product writers while we read a clean immutable image.
    # A crash can leave committed WAL frames. Never ignore those frames.
    if readonly:
        wal = path.with_name(path.name + "-wal")
        if wal.exists() and wal.stat().st_size:
            raise UnresolvedEffect(
                "The ledger has a pending WAL checkpoint. Run harness doctor --migrate to reconcile it."
            )
    uri = path.as_uri() + ("?mode=ro&immutable=1" if readonly else "?mode=rw")
    with closing(sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=5000")
        if db.execute("PRAGMA user_version").fetchone()[0] != len(MIGRATIONS):
            raise StateConflict("Run harness doctor --migrate to reconcile the database schema.")
        ids = db.execute("SELECT id FROM deployment").fetchall()
        if [row["id"] for row in ids] != [deployment_id]:
            raise StateConflict("The registered deployment does not match this database.")
        yield db


def _owner(db, lineage: str, epoch: int) -> None:
    if (
        db.execute(
            "SELECT 1 FROM lineages WHERE id=? AND epoch=? AND retired=0", (lineage, epoch)
        ).fetchone()
        is None
    ):
        raise StateConflict("The lineage no longer owns that epoch.")


def reserve_launch(
    db,
    alias: str,
    *,
    expected_epoch: int,
    config_digest: str,
    role_revision: str,
    worktree: str,
    spec: dict | None = None,
    cli_version: str | None = None,
    expected_history=...,
) -> dict:
    if not all(
        isinstance(value, str) and value.strip()
        for value in (alias, config_digest, role_revision, worktree)
    ):
        raise ValueError("A reservation needs a seat, worktree and resolved revisions.")
    with transaction(db):
        from . import family

        if family.selected(db, alias) != (spec or {}).get("family"):
            raise StateConflict("The private family policy changed. Review the launch again.")
        if expected_history is not ...:
            last = db.execute(
                "SELECT id,epoch,retired FROM lineages WHERE alias=? ORDER BY rowid DESC LIMIT 1",
                (alias,),
            ).fetchone()
            if (list(last) if last else None) != expected_history:
                raise StateConflict("The reviewed seat changed before reservation.")
        current = db.execute(
            "SELECT * FROM lineages WHERE alias=? AND retired=0", (alias,)
        ).fetchone()
        if current is None:
            if expected_epoch != 0:
                raise StateConflict("A new lineage begins at epoch zero.")
            lineage = new_id()
            db.execute("INSERT INTO lineages(id,alias) VALUES(?,?)", (lineage, alias))
            event(db, "alias-assigned", lineage, 0, {"alias": alias})
        else:
            lineage = current["id"]
            _owner(db, lineage, expected_epoch)
            if expected_epoch:
                old = db.execute(
                    "SELECT phase FROM launch_intents WHERE lineage=? AND epoch=?",
                    (lineage, expected_epoch),
                ).fetchone()
                previous = db.execute(
                    "SELECT s.spec FROM launch_specs s JOIN launch_intents i ON s.intent=i.id "
                    "WHERE i.lineage=? AND i.epoch=?",
                    (lineage, expected_epoch),
                ).fetchone()
                prior_provider = (
                    json.loads(previous["spec"]).get("provider", "codex") if previous else "codex"
                )
                if prior_provider != (spec or {}).get("provider", "codex"):
                    raise StateConflict(
                        "Changing providers requires a handoff to a distinct lineage."
                    )
                if old is None or old["phase"] != "failed":
                    raise StateConflict(
                        f"Seat {alias} already has an owner. Inspect the existing reservation."
                    )
                held = db.execute(
                    "SELECT 1 FROM effects WHERE lineage=? AND epoch=? AND status='unknown' LIMIT 1",
                    (lineage, expected_epoch),
                ).fetchone()
                if held:
                    raise UnresolvedEffect(
                        "The previous failed launch still has an unresolved effect."
                    )
                db.execute(
                    "UPDATE generations SET phase='superseded' WHERE lineage=? AND epoch=?",
                    (lineage, expected_epoch),
                )
        epoch = expected_epoch + 1
        nonce, intent = secrets.token_urlsafe(24), new_id()
        db.execute("UPDATE lineages SET epoch=? WHERE id=?", (epoch, lineage))
        db.execute(
            "INSERT INTO generations(lineage,epoch,phase,config_digest,role_revision,worktree) VALUES(?,?,'reserved',?,?,?)",
            (lineage, epoch, config_digest, role_revision, worktree),
        )
        db.execute(
            "INSERT INTO launch_intents VALUES(?,?,?,?, 'reserved')",
            (intent, lineage, epoch, fingerprint(nonce)),
        )
        if spec is not None:
            db.execute(
                "INSERT INTO launch_specs VALUES(?,?,?)", (intent, encoded(spec), cli_version)
            )
        event(db, "launch-reserved", lineage, epoch, {"intent": intent})
    return {"lineage": lineage, "epoch": epoch, "intent": intent, "nonce": nonce}


def launch_attempt(db, reservation: dict) -> None:
    with transaction(db):
        lineage, epoch = reservation["lineage"], reservation["epoch"]
        _owner(db, lineage, epoch)
        changed = db.execute(
            """UPDATE launch_intents SET phase='attempted'
            WHERE id=? AND lineage=? AND epoch=? AND nonce_hash=? AND phase='reserved'""",
            (reservation["intent"], lineage, epoch, fingerprint(reservation["nonce"])),
        ).rowcount
        if changed != 1:
            raise StateConflict("The launch reservation is stale or has already been attempted.")
        event(db, "launch-attempted", lineage, epoch, {"intent": reservation["intent"]})


def reserve_effect(db, effect_id: str, lineage: str, epoch: int, kind: str, request: dict) -> None:
    with transaction(db):
        reserve_effect_in_transaction(db, effect_id, lineage, epoch, kind, request)


def reserve_effect_in_transaction(db, effect_id, lineage, epoch, kind, request):
    if not db.in_transaction:
        raise StateConflict("Reserving an external effect requires a transaction.")
    if not effect_id.strip() or not kind.strip():
        raise ValueError("An external attempt requires an effect ID and kind.")
    checksum = fingerprint(encoded(request))
    _owner(db, lineage, epoch)
    phase = db.execute(
        "SELECT phase FROM generations WHERE lineage=? AND epoch=?", (lineage, epoch)
    ).fetchone()
    if phase is None or phase["phase"] not in {"reserved", "active"}:
        raise StateConflict("A parked or superseded generation cannot reserve a new effect.")
    old = db.execute("SELECT * FROM effects WHERE id=?", (effect_id,)).fetchone()
    if old is not None:
        if (old["lineage"], old["epoch"], old["kind"], old["request_hash"]) != (
            lineage,
            epoch,
            kind,
            checksum,
        ):
            raise StateConflict("Effect identity is already bound to a different operation.")
        if old["status"] == "unknown":
            raise UnresolvedEffect("This effect has been reserved. Reconcile its original outcome.")
        raise StateConflict("The effect already has a terminal disposition.")
    db.execute(
        "INSERT INTO effects VALUES(?,?,?,?,?,'unknown',NULL)",
        (effect_id, lineage, epoch, kind, checksum),
    )
    event(db, "effect-reserved", lineage, epoch, {"id": effect_id, "kind": kind})


def record_effect(db, effect_id: str, lineage: str, epoch: int, status: str, receipt: dict) -> None:
    if status not in ("confirmed", "denied"):
        raise ValueError("An effect receipt needs a confirmed or denied disposition.")
    stamp = encoded(receipt)
    if len(stamp.encode("utf-8")) > 8192:
        raise ValueError("Effect receipts are limited to 8192 bytes.")
    with transaction(db):
        _owner(db, lineage, epoch)
        row = db.execute(
            "SELECT * FROM effects WHERE id=? AND lineage=? AND epoch=?",
            (effect_id, lineage, epoch),
        ).fetchone()
        if row is None:
            raise StateConflict("No matching effect reservation.")
        if row["status"] == status and row["receipt"] == stamp:
            return
        if row["status"] != "unknown":
            raise StateConflict("The effect already has a different terminal receipt.")
        db.execute("UPDATE effects SET status=?,receipt=? WHERE id=?", (status, stamp, effect_id))
        event(db, "effect-recorded", lineage, epoch, {"id": effect_id, "status": status})


def commit_binding(
    db, reservation: dict, *, parent: str, endpoint: str, policy: dict, children: list[dict]
) -> None:
    """Commit corroborated adapter receipts together. The operator CLI exposes no binding input."""
    with transaction(db):
        bind_in_transaction(
            db, reservation, parent=parent, endpoint=endpoint, policy=policy, children=children
        )


def bind_in_transaction(db, reservation, *, parent, endpoint, policy, children):
    """Persist verified native receipts within the caller's activation transaction."""
    lineage, epoch = reservation["lineage"], reservation["epoch"]
    if not parent or not endpoint or not policy:
        raise ValueError(
            "Native binding requires the verified parent, endpoint and effective policy."
        )
    if not db.in_transaction:
        raise StateConflict("Native binding requires a transaction.")
    _owner(db, lineage, epoch)
    saved = db.execute(
        "SELECT spec FROM launch_specs WHERE intent=?", (reservation["intent"],)
    ).fetchone()
    if saved and json.loads(saved["spec"]).get("provider", "codex") != "codex":
        raise StateConflict("This provider has no qualified native binding adapter.")
    if db.execute(
        "SELECT 1 FROM child_bindings WHERE child=? UNION ALL SELECT 1 FROM child_slots WHERE child=?",
        (parent, parent),
    ).fetchone():
        raise StateConflict("This native identity is already bound as a child.")
    changed = db.execute(
        """UPDATE launch_intents SET phase='adopted'
        WHERE id=? AND lineage=? AND epoch=? AND nonce_hash=? AND phase='attempted'""",
        (reservation["intent"], lineage, epoch, fingerprint(reservation["nonce"])),
    ).rowcount
    if changed != 1:
        raise StateConflict("No matching attempted launch to adopt.")
    try:
        db.execute(
            "UPDATE generations SET phase='active',native_thread=?,endpoint=?,policy=? WHERE lineage=? AND epoch=?",
            (parent, endpoint, encoded(policy), lineage, epoch),
        )
        for child in children:
            bind_child_in_transaction(db, lineage, epoch, parent, child)
    except sqlite3.IntegrityError as error:
        raise StateConflict("Native identities or slot reservations conflict.") from error
    event(db, "binding-committed", lineage, epoch, {"children": len(children)})


def bind_child_in_transaction(db, lineage, epoch, parent, child):
    """Persist a verified child and its scoped duties with the caller's generation check."""
    if not db.in_transaction:
        raise StateConflict("A child receipt requires a generation transaction.")
    if not all(
        isinstance(child.get(key), str) and child[key].strip()
        for key in ("parent", "child", "role", "slot", "model", "effort")
    ):
        raise StateConflict("The native child receipt is incomplete.")
    if type(child.get("ordinal")) is not int or child["ordinal"] < 0:
        raise StateConflict("The native child receipt has an invalid slot index.")
    if child["parent"] != parent or child["child"] == parent:
        raise StateConflict("Child receipt belongs to a different native parent.")
    if db.execute(
        "SELECT 1 FROM generations WHERE native_thread=? UNION ALL SELECT 1 FROM child_slots WHERE child=?",
        (child["child"], child["child"]),
    ).fetchone():
        raise StateConflict("A native parent identity cannot also occupy a child slot.")
    db.execute(
        "INSERT INTO child_bindings VALUES(?,?,?,?,?,?,?,?,?)",
        (
            child["child"],
            parent,
            lineage,
            epoch,
            child["slot"],
            child["ordinal"],
            child["role"],
            child["model"],
            child["effort"],
        ),
    )
    duties = child.get("duties", [])
    if not isinstance(duties, list) or not all(
        isinstance(d, str) and 0 < len(d) <= 128 for d in duties
    ):
        raise StateConflict("Invalid effective child duty receipt.")
    db.executemany("INSERT INTO child_duties VALUES(?,?)", [(child["child"], d) for d in duties])


def startup_bindings(db):
    """Index only the binding fields used for startup readiness."""
    children = {}
    for child in db.execute(
        """SELECT b.lineage,b.epoch,b.slot,b.role,b.model,b.effort
           FROM child_bindings b JOIN lineages l ON l.id=b.lineage AND l.epoch=b.epoch
           WHERE NOT l.retired"""
    ):
        children.setdefault((child["lineage"], child["epoch"], child["slot"]), []).append(child)
    return children


def startup_slots(requested, current, children):
    """Compare original slot requirements with the same generation's verified bindings."""
    slots = requested.get("slots", {})
    startup = {}
    for name, slot in slots.items():
        if slot["activation"] != "startup":
            continue
        actual = children.get((current["lineage"], current["epoch"], name), []) if current else []
        verified = len(actual) == slot["count"] and all(
            all(child[key] == slot[key] for key in ("role", "model", "effort")) for child in actual
        )
        startup[name] = {
            "role": slot["role"],
            "count": slot["count"],
            "ready": "verified" if verified else "unverified",
            "observed": len(actual),
        }
    return startup


def writer_admission(db, lineage, epoch):
    row = db.execute(
        """SELECT detail FROM events WHERE lineage=? AND epoch=? AND kind='codex-writer-admitted'
        ORDER BY seq DESC LIMIT 1""",
        (lineage, epoch),
    ).fetchone()
    return json.loads(row["detail"]) if row else {}


def seats(db) -> list[dict]:
    rows = db.execute("""SELECT l.alias,l.id AS lineage,l.epoch,g.phase,g.native_thread,
        g.config_digest,g.role_revision,g.worktree,g.endpoint,g.policy,i.phase AS launch_state,s.spec,s.cli_version
        FROM lineages l JOIN generations g ON g.lineage=l.id AND g.epoch=l.epoch
        JOIN launch_intents i ON i.lineage=l.id AND i.epoch=l.epoch
        LEFT JOIN launch_specs s ON s.intent=i.id
        WHERE l.retired=0 ORDER BY l.alias""")
    return [{**dict(row), "spec": json.loads(row["spec"]) if row["spec"] else None} for row in rows]


def record_exec_failure(db, reservation: dict, error: OSError) -> None:
    """Only the caller of a failed exec can definitively record this disposition."""
    lineage, epoch = reservation["lineage"], reservation["epoch"]
    with transaction(db):
        _owner(db, lineage, epoch)
        changed = db.execute(
            """UPDATE launch_intents SET phase='failed'
            WHERE id=? AND lineage=? AND epoch=? AND nonce_hash=? AND phase='attempted'""",
            (reservation["intent"], lineage, epoch, fingerprint(reservation["nonce"])),
        ).rowcount
        if changed != 1:
            raise StateConflict("The failed exec does not match the outstanding launch.")
        event(
            db,
            "exec-failed",
            lineage,
            epoch,
            {"intent": reservation["intent"], "errno": error.errno},
        )


def pending_returns(db):
    rows = db.execute("""SELECT id,lineage,epoch,job_kind,job,phase,checked,pushed,disposition
                       FROM waits WHERE phase!='closed' ORDER BY rowid""")
    return [dict(r) for r in rows]


def pending_transitions(db):
    return [
        dict(r)
        for r in db.execute("""SELECT id,lineage,previous,epoch,handoff,phase FROM transitions
        WHERE phase='reserved' ORDER BY rowid""")
    ]
