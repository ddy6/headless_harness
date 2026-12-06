"""Optional, private aggregates of observed native thread usage."""

import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import threading
import time
from collections.abc import Mapping
from contextlib import closing, contextmanager
from pathlib import Path

from . import store

DATABASE = "usage.sqlite3"
DEFAULT_RETENTION_DAYS = 30
DEFAULT_MAX_THREADS = 256
TOKEN_FIELDS = (
    "inputTokens",
    "cachedInputTokens",
    "cacheWriteInputTokens",
    "outputTokens",
    "reasoningOutputTokens",
    "totalTokens",
)
_ZERO = (0,) * len(TOKEN_FIELDS)
_SEAT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_SCHEMA = (
    """CREATE TABLE settings (
        id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL,
        retention_days INTEGER NOT NULL, max_threads INTEGER NOT NULL,
        revision INTEGER NOT NULL, recorder INTEGER NOT NULL, day INTEGER NOT NULL,
        key BLOB NOT NULL)""",
    """CREATE TABLE threads (
        id TEXT PRIMARY KEY, parent TEXT, seat TEXT NOT NULL, lineage TEXT NOT NULL,
        epoch INTEGER NOT NULL, recorder INTEGER NOT NULL, day INTEGER NOT NULL,
        cumulative TEXT NOT NULL, blocked INTEGER NOT NULL)""",
    """CREATE TABLE daily (
        thread TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE, day INTEGER NOT NULL,
        totals TEXT NOT NULL, baselines INTEGER NOT NULL, gaps INTEGER NOT NULL,
        PRIMARY KEY(thread,day))""",
    "CREATE INDEX daily_day ON daily(day)",
)


class UsageError(ValueError):
    """The requested usage setting, scope or private store is unavailable."""


def _bounded(value, name, limit):
    if value is not None and (type(value) is not int or not 1 <= value <= limit):
        raise UsageError(f"{name} must be an integer from 1 through {limit}.")


def _seat(value):
    if not isinstance(value, str) or _SEAT.fullmatch(value) is None:
        raise UsageError("Usage requires a valid seat alias.")
    return value


def _identifier(value):
    if not isinstance(value, str) or not value or len(value) > 256:
        raise UsageError("Usage requires an identified native thread and generation.")
    return value


def _opaque(key, namespace, value):
    return hashlib.blake2b((namespace + _identifier(value)).encode(), key=key).hexdigest()


def _today(now=None):
    now = time.time() if now is None else now
    if type(now) not in (int, float) or not 0 <= now < 2**63:
        raise UsageError("Usage requires a valid observation time.")
    return int(now // 86400)


@contextmanager
def _connect(directory, *, write=False, create=False):
    if directory is None:
        yield None
        return
    path = Path(directory) / DATABASE
    try:
        if write and os.path.lexists(path.parent / "recovery.json"):
            raise UsageError("An isolated recovery directory is read-only.")
        try:
            info = path.lstat()
        except FileNotFoundError:
            if not create:
                yield None
                return
            store.private_dir(path.parent)
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
            info = path.lstat()
        store.private_dir(path.parent)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise UsageError("The usage store requires an owner-only regular file.")
        uri = path.absolute().as_uri() + ("?mode=rw" if write else "?mode=ro")
        with closing(sqlite3.connect(uri, uri=True, timeout=2, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            yield db
    except (OSError, sqlite3.Error, store.StateConflict):
        raise UsageError("The private usage store is unavailable.") from None


def _settings(db):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version == 1:
        row = db.execute("SELECT * FROM settings WHERE id=1").fetchone()
        if row is not None:
            return row
    elif version == 0 and not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
        return None
    raise UsageError("The private usage store has an unsupported schema.")


def _ensure_settings(db, day):
    if _settings(db) is None:
        db.execute("PRAGMA auto_vacuum=FULL")
        for statement in _SCHEMA:
            db.execute(statement)
        db.execute("PRAGMA user_version=1")
        db.execute(
            "INSERT INTO settings VALUES(1,0,?,?,0,0,?,?)",
            (DEFAULT_RETENTION_DAYS, DEFAULT_MAX_THREADS, day, secrets.token_bytes(32)),
        )
    return _settings(db)


def _sum(left, right):
    return tuple(a + b for a, b in zip(left, right, strict=True))


def _usage(values):
    if not isinstance(values, Mapping):
        raise UsageError("Usage requires native cumulative token counts.")
    required = set(TOKEN_FIELDS) - {"cacheWriteInputTokens"}
    if not required <= values.keys():
        raise UsageError("The native usage snapshot is incomplete.")
    counts = tuple(values.get(field, 0) for field in TOKEN_FIELDS)
    if any(type(value) is not int or not 0 <= value < 2**63 for value in counts):
        raise UsageError("Native usage counts must be nonnegative integers.")
    return counts


def _cutoff(settings, day):
    return max(day, settings["day"]) - settings["retention_days"] + 1


def _prune(db, settings, day, *, keep=None):
    cutoff = _cutoff(settings, day)
    db.execute("DELETE FROM daily WHERE day < ?", (cutoff,))
    db.execute("DELETE FROM threads WHERE day < ?", (cutoff,))
    db.execute(
        """DELETE FROM threads WHERE id IN (
            SELECT id FROM threads ORDER BY id IS ? DESC, day DESC, recorder DESC, id
            LIMIT -1 OFFSET ?)""",
        (keep, settings["max_threads"]),
    )


def _coverage():
    return {"threads": 0, "baseline_intervals": 0, "counter_gaps": 0}


def _bucket():
    return {"root": _ZERO, "child": _ZERO, **_coverage()}


def _token_map(values):
    return dict(zip(TOKEN_FIELDS, values, strict=True))


def _report(db, settings, seat, day):
    seats = {}
    aggregate = _bucket()
    if settings is not None:
        cutoff = _cutoff(settings, day)
        for row in db.execute(
            """SELECT id,seat,parent FROM threads WHERE day>=?
            AND (? IS NULL OR seat=?) ORDER BY seat,id""",
            (cutoff, seat, seat),
        ):
            bucket = seats.setdefault(row["seat"], _bucket())
            bucket["threads"] += 1
            aggregate["threads"] += 1
            role = "child" if row["parent"] is not None else "root"
            for totals, baselines, gaps in db.execute(
                "SELECT totals,baselines,gaps FROM daily WHERE thread=? AND day>=?",
                (row["id"], cutoff),
            ):
                counts = json.loads(totals)
                for result in (bucket, aggregate):
                    result[role] = _sum(result[role], counts)
                    result["baseline_intervals"] += baselines
                    result["counter_gaps"] += gaps
    return {
        "schema": 1,
        "enabled": bool(settings["enabled"]) if settings is not None else False,
        "retention_days": settings["retention_days"]
        if settings is not None
        else DEFAULT_RETENTION_DAYS,
        "max_threads": settings["max_threads"] if settings is not None else DEFAULT_MAX_THREADS,
        "coverage_mode": "observed-only",
        "seat": seat,
        "totals": {role: _token_map(aggregate[role]) for role in ("root", "child")},
        "seats": {
            alias: bucket | {role: _token_map(bucket[role]) for role in ("root", "child")}
            for alias, bucket in seats.items()
        },
        "coverage": {field: aggregate[field] for field in _coverage()},
    }


def report(directory, *, seat=None):
    """Read existing aggregates without creating files or extending retention."""
    if seat is not None:
        _seat(seat)
    with _connect(directory) as db:
        if db is None:
            return _report(None, None, seat, _today())
        db.execute("BEGIN")
        return _report(db, _settings(db), seat, _today())


def configure(directory, *, enabled, retention_days=None, max_threads=None):
    """Set the private deployment policy. Disabling keeps existing retained counts."""
    if type(enabled) is not bool:
        raise UsageError("Usage recording must be enabled or disabled explicitly.")
    _bounded(retention_days, "Retention days", 365)
    _bounded(max_threads, "Maximum threads", 4096)
    if directory is None and enabled:
        raise UsageError("Register the deployment before enabling usage recording.")
    with _connect(directory, write=True, create=enabled) as db:
        day = _today()
        if db is None:
            return _report(None, None, None, day)
        with store.transaction(db):
            settings = _ensure_settings(db, day)
            db.execute(
                """UPDATE settings SET enabled=?,retention_days=?,max_threads=?,
                revision=revision+?,day=max(day,?) WHERE id=1""",
                (
                    enabled,
                    settings["retention_days"] if retention_days is None else retention_days,
                    settings["max_threads"] if max_threads is None else max_threads,
                    int(enabled != bool(settings["enabled"])),
                    day,
                ),
            )
            settings = _settings(db)
            _prune(db, settings, day)
            return _report(db, settings, None, day)


def _write_daily(db, thread, day, usage, *, baseline=False, gap=False):
    saved = db.execute(
        "SELECT totals,baselines,gaps FROM daily WHERE thread=? AND day=?", (thread, day)
    ).fetchone()
    if saved is not None:
        usage = _sum(json.loads(saved["totals"]), usage)
        baseline += saved["baselines"]
        gap += saved["gaps"]
    db.execute(
        """INSERT INTO daily VALUES(?,?,?,?,?) ON CONFLICT(thread,day)
        DO UPDATE SET totals=excluded.totals,baselines=excluded.baselines,gaps=excluded.gaps""",
        (thread, day, json.dumps(usage), baseline, gap),
    )


class UsageRecorder:
    """Observe an enrolled root and its known child threads during one attachment."""

    def __init__(self, directory, seat, lineage, epoch, settings):
        self.directory = directory
        self.seat = seat
        self.epoch = epoch
        self._key = settings["key"]
        self._lineage = _opaque(self._key, "lineage:", lineage)
        self._revision = settings["revision"]
        self._recorder = settings["recorder"]
        self._root = None
        self._root_thread = None
        self._closed = False
        self._lock = threading.RLock()

    @classmethod
    def open(cls, directory, *, seat, lineage, epoch):
        """Open only an already-enabled store. A new recorder has no prior interval."""
        _seat(seat)
        _identifier(lineage)
        if type(epoch) is not int or not 1 <= epoch < 2**63:
            raise UsageError("Usage requires a valid generation epoch.")
        with _connect(directory) as db:
            settings = _settings(db) if db is not None else None
            if settings is None or not settings["enabled"]:
                return None
        with _connect(directory, write=True) as db:
            if db is None:
                return None
            with store.transaction(db):
                settings = _settings(db)
                if settings is None or not settings["enabled"]:
                    return None
                db.execute("UPDATE settings SET recorder=recorder+1 WHERE id=1")
                return cls(directory, seat, lineage, epoch, _settings(db))

    def attach(self, thread_id):
        """Bind this recorder to the root proved by its managed adapter."""
        keyed = _opaque(self._key, "thread:", thread_id)
        with self._lock:
            if self._root not in (None, keyed):
                raise UsageError("A usage recorder cannot change its owning root.")
            self._root = keyed
            self._root_thread = thread_id

    def _enabled(self, settings):
        return (
            settings is not None
            and bool(settings["enabled"])
            and settings["revision"] == self._revision
            and settings["key"] == self._key
        )

    def parent_for(self, thread_id):
        """Recover a retained owned child on this exact root and generation."""
        key = _opaque(self._key, "thread:", thread_id)
        with self._lock:
            if self._closed or self._root is None or key == self._root:
                return None
            with _connect(self.directory) as db:
                if db is None:
                    return None
                db.execute("BEGIN")
                settings = _settings(db)
                if not self._enabled(settings):
                    return None
                row = db.execute(
                    """SELECT 1 FROM threads WHERE id=? AND parent=? AND seat=? AND lineage=?
                    AND epoch=? AND recorder<=? AND day>=?""",
                    (
                        key,
                        self._root,
                        self.seat,
                        self._lineage,
                        self.epoch,
                        self._recorder,
                        _cutoff(settings, _today()),
                    ),
                ).fetchone()
                return self._root_thread if row else None

    def close(self):
        """End coverage for this attachment without contacting the host."""
        with self._lock:
            self._closed = True

    def observe(self, thread_id, parent_thread_id, cumulative, *, fresh=False, now=None):
        """Store one proven native cumulative snapshot for this attachment."""
        key = _opaque(self._key, "thread:", thread_id)
        parent = (
            _opaque(self._key, "thread:", parent_thread_id)
            if parent_thread_id is not None
            else None
        )
        counts = _usage(cumulative)
        day = _today(now)
        if type(fresh) is not bool:
            raise UsageError("The native initial-usage observation must be explicit.")
        with self._lock:
            if self._closed:
                return "unavailable"
            if parent is None and self._root is None:
                self.attach(thread_id)
            if (parent or key) != self._root or parent == key:
                return "stale"
            return self._record(key, parent, counts, fresh, day)

    def _record(self, key, parent, counts, fresh, day):
        with _connect(self.directory, write=True) as db:
            if db is None:
                return "unavailable"
            with store.transaction(db):
                settings = _settings(db)
                if not self._enabled(settings):
                    return "unavailable"
                day = max(day, settings["day"])
                db.execute("UPDATE settings SET day=? WHERE id=1 AND day<?", (day, day))
                _prune(db, settings, day)
                return self._observe(db, settings, key, parent, counts, fresh, day)

    def _observe(self, db, settings, key, parent, counts, fresh, day):
        previous = db.execute("SELECT * FROM threads WHERE id=?", (key,)).fetchone()
        identity = parent, self.seat, self._lineage, self.epoch
        if previous is not None and (
            tuple(previous[field] for field in ("parent", "seat", "lineage", "epoch")) != identity
            or previous["recorder"] > self._recorder
        ):
            return "stale"
        first = previous is None or previous["recorder"] != self._recorder
        blocked = bool(previous["blocked"]) if not first else False
        gap = False
        baseline = first and not (fresh and previous is None)
        delta = _ZERO
        if baseline:
            disposition = "baseline"
        elif blocked:
            disposition = "gap"
        else:
            old = _ZERO if first else json.loads(previous["cumulative"])
            delta = tuple(new - prior for new, prior in zip(counts, old, strict=True))
            if any(change < 0 for change in delta):
                blocked, gap, disposition, delta = True, True, "gap", _ZERO
            else:
                disposition = "counted" if any(delta) else "duplicate"
        db.execute(
            """INSERT INTO threads VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id)
            DO UPDATE SET recorder=excluded.recorder,day=excluded.day,
            cumulative=excluded.cumulative,blocked=excluded.blocked""",
            (key, *identity, self._recorder, day, json.dumps(counts), blocked),
        )
        if baseline or gap or any(delta):
            _write_daily(db, key, day, delta, baseline=baseline, gap=gap)
        _prune(db, settings, day, keep=key)
        return disposition
