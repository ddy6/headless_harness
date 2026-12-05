"""Private deployment snapshots, isolated restores and rollback inspection."""

import hashlib
import json
import os
import re
import shutil
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from . import __version__, store
from .config import read_config
from .discovery import deployment_for, discover
from .install import locked_directory, managed_path, read_lock
from .retention import compact as compact

DIGEST = re.compile(r"[0-9a-f]{64}")
RECOVERY = b'{"isolated":true}\n'


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def runtime_digest():
    """Content pin shared by editable and wheel installs on either supported OS."""
    package = Path(__file__).parent
    files = {
        p.relative_to(package).as_posix(): _digest(p)
        for p in package.rglob("*")
        if p.is_file()
        and (p.suffix == ".py" or "presets" in p.relative_to(package).parts)
        and "__pycache__" not in p.parts
    }
    return store.fingerprint(store.encoded(files))


def _copy(source, destination):
    if source.is_symlink() or not source.is_file():
        raise store.StateConflict("Expected a regular snapshot input.")
    destination.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with source.open("rb") as original, destination.open("xb") as target:
        os.fchmod(target.fileno(), 0o600)
        shutil.copyfileobj(original, target)
        target.flush()
        os.fsync(target.fileno())


def _write(path, data):
    with path.open("xb") as target:
        os.fchmod(target.fileno(), 0o600)
        target.write(data)
        target.flush()
        os.fsync(target.fileno())


@contextmanager
def _output(path, *sources):
    # mkdir is exclusive even across cooperating processes. The manifest is written
    # last. A hard interruption leaves an incomplete, inspection-only directory.
    if path.is_symlink():
        raise store.StateConflict("Choose a fresh snapshot destination.")
    path = path.resolve()
    if any(path.is_relative_to(source.resolve()) for source in sources):
        raise store.StateConflict("Choose a fresh directory outside the snapshot inputs.")
    try:
        path.mkdir(mode=0o700)
    except FileExistsError as error:
        raise store.StateConflict(
            "The destination already exists. Choose a fresh directory."
        ) from error
    try:
        _write(path / "recovery.json", RECOVERY)
        yield path
    except BaseException:
        shutil.rmtree(path)
        raise


def _inventory(directory):
    files = {}
    for base, dirs, names in os.walk(directory):
        root = Path(base)
        if any((root / d).is_symlink() for d in dirs):
            raise store.StateConflict("A snapshot directory contains a link.")
        for name in names:
            file = root / name
            if file.is_symlink() or not file.is_file():
                raise store.StateConflict("A snapshot entry is not a regular file.")
            key = file.relative_to(directory).as_posix()
            if key != "snapshot.json":
                files[key] = _digest(file)
    return files


def _image_db(directory):
    db = sqlite3.connect(
        (directory.resolve() / "state.sqlite3").as_uri() + "?mode=ro&immutable=1", uri=True
    )
    db.execute("PRAGMA trusted_schema=OFF")
    return db


def _check_contents(db, directory, meta):
    if (
        db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
        or db.execute("PRAGMA foreign_key_check").fetchone()
    ):
        raise store.StateConflict("The snapshot database failed its integrity checks.")
    if (
        db.execute("SELECT id FROM deployment").fetchall() != [(meta["deployment"],)]
        or db.execute("PRAGMA user_version").fetchone()[0] != meta["schema_version"]
    ):
        raise store.StateConflict("Snapshot database identity or schema differs from the manifest.")
    for (digest,) in db.execute("""SELECT DISTINCT m.digest FROM messages m WHERE m.inline IS NULL
          AND NOT EXISTS (SELECT 1 FROM message_tombstones z WHERE z.message=m.id)"""):
        if meta["files"].get(f"attachments/{digest}") != digest:
            raise store.StateConflict("An envelope is missing its original attachment.")
    for (value,) in db.execute("SELECT spec FROM launch_specs"):
        spec = json.loads(value)
        for name, digest in spec.get("instruction_digests", {}).items():
            revisions = {spec["role"]: spec["role_revision"]}
            revisions.update({s["role"]: s["role_revision"] for s in spec["slots"].values()})
            if meta["files"].get(f"role-snapshots/{revisions[name]}/{name}.md") != digest:
                raise store.StateConflict("A launch is missing its pinned instruction bytes.")
    if not store.check_marker(directory / "initialized.json", meta["deployment"]):
        raise store.StateConflict("Missing deployment receipt.")
    lock = read_lock(directory / "managed")
    if not lock:
        raise store.StateConflict("Missing portable lock.")
    names = read_config(directory / "managed").keys() | lock["files"].keys() | {"lock.json"}
    expected = {
        "initialized.json",
        "recovery.json",
        "state.sqlite3",
        *(f"managed/{name}" for name in names),
    }
    if not expected.issubset(meta["files"]):
        raise store.StateConflict("A required managed or deployment file is missing.")
    for name, digest in meta["files"].items():
        if name in expected or re.fullmatch(
            r"role-snapshots/[0-9a-f]{64}/[A-Za-z0-9_-]+\.md", name
        ):
            continue
        if DIGEST.fullmatch(digest) and name == f"attachments/{digest}":
            continue
        raise store.StateConflict("An unexpected file was included in the snapshot.")


def inspect_snapshot(directory):
    store.private_dir(directory)
    manifest = directory / "snapshot.json"
    if manifest.is_symlink() or not manifest.is_file():
        raise store.StateConflict("Snapshot incomplete. Select a completed private backup.")
    meta = json.loads(manifest.read_bytes())
    if (
        not isinstance(meta, dict)
        or meta.get("format") != 1
        or not isinstance(meta.get("deployment"), str)
        or type(meta.get("schema_version")) is not int
        or not isinstance(meta.get("harness_version"), str)
        or not isinstance(meta.get("git_revision"), dict)
        or not DIGEST.fullmatch(str(meta.get("runtime_sha256", "")))
        or meta.get("files") != _inventory(directory)
    ):
        raise store.StateConflict("Snapshot inventory differs from its manifest.")
    if (directory / "recovery.json").read_bytes() != RECOVERY:
        raise store.StateConflict("Snapshot lacks its isolation marker.")
    with closing(_image_db(directory)) as db:
        _check_contents(db, directory, meta)
    return meta


def _copy_assets(source, target):
    for category in ("attachments", "role-snapshots"):
        base = source / category
        if not os.path.lexists(base):
            continue
        store.private_dir(base)
        for entry in base.iterdir():
            if not DIGEST.fullmatch(entry.name):
                raise store.StateConflict("Unexpected asset name in private deployment.")
            if category == "attachments":
                _copy(entry, target / category / entry.name)
            else:
                store.private_dir(entry)
                for file in entry.iterdir():
                    if re.fullmatch(r"[A-Za-z0-9_-]+\.md", file.name) is None:
                        raise store.StateConflict("Unexpected role snapshot entry.")
                    _copy(file, target / category / entry.name / file.name)


def backup(deploy, project, destination):
    project = Path(project)
    repo = discover(project)
    if repo.worktree != project.resolve() or deployment_for(repo) != deploy:
        raise store.StateConflict(
            "The worktree and ledger must belong to the same registered deployment."
        )
    managed = project / ".harness"
    if not managed.is_dir():
        raise store.StateConflict("Expected the managed files of an initialized worktree.")
    with (
        locked_directory(managed),
        store.connect(deploy.directory, deploy.id) as db,
        _output(Path(destination), deploy.directory, project, repo.common_dir) as out,
    ):
        if os.path.lexists(managed / ".pending-edit.json"):
            raise store.StateConflict("Complete the pending managed edit before backup.")
        lock = read_lock(managed)
        if not lock:
            raise store.StateConflict("Initialize the managed configuration before backup.")
        for name in read_config(managed).keys() | lock["files"].keys() | {"lock.json"}:
            _copy(managed_path(managed, name), out / "managed" / name)
        _copy_assets(deploy.directory, out)
        _copy(deploy.directory / "initialized.json", out / "initialized.json")
        database = out / "state.sqlite3"
        _write(database, b"")
        with closing(sqlite3.connect(database)) as copy:
            db.backup(copy)
            copy.execute("PRAGMA journal_mode=DELETE")
        meta = {
            "format": 1,
            "deployment": deploy.id,
            "schema_version": db.execute("PRAGMA user_version").fetchone()[0],
            "harness_version": __version__,
            "runtime_sha256": runtime_digest(),
            "git_revision": {"algorithm": repo.object_format, "commit": repo.commit},
            "files": _inventory(out),
        }
        with closing(_image_db(out)) as copy:
            _check_contents(copy, out, meta)
        _write(out / "snapshot.json", (store.encoded(meta) + "\n").encode())
    return {
        "directory": str(out),
        "files": len(meta["files"]),
        "schema_version": meta["schema_version"],
        "manifest_sha256": _digest(out / "snapshot.json"),
    }


def restore(snapshot, destination):
    snapshot = Path(snapshot)
    meta = inspect_snapshot(snapshot)
    with _output(Path(destination), snapshot) as out:
        for name in meta["files"]:
            if name != "recovery.json":
                _copy(managed_path(snapshot, name), out / name)
        _copy(snapshot / "snapshot.json", out / "snapshot.json")
        inspect_snapshot(out)
    return {
        "directory": str(out),
        "isolated": True,
        "deployment": meta["deployment"],
        "external_mutations": False,
        "files": len(meta["files"]),
    }


def _table_digests(db):
    hashes = {}
    for (table,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name"):
        if not re.fullmatch(r"[a-z_]+", table):
            raise store.StateConflict("Unexpected ledger table name.")
        sha = hashlib.sha256()
        for row in db.execute(f'SELECT * FROM "{table}" ORDER BY rowid'):
            sha.update((store.encoded(list(row)) + "\n").encode())
        hashes[table] = sha.hexdigest()
    return hashes


def compare(deploy, snapshot):
    meta = inspect_snapshot(snapshot)
    if meta["deployment"] != deploy.id:
        raise store.StateConflict("Choose a snapshot of this deployment.")
    with (
        store.connect(deploy.directory, deploy.id, readonly=True) as live,
        closing(_image_db(snapshot)) as old,
    ):
        before, current = _table_digests(old), _table_digests(live)
    changed = sorted(k for k in before.keys() | current.keys() if before.get(k) != current.get(k))
    return {
        "changed_tables": changed,
        "external_mutations": False,
        "next_action": "Preserve the newer ledger and reconcile each changed reservation and receipt."
        if changed
        else "The ledger matches. Inspect the restored managed files and pinned release before rollback.",
    }


HOLD_CHECKS = (
    (
        "launch",
        "SELECT id,phase FROM launch_intents WHERE phase IN ('reserved','attempted')",
        "Inspect the original terminal for the launch result.",
    ),
    (
        "effect",
        "SELECT id,status FROM effects WHERE status='unknown'",
        "Reconcile the original external effect and its receipt.",
    ),
    (
        "notice",
        "SELECT message,outcome FROM delivery_attempts WHERE outcome IN ('unknown','ambiguous','denied')",
        "Inspect the original delivery attempt and retain its allowance.",
    ),
    (
        "claim",
        "SELECT message,'claimed' FROM claims WHERE acked IS NULL",
        "Locate the recorded claim owner before acknowledging this envelope.",
    ),
    (
        "job",
        "SELECT id,state FROM jobs WHERE state='unknown' OR needs_inspection=1",
        "Inspect the original workload at its recorded controller.",
    ),
    (
        "return",
        "SELECT id,phase FROM waits WHERE phase!='closed'",
        "Re-enter the original parent and inspect its owned result.",
    ),
    (
        "child",
        "SELECT id,state FROM child_slots WHERE state='spawn-unknown'",
        "Inspect the existing child reservation in its parent.",
    ),
    (
        "successor",
        "SELECT id,phase FROM transitions WHERE phase='reserved'",
        "Reconcile the candidate and writer receipts against the parked generation.",
    ),
)


def held_counts(db):
    """Count the same recovery records as doctor without reading their identifiers."""
    return {
        kind: db.execute(f"SELECT COUNT(*) FROM ({query})").fetchone()[0]
        for kind, query, _action in HOLD_CHECKS
    }


def holds(db):
    """Report opaque intent identifiers and a recovery action, excluding private receipts."""
    return [
        {"kind": kind, "id": row[0], "state": row[1], "next_action": action}
        for kind, query, action in HOLD_CHECKS
        for row in db.execute(query)
    ]
