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
from datetime import date, timedelta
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
_SECOND_NS = 1_000_000_000
_DAY_NS = 86400 * _SECOND_NS
_CLOCK_SKEW_NS = 250_000_000
_EPOCH = date(1970, 1, 1)
_TIMING_FIELDS = ("connected_ns", "active_ns", "inclusive_tokens", "clock_gaps", "token_samples")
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
# Additive tables leave the v1 token store readable by older pilot wheels.
_TIMING_SCHEMA = (
    """CREATE TABLE timing_owners (
        seat TEXT PRIMARY KEY, recorder INTEGER NOT NULL, day INTEGER NOT NULL,
        covered_until_ns INTEGER NOT NULL)""",
    """CREATE TABLE timing_daily (
        seat TEXT NOT NULL REFERENCES timing_owners(seat) ON DELETE CASCADE, day INTEGER NOT NULL,
        connected_ns INTEGER NOT NULL, active_ns INTEGER NOT NULL, inclusive_tokens TEXT NOT NULL,
        clock_gaps INTEGER NOT NULL, token_samples INTEGER NOT NULL, PRIMARY KEY(seat,day))""",
    "CREATE INDEX timing_daily_day ON timing_daily(day)",
)


class UsageError(ValueError):
    """The requested usage setting, scope or private store is unavailable."""


def _bounded(value, name, limit):
    if value is not None and (type(value) is not int or not 1 <= value <= limit):
        raise UsageError(f"{name} must be an integer from 1 through {limit}.")


def validate_seat(value):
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


def _stamp(value):
    if value is None:
        return time.monotonic_ns(), time.time_ns()
    if (
        not isinstance(value, tuple)
        or len(value) != 2
        or any(type(part) is not int or not 0 <= part < 2**63 for part in value)
    ):
        raise UsageError("Usage requires monotonic and wall-clock nanosecond samples.")
    return value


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
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
        ):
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
        for statement in _SCHEMA:
            db.execute(statement)
        db.execute("PRAGMA user_version=1")
        db.execute(
            "INSERT INTO settings VALUES(1,0,?,?,0,0,?,?)",
            (DEFAULT_RETENTION_DAYS, DEFAULT_MAX_THREADS, day, secrets.token_bytes(32)),
        )
    return _settings(db)


def _bound_file_growth(db):
    if db.execute("PRAGMA auto_vacuum").fetchone()[0] == 1:
        return
    db.execute("PRAGMA auto_vacuum=FULL")
    if db.execute("PRAGMA auto_vacuum").fetchone()[0] != 1:
        # Older populated stores can only switch the page layout outside a transaction.
        db.execute("VACUUM")


def _has_timing(db):
    return (
        db.execute("SELECT 1 FROM sqlite_schema WHERE name='timing_daily'").fetchone() is not None
    )


def _enable_timing(db):
    if not _has_timing(db):
        for statement in _TIMING_SCHEMA:
            db.execute(statement)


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


def _prune_timing(db, settings, day, *, keep=None):
    cutoff = _cutoff(settings, day)
    db.execute("DELETE FROM timing_daily WHERE day < ?", (cutoff,))
    db.execute("DELETE FROM timing_owners WHERE day < ?", (cutoff,))
    db.execute(
        """DELETE FROM timing_owners WHERE seat IN (
            SELECT seat FROM timing_owners ORDER BY seat IS ? DESC, day DESC, recorder DESC, seat
            LIMIT -1 OFFSET ?)""",
        (keep, settings["max_threads"]),
    )


def _coverage():
    return {"threads": 0, "baseline_intervals": 0, "counter_gaps": 0}


def _bucket():
    return {"root": _ZERO, "child": _ZERO, **_coverage()}


def _token_map(values):
    return dict(zip(TOKEN_FIELDS, values, strict=True))


def _timing_values(values):
    connected, active, tokens, gaps, samples = values
    return {
        "connected_seconds": connected / _SECOND_NS,
        "active_seconds": active / _SECOND_NS,
        "inclusive_tokens": tokens,
        "clock_gaps": gaps,
        "token_samples": samples,
        "tokens_per_hour": tokens * (3600 * _SECOND_NS) / connected
        if connected and samples
        else None,
    }


def _timing_report(days, *, aggregate=False):
    totals = tuple(sum(row[index] for row in days.values()) for index in range(len(_TIMING_FIELDS)))
    return {
        **_timing_values(totals),
        "denominator": "managed-root-hours" if aggregate else "managed-root-connected-hours",
        "days": {
            (_EPOCH + timedelta(days=day)).isoformat(): _timing_values(values)
            for day, values in sorted(days.items())
        },
    }


def _timing_days(db, settings, seat, day):
    by_seat = {}
    aggregate = {}
    if settings is not None and _has_timing(db):
        for row in db.execute(
            "SELECT * FROM timing_daily WHERE day>=? AND (? IS NULL OR seat=?)",
            (_cutoff(settings, day), seat, seat),
        ):
            bucket = by_seat.setdefault(row["seat"], {})
            values = tuple(int(row[field]) for field in _TIMING_FIELDS)
            bucket[row["day"]] = values
            prior = aggregate.get(row["day"])
            aggregate[row["day"]] = _sum(prior, values) if prior is not None else values
    return by_seat, aggregate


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
    timing_by_seat, timing_total = _timing_days(db, settings, seat, day)
    for alias in timing_by_seat:
        seats.setdefault(alias, _bucket())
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
        "timing": _timing_report(timing_total, aggregate=True),
        "seats": {
            alias: bucket
            | {role: _token_map(bucket[role]) for role in ("root", "child")}
            | {"timing": _timing_report(timing_by_seat.get(alias, {}))}
            for alias, bucket in sorted(seats.items())
        },
        "coverage": {field: aggregate[field] for field in _coverage()},
    }


def report(directory, *, seat=None):
    """Read existing aggregates without creating files or extending retention."""
    if seat is not None:
        validate_seat(seat)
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
        if enabled:
            _bound_file_growth(db)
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
            if enabled:
                _enable_timing(db)
            if _has_timing(db):
                _prune_timing(db, settings, day)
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


def _write_timing(db, seat, day, *, connected=0, active=0, tokens=None, gap=False):
    total = None
    if tokens is not None:
        saved = db.execute(
            "SELECT inclusive_tokens FROM timing_daily WHERE seat=? AND day=?", (seat, day)
        ).fetchone()
        total = str(tokens + (int(saved[0]) if saved is not None else 0))
    db.execute(
        """INSERT INTO timing_daily VALUES(?,?,?,?,?,?,?) ON CONFLICT(seat,day) DO UPDATE SET
        connected_ns=connected_ns+excluded.connected_ns,active_ns=active_ns+excluded.active_ns,
        inclusive_tokens=coalesce(?,inclusive_tokens),clock_gaps=clock_gaps+excluded.clock_gaps,
        token_samples=token_samples+excluded.token_samples""",
        (
            seat,
            day,
            connected,
            active,
            total if total is not None else "0",
            gap,
            tokens is not None,
            total,
        ),
    )


def _write_span(db, seat, since, until, cutoff, *, active):
    if since >= until:
        return
    for day in range(max(since // _DAY_NS, cutoff), (until - 1) // _DAY_NS + 1):
        elapsed = min(until, (day + 1) * _DAY_NS) - max(since, day * _DAY_NS)
        _write_timing(db, seat, day, connected=elapsed, active=elapsed if active else 0)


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
        self._clock = None
        self._rate_floor = 0
        self._rate_origin = None
        self._token_clocks = {}
        self._active_turn = None
        self._last_turn = None

    @classmethod
    def open(cls, directory, *, seat, lineage, epoch):
        """Open only an already-enabled store. A new recorder has no prior interval."""
        validate_seat(seat)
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
            settings = _settings(db)
            if settings is None or not settings["enabled"]:
                return None
            _bound_file_growth(db)
            with store.transaction(db):
                settings = _settings(db)
                if settings is None or not settings["enabled"]:
                    return None
                _enable_timing(db)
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

    def connected(self, *, stamp=None):
        """Begin timing at the first verified admission of the attached root."""
        with self._lock:
            if self._closed or self._clock is not None:
                return
            if self._root is None:
                raise UsageError("Bind the verified root before observing its connection.")
            with _connect(self.directory, write=True) as db:
                if db is None:
                    return
                with store.transaction(db):
                    settings = _settings(db)
                    if not self._enabled(settings):
                        return
                    owner = self._timing_owner(db)
                    if owner is not None and owner["recorder"] >= self._recorder:
                        return
                    sample = _stamp(stamp)
                    day = sample[1] // _DAY_NS
                    covered_until = owner["covered_until_ns"] if owner is not None else 0
                    db.execute(
                        """INSERT INTO timing_owners VALUES(?,?,?,?) ON CONFLICT(seat)
                        DO UPDATE SET recorder=excluded.recorder,day=max(day,excluded.day)""",
                        (self.seat, self._recorder, day, covered_until),
                    )
                    _prune_timing(db, settings, day, keep=self.seat)
                    self._clock = self._rate_origin = sample
                    self._rate_floor = covered_until

    def turn_started(self, turn_id, *, stamp=None):
        """Observe a verified joined root turn boundary without persisting its identifier."""
        _identifier(turn_id)
        with self._lock:
            if turn_id in (self._active_turn, self._last_turn):
                return
            # A superseding start cannot establish where the prior turn ended.
            if self._boundary(stamp, active=False, discard=self._active_turn is not None):
                self._active_turn = turn_id

    def turn_completed(self, turn_id, *, stamp=None, timed=True):
        """Close the currently observed active turn at its matching terminal boundary."""
        _identifier(turn_id)
        with self._lock:
            if turn_id == self._active_turn and (not timed or self._boundary(stamp, active=True)):
                self._active_turn = None
                self._last_turn = turn_id

    def disconnected(self, *, stamp=None):
        """Record a verified clean disconnect and discard any unfinished active tail."""
        with self._lock:
            try:
                if self._active_turn is None:
                    self._boundary(stamp, active=False)
            finally:
                self.close()

    @property
    def timing_open(self):
        return not self._closed and self._clock is not None

    def _timing_owner(self, db):
        return db.execute("SELECT * FROM timing_owners WHERE seat=?", (self.seat,)).fetchone()

    def _boundary(self, stamp, *, active, discard=False):
        if self._closed or self._clock is None:
            return False
        with _connect(self.directory, write=True) as db:
            if db is None:
                return False
            with store.transaction(db):
                settings = _settings(db)
                if not self._enabled(settings):
                    self.close()
                    return False
                return self._advance_time(
                    db, settings, _stamp(stamp), active=active, discard=discard
                )

    def _advance_time(self, db, settings, sample, *, active, discard=False):
        owner = self._timing_owner(db)
        if owner is None or owner["recorder"] != self._recorder:
            self._clock = self._rate_origin = None
            self._token_clocks.clear()
            if owner is not None:
                self.close()
            return False
        before_mono, before_wall = self._clock
        sample_mono, sample_wall = sample
        elapsed = sample_mono - before_mono
        wall_elapsed = sample_wall - before_wall
        self._clock = sample
        clock_gap = elapsed < 0 or wall_elapsed < 0 or abs(wall_elapsed - elapsed) > _CLOCK_SKEW_NS
        if discard or clock_gap:
            if clock_gap:
                _write_timing(db, self.seat, owner["day"], gap=True)
            self._rate_floor = max(self._rate_floor, owner["covered_until_ns"])
            self._rate_origin = None
            self._token_clocks.clear()
            return True
        since = max(before_wall, owner["covered_until_ns"])
        until = min(before_wall + elapsed, 2**63 - 1)
        day = max(owner["day"], sample_wall // _DAY_NS, until // _DAY_NS)
        _write_span(db, self.seat, since, until, _cutoff(settings, day), active=active)
        db.execute(
            "UPDATE timing_owners SET day=?,covered_until_ns=max(covered_until_ns,?) WHERE seat=?",
            (day, until, self.seat),
        )
        _prune_timing(db, settings, day, keep=self.seat)
        return True

    def _observe_rate(self, db, settings, key, sample, delta, *, newborn, disposition):
        prior = self._token_clocks.pop(key, self._rate_origin if newborn else None)
        if disposition == "gap":
            return
        self._token_clocks[key] = sample
        while len(self._token_clocks) > settings["max_threads"]:
            self._token_clocks.pop(next(iter(self._token_clocks)))
        if prior is None or disposition not in {"counted", "duplicate"}:
            return
        start_mono, start_wall = prior
        sample_mono, sample_wall = sample
        day = sample_wall // _DAY_NS
        if (
            sample_mono > start_mono
            and start_wall >= self._rate_floor
            and day == start_wall // _DAY_NS
            and day >= _cutoff(settings, day)
        ):
            _write_timing(db, self.seat, day, tokens=delta[-1])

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
        """Discard unobserved time at disconnect or failure."""
        with self._lock:
            self._closed = True
            self._clock = self._rate_origin = None
            self._token_clocks.clear()

    def observe(
        self,
        thread_id,
        parent_thread_id,
        cumulative,
        *,
        fresh=False,
        now=None,
        stamp=None,
        timed=True,
    ):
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
            return self._record(key, parent, counts, fresh, day, stamp, timed)

    def _record(self, key, parent, counts, fresh, day, stamp, timed):
        with _connect(self.directory, write=True) as db:
            if db is None:
                return "unavailable"
            with store.transaction(db):
                settings = _settings(db)
                if not self._enabled(settings):
                    self.close()
                    return "unavailable"
                day = max(day, settings["day"])
                db.execute("UPDATE settings SET day=? WHERE id=1 AND day<?", (day, day))
                _prune(db, settings, day)
                return self._observe(db, settings, key, parent, counts, fresh, day, stamp, timed)

    def _observe(self, db, settings, key, parent, counts, fresh, day, stamp, timed):
        previous = db.execute("SELECT * FROM threads WHERE id=?", (key,)).fetchone()
        identity = parent, self.seat, self._lineage, self.epoch
        if previous is not None and (
            tuple(previous[field] for field in ("parent", "seat", "lineage", "epoch")) != identity
            or previous["recorder"] > self._recorder
        ):
            return "stale"
        timed_sample = None
        if self._clock is not None and timed:
            sample = _stamp(stamp)
            if self._advance_time(db, settings, sample, active=self._active_turn is not None):
                timed_sample = sample
            elif self._closed:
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
        if timed_sample is not None:
            self._observe_rate(
                db,
                settings,
                key,
                timed_sample,
                delta,
                newborn=fresh and previous is None,
                disposition=disposition,
            )
        _prune(db, settings, day, keep=key)
        return disposition
