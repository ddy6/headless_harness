"""Bounded native-store checks before selecting a retained Codex reader."""

import hashlib
import json
import os
import sqlite3
import stat
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

from .codex_compat import Incompatible, _roundtrip, verify_entry


def _read_db(path):
    node = path.lstat()
    if not stat.S_ISREG(node.st_mode) or node.st_uid != os.getuid() or node.st_mode & 0o022:
        raise Incompatible("Native storage metadata ownership or mode is unsafe.")
    # Never let SQLite create a missing database or replay a journal into the source.
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)


def _schema_digest(db):
    schema = db.execute(
        "SELECT type,name,sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY type,name"
    ).fetchall()
    versions = []
    if any(name == "_sqlx_migrations" for _, name, _ in schema):
        versions = db.execute(
            "SELECT version,success,hex(checksum) FROM _sqlx_migrations ORDER BY version"
        ).fetchall()
        if not all(success for _, success, _ in versions):
            raise Incompatible("An unfinished native migration requires reconciliation.")
    return hashlib.sha256(json.dumps([schema, versions]).encode()).hexdigest()


def migrations(home):
    """Compare native database formats, including applied migration checksums."""
    result = {}
    for path in sorted(home.glob("*.sqlite")):
        with closing(_read_db(path)) as db:
            result[path.name] = _schema_digest(db)
    if not result:
        raise Incompatible("Native store schema is unavailable for downgrade verification.")
    return result


# Schema pairs qualified with a completed, indexed turn, independent cold read/list
# and preservation of the older client-turn ID. Keys are schema digests, not CLI
# versions. A new layout must demonstrate compatibility before receiving a writer.
_COMPATIBLE_LAYOUTS = {
    "state_5.sqlite": (
        "8eba91b81f6137a4f9d6444b52bf6537bdd6fd5dcb63ad9afb8c4353a6cfc223",
        "e68e547a489f9f4ffd39d18fb63498b9d4145f8fcd2ed47eea28d125649d721d",
    ),  # SQLite's optional sqlite_sequence bookkeeping
    "thread_history_1.sqlite": (
        "23363d880b413f6093a1c2737dd3c0cddc0001e57a49142d20905e98fb46d872",
        "0ecaf8f148931218a90e7a973cc52c7326210753f34974af9ab5c5968286dc74",
    ),  # migration 10, nullable client_turn_id
}
_OPTIONAL_STORES = {
    ".codex-global-state.sqlite": "2fefbc72620d9fe6798ec4763311e8618f8980022456e27e67b36b6a5cab1fd0",
    "turn_metadata_1.sqlite": "dc87164a919925f66f688354dbc2bc0d9530349f6ed39d402c6317b613d37cb2",
}


def _verify_layout(current, initialized):
    for name in sorted(current.keys() | initialized.keys()):
        disk, fresh = current.get(name), initialized.get(name)
        if disk == fresh:
            continue
        if fresh is None and disk is not None and disk == _OPTIONAL_STORES.get(name):
            continue
        if (fresh, disk) == _COMPATIBLE_LAYOUTS.get(name):
            continue
        raise Incompatible(f"Retained reader and current native store migrations differ: {name}.")
    return current != initialized


def _rollout_path(home, thread):
    dbs = list(home.glob("state_*.sqlite"))
    if len(dbs) != 1:
        raise Incompatible("Cannot identify a single native thread index.")
    with closing(_read_db(dbs[0])) as db:
        row = db.execute("SELECT rollout_path FROM threads WHERE id=?", (thread,)).fetchone()
    if not row or not row[0]:
        raise Incompatible("The original native thread has no indexed rollout.")
    path = Path(row[0])
    if (
        not path.is_absolute()
        or path.resolve(strict=True) != path
        or not path.is_relative_to(home / "sessions")
        or not path.name.endswith("-" + thread + ".jsonl")
    ):
        raise Incompatible("Cannot verify the original native rollout location.")
    return path


def _fingerprint(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


@contextmanager
def _open_rollout(home, thread):
    path = _rollout_path(home, thread)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        st = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.getuid()
            or st.st_mode & 0o022
            or st.st_nlink != 1
        ):
            raise Incompatible("The original rollout has an unsafe file type, ownership or mode.")
        yield stream, st.st_size
        if (
            _rollout_path(home, thread) != path
            or _fingerprint(path.lstat()) != _fingerprint(st)
            or _fingerprint(os.fstat(stream.fileno())) != _fingerprint(st)
        ):
            raise Incompatible("The original rollout changed during verification.")


def _stream_rollout(home, thread, destination=None):
    """Fingerprint the entire indexed history; optionally copy the same bytes."""
    digest = hashlib.sha256()
    total = 0
    with _open_rollout(home, thread) as (stream, size):
        identity = _fingerprint(os.fstat(stream.fileno()))
        while total < size:
            block = stream.read(min(1024 * 1024, size - total))
            if not block:
                break
            digest.update(block)
            if destination is not None:
                destination.write(block)
            total += len(block)
        if total != size or stream.read(1):
            raise Incompatible("The original rollout changed during rollback verification.")
    return identity, total, digest.hexdigest()


def _verified_copy_header(path, digest):
    """Verify the scratch copy, including JSON framing, before native resume."""
    actual = hashlib.sha256()
    header = None
    with path.open("rb") as stream:
        while line := stream.readline(_MAX_CONTEXT_RECORD + 1):
            if len(line) > _MAX_CONTEXT_RECORD:
                raise Incompatible("The original rollout contains an oversized native record.")
            event = json.loads(line)
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                raise Incompatible("The original rollout contains a malformed native record.")
            if header is None:
                header = line
            actual.update(line)
    if header is None or actual.hexdigest() != digest:
        raise Incompatible("The private rollout copy differs from the original.")
    return header


# Bound parsing of an individual native JSON event independently of total history.
_MAX_CONTEXT_RECORD = 32 * 1024 * 1024


def _events_from_end(stream, start, end):
    """Walk backward from EOF so ordinary admission only parses the tail since the last grant."""
    parts = []
    length = 0
    at_eof = True
    while end > start:
        size = min(64 * 1024, end - start)
        end -= size
        stream.seek(end)
        block = stream.read(size)
        if len(block) != size:
            raise Incompatible("The original rollout changed during grant lookup.")
        lines = block.split(b"\n")
        for index in range(len(lines) - 1, -1, -1):
            fragment = lines[index]
            length += len(fragment)
            if length > _MAX_CONTEXT_RECORD:
                raise Incompatible(
                    "A native event exceeds the individual grant lookup record limit."
                )
            parts.append(fragment)
            if index or end == start:
                if length or not at_eof:
                    yield json.loads(b"".join(reversed(parts)))
                at_eof = False
                parts.clear()
                length = 0


def saved_context(thread):
    """Read the original child's effective grant before the new parent can affect it."""
    try:
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve(strict=True)
        with _open_rollout(home, thread) as (stream, size):
            line = stream.readline(_MAX_CONTEXT_RECORD + 1)
            if len(line) > _MAX_CONTEXT_RECORD:
                raise Incompatible(
                    "The original rollout header exceeds the grant lookup record limit."
                )
            header = json.loads(line)
            if (
                not isinstance(header, dict)
                or header.get("type") != "session_meta"
                or not isinstance(header.get("payload"), dict)
                or header["payload"].get("id") != thread
            ):
                raise Incompatible("The original rollout header does not identify the child.")
            for event in _events_from_end(stream, stream.tell(), size):
                if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                    raise Incompatible("Cannot identify a native event during grant lookup.")
                if event["type"] == "turn_context":
                    if not isinstance(event.get("payload"), dict):
                        raise Incompatible("The latest original turn context has no valid grant.")
                    return event["payload"]
    except (OSError, sqlite3.Error, ValueError, RecursionError) as error:
        raise Incompatible(
            "Cannot verify the original demand child's stored permission grant."
        ) from error
    raise Incompatible("The original demand child has no recorded permission grant.")


def verify(build, spec, mode, thread, *, directory):
    """Compare schema and open an isolated copy of the original rollout, without a turn."""
    host = verify_entry(build)
    try:
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve(strict=True)
        schema = migrations(home)
        original_path = _rollout_path(home, thread)
        with tempfile.TemporaryDirectory(dir=directory, prefix=".rollback-") as tmp:
            work = Path(tmp).resolve()
            copied = work / "original.jsonl"
            with os.fdopen(
                os.open(copied, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
            ) as out:
                original = _stream_rollout(home, thread, out)
            header = _verified_copy_header(copied, original[2])
            sample = {"thread": thread, "header": header, "path": copied}
            native_id, _, _ = _roundtrip(
                work, host, host, spec["model"], spec["effort"], mode, ("child-inventory",), sample
            )
            if native_id != thread:
                raise Incompatible("Retained reader did not reopen the copied original thread.")
            fresh = migrations(work / "home")
            if _verify_layout(schema, fresh):
                from .codex_store_probe import qualify_layout

                qualify_layout(directory, home, work / "home", build, schema, fresh)
        if (
            _stream_rollout(home, thread) != original
            or _rollout_path(home, thread) != original_path
            or migrations(home) != schema
        ):
            raise Incompatible("Native state changed during downgrade verification.")
    except (OSError, sqlite3.Error, ValueError, RecursionError) as error:
        if isinstance(error, Incompatible):
            raise
        raise Incompatible(
            "Cannot verify the current native store with the retained reader."
        ) from error
