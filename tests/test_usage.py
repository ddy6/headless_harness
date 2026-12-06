import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, timedelta
from threading import Barrier

import pytest

from harness import usage

ROOT = "native-root-fixture-token"
CHILD = "native-child-fixture-token"
LINEAGE = "native-lineage-fixture-token"


@pytest.fixture
def directory(tmp_path):
    result = tmp_path / "deployment"
    result.mkdir(mode=0o700)
    return result


def counts(value):
    return {
        "inputTokens": value,
        "cachedInputTokens": value,
        "outputTokens": value * 2,
        "reasoningOutputTokens": value,
        "totalTokens": value * 3,
    }


def recorder(directory, *, seat="engine", lineage=LINEAGE, epoch=1, thread=ROOT):
    result = usage.UsageRecorder.open(directory, seat=seat, lineage=lineage, epoch=epoch)
    assert result is not None
    result.attach(thread)
    return result


def test_disabled_usage_is_write_free_and_has_complete_empty_report(directory):
    assert usage.UsageRecorder.open(directory, seat="engine", lineage=LINEAGE, epoch=1) is None
    assert usage.report(directory, seat="engine") == usage.report(None, seat="engine")
    empty = usage.configure(directory, enabled=False)
    assert empty == usage.configure(None, enabled=False)
    assert empty["coverage_mode"] == "observed-only" and not empty["enabled"]
    assert empty["seats"] == {}
    assert set(empty["totals"]["root"]) == set(usage.TOKEN_FIELDS)
    assert not list(directory.iterdir())


def test_exact_root_and_child_deltas_with_reconnect_reports(directory):
    usage.configure(directory, enabled=True)
    active = recorder(directory)
    assert active.observe(ROOT, None, counts(40)) == "baseline"
    assert active.observe(ROOT, None, counts(45)) == "counted"
    assert active.observe(CHILD, "foreign-owner", counts(900)) == "stale"
    assert active.observe("foreign-root", None, counts(900)) == "stale"
    assert active.observe(CHILD, ROOT, counts(20)) == "baseline"
    assert active.observe(CHILD, ROOT, counts(23)) == "counted"
    assert active.observe(CHILD, ROOT, counts(23)) == "duplicate"
    assert active.parent_for(CHILD) == ROOT
    assert active.parent_for(ROOT) is None
    active.close()
    assert active.parent_for(CHILD) is None
    assert active.observe(ROOT, None, counts(300)) == "unavailable"

    resumed = recorder(directory)
    assert resumed.parent_for(CHILD) == ROOT
    assert resumed.observe(ROOT, None, counts(45)) == "baseline"
    # The child's earlier increment while the recorder was absent is uncovered.
    assert resumed.observe(CHILD, ROOT, counts(50)) == "baseline"
    assert resumed.observe(CHILD, ROOT, counts(52)) == "counted"
    assert resumed.observe(ROOT, None, counts(46)) == "counted"
    result = usage.report(directory)
    assert result["totals"]["root"]["totalTokens"] == 18
    assert result["totals"]["child"]["totalTokens"] == 15
    assert result["totals"]["root"]["cacheWriteInputTokens"] == 0
    assert result["coverage"] == {"threads": 2, "baseline_intervals": 4, "counter_gaps": 0}
    image = (directory / usage.DATABASE).read_bytes()
    assert not any(identifier.encode() in image for identifier in (ROOT, CHILD, LINEAGE))
    assert usage.report(directory, seat="engine")["totals"] == result["totals"]
    assert usage.report(directory, seat="another")["coverage"]["threads"] == 0
    assert image == (directory / usage.DATABASE).read_bytes()


def test_zero_known_birth_and_counter_regression_quarantines_interval(directory):
    usage.configure(directory, enabled=True)
    active = recorder(directory)
    assert active.observe(ROOT, None, counts(4), fresh=True) == "counted"
    assert active.observe(ROOT, None, counts(7)) == "counted"
    assert active.observe(ROOT, None, counts(3)) == "gap"
    assert active.observe(ROOT, None, counts(9)) == "gap"
    assert usage.report(directory)["coverage"]["counter_gaps"] == 1
    assert usage.report(directory)["totals"]["root"]["totalTokens"] == 21

    resumed = recorder(directory)
    assert resumed.observe(ROOT, None, counts(9), fresh=True) == "baseline"
    assert resumed.observe(ROOT, None, counts(10)) == "counted"
    assert active.observe(ROOT, None, counts(11)) == "stale"
    result = usage.report(directory)
    assert result["coverage"] == {"threads": 1, "baseline_intervals": 1, "counter_gaps": 1}
    assert result["totals"]["root"]["totalTokens"] == 24


def test_disable_invalidates_existing_recorders_and_keeps_history(directory):
    usage.configure(directory, enabled=True, retention_days=12, max_threads=9)
    old = recorder(directory)
    old.observe(ROOT, None, counts(3), fresh=True)
    paused = usage.configure(directory, enabled=False)
    assert (paused["retention_days"], paused["max_threads"]) == (12, 9)
    assert paused["totals"]["root"]["totalTokens"] == 9
    assert usage.UsageRecorder.open(directory, seat="engine", lineage=LINEAGE, epoch=1) is None
    assert old.observe(ROOT, None, counts(5)) == "unavailable"
    usage.configure(directory, enabled=True)
    assert old.observe(ROOT, None, counts(6)) == "unavailable"
    current = recorder(directory)
    assert current.observe(ROOT, None, counts(20)) == "baseline"
    assert current.observe(ROOT, None, counts(21)) == "counted"
    assert usage.report(directory)["totals"]["root"]["totalTokens"] == 12


def test_retention_and_capacity_with_read_only_expiry(directory, monkeypatch):
    day = 20_000
    monkeypatch.setattr(usage, "_today", lambda now=None: day)
    usage.configure(directory, enabled=True, retention_days=2, max_threads=2)
    active = recorder(directory)
    active.observe(ROOT, None, counts(1), fresh=True)
    active.observe(CHILD, ROOT, counts(2), fresh=True)
    day += 1
    active.observe(ROOT, None, counts(4))
    active.observe("another-child-fixture", ROOT, counts(7), fresh=True)
    result = usage.report(directory)
    assert result["coverage"]["threads"] == 2
    assert result["totals"]["root"]["totalTokens"] == 12
    assert result["totals"]["child"]["totalTokens"] == 21
    assert active.parent_for(CHILD) is None
    day += 1
    assert usage.report(directory)["totals"]["root"]["totalTokens"] == 9
    day += 1
    assert usage.report(directory)["coverage"]["threads"] == 0
    # Expired threads rebaseline rather than restoring their out-of-window history.
    assert active.observe(ROOT, None, counts(20)) == "baseline"
    assert usage.report(directory)["totals"]["root"]["totalTokens"] == 0


def test_concurrent_authorized_seats_and_foreign_generation(directory):
    usage.configure(directory, enabled=True)
    left = recorder(directory)
    right = recorder(directory, seat="review", lineage="unrelated-lineage", thread="review-id")
    barrier = Barrier(2)

    def collect(scope, thread):
        barrier.wait(timeout=5)
        assert scope.observe(thread, None, counts(2), fresh=True) == "counted"
        assert scope.observe(thread, None, counts(5)) == "counted"

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(collect, left, ROOT)
        second = workers.submit(collect, right, "review-id")
        first.result(timeout=6)
        second.result(timeout=6)
    assert usage.report(directory)["totals"]["root"]["totalTokens"] == 30
    assert usage.report(directory, seat="engine")["totals"]["root"]["totalTokens"] == 15

    left.observe(CHILD, ROOT, counts(8))
    foreign = recorder(directory, epoch=2)
    assert foreign.parent_for(CHILD) is None
    assert foreign.observe(CHILD, ROOT, counts(10)) == "stale"


def test_invalid_settings_native_counts_and_unsafe_usage_store(directory, tmp_path):
    with pytest.raises(usage.UsageError, match="Register"):
        usage.configure(None, enabled=True)
    for settings in ({"retention_days": 0}, {"max_threads": True}, {"max_threads": 4097}):
        with pytest.raises(usage.UsageError):
            usage.configure(directory, enabled=True, **settings)
    assert not list(directory.iterdir())
    usage.configure(directory, enabled=True)
    active = recorder(directory)
    with pytest.raises(usage.UsageError, match="incomplete"):
        active.observe(ROOT, None, {"totalTokens": 10})
    with pytest.raises(usage.UsageError, match="nonnegative"):
        active.observe(ROOT, None, counts(-1))
    with pytest.raises(usage.UsageError, match="owning root"):
        active.attach("replaced-native-root")
    assert usage.report(directory)["seats"] == {}
    destination = tmp_path / "unrelated"
    destination.write_text("not a database", encoding="ascii")
    path = directory / usage.DATABASE
    path.unlink()
    path.symlink_to(destination)
    with pytest.raises(usage.UsageError, match="owner-only"):
        usage.report(directory)
    assert destination.read_text(encoding="ascii") == "not a database"


def test_recovery_image_cannot_enable_recording(directory):
    (directory / "recovery.json").write_text("{}", encoding="ascii")
    with pytest.raises(usage.UsageError, match="read-only"):
        usage.configure(directory, enabled=True)
    assert not (directory / usage.DATABASE).exists()


@pytest.fixture
def timed_day(monkeypatch):
    day = 20_000
    monkeypatch.setattr(usage.time, "time", lambda: day * 86400)
    return day


def stamp(day, seconds, *, wall=None):
    return seconds * 10**9, (day * 86400 + (seconds if wall is None else wall)) * 10**9


def utc_day(day):
    return (date(1970, 1, 1) + timedelta(days=day)).isoformat()


def test_connected_and_active_time_match_inclusive_tokens_on_same_interval(directory, timed_day):
    usage.configure(directory, enabled=True)
    active = recorder(directory)

    def offset(seconds):
        return stamp(timed_day, seconds)

    active.connected(stamp=offset(0))
    active.turn_started("original-turn", stamp=offset(10))
    active.turn_started("original-turn", stamp=offset(11))
    active.observe(ROOT, None, counts(4), fresh=True, stamp=offset(20))
    active.observe(CHILD, ROOT, counts(2), fresh=True, stamp=offset(25))
    active.turn_completed("foreign-turn", stamp=offset(27))
    active.turn_completed("original-turn", stamp=offset(30))
    active.turn_completed("original-turn", stamp=offset(35))
    active.disconnected(stamp=offset(40))
    active.disconnected(stamp=offset(400))

    result = usage.report(directory)
    values = {
        "connected_seconds": 40.0,
        "active_seconds": 20.0,
        "inclusive_tokens": 18,
        "tokens_per_hour": 1620.0,
        "clock_gaps": 0,
        "token_samples": 2,
    }
    assert result["timing"] == {
        **values,
        "denominator": "managed-root-hours",
        "days": {utc_day(timed_day): values},
    }
    assert result["seats"]["engine"]["timing"] == result["timing"] | {
        "denominator": "managed-root-connected-hours"
    }
    image = (directory / usage.DATABASE).read_bytes()
    assert not any(
        identifier.encode() in image for identifier in (ROOT, CHILD, LINEAGE, "original-turn")
    )


def test_crash_reconnect_and_disable_keep_tail_and_offline_tokens_out_of_rate(directory, timed_day):
    usage.configure(directory, enabled=True)
    active = recorder(directory)
    active.connected(stamp=stamp(timed_day, 0))
    active.turn_started("first", stamp=stamp(timed_day, 5))
    active.observe(ROOT, None, counts(4), fresh=True, stamp=stamp(timed_day, 15))
    active.close()

    resumed = recorder(directory)
    resumed.connected(stamp=stamp(timed_day, 100))
    resumed.turn_started("second", stamp=stamp(timed_day, 100))
    resumed.observe(ROOT, None, counts(42), stamp=stamp(timed_day, 101))
    resumed.observe(ROOT, None, counts(44), stamp=stamp(timed_day, 110))
    resumed.disconnected(stamp=stamp(timed_day, 120))

    paused = recorder(directory)
    paused.connected(stamp=stamp(timed_day, 200))
    usage.configure(directory, enabled=False)
    paused.turn_started("while-disabled", stamp=stamp(timed_day, 210))
    usage.configure(directory, enabled=True)
    paused.disconnected(stamp=stamp(timed_day, 240))

    result = usage.report(directory)
    assert result["totals"]["root"]["totalTokens"] == 18
    assert result["timing"]["connected_seconds"] == 25
    assert result["timing"]["active_seconds"] == 20
    assert result["timing"]["inclusive_tokens"] == 18


def test_clean_disconnect_with_unfinished_turn_keeps_whole_tail_unobserved(directory, timed_day):
    usage.configure(directory, enabled=True)
    active = recorder(directory)
    active.connected(stamp=stamp(timed_day, 0))
    active.turn_started("in-progress", stamp=stamp(timed_day, 2))
    active.observe(ROOT, None, counts(4), fresh=True, stamp=stamp(timed_day, 5))
    active.disconnected(stamp=stamp(timed_day, 30))
    active.turn_completed("in-progress", stamp=stamp(timed_day, 31))

    timing = usage.report(directory)["timing"]
    assert (timing["connected_seconds"], timing["active_seconds"]) == (5, 3)
    assert timing["inclusive_tokens"] == 12


def test_new_join_without_matching_completion_breaks_time_and_rate_pairing(directory, timed_day):
    usage.configure(directory, enabled=True)
    active = recorder(directory)
    active.connected(stamp=stamp(timed_day, 0))
    active.turn_started("old", stamp=stamp(timed_day, 2))
    active.observe(ROOT, None, counts(2), fresh=True, stamp=stamp(timed_day, 5))
    active.turn_started("new", stamp=stamp(timed_day, 20))
    active.turn_completed("old", stamp=stamp(timed_day, 21))
    active.observe(ROOT, None, counts(7), stamp=stamp(timed_day, 25))
    active.observe(ROOT, None, counts(9), stamp=stamp(timed_day, 27))
    active.turn_completed("new", stamp=stamp(timed_day, 30))
    active.disconnected(stamp=stamp(timed_day, 35))

    result = usage.report(directory)
    timing = result["timing"]
    assert (timing["connected_seconds"], timing["active_seconds"]) == (20, 13)
    assert (timing["inclusive_tokens"], timing["token_samples"]) == (12, 2)
    assert result["totals"]["root"]["totalTokens"] == 27


def test_same_seat_fences_old_writer_while_team_sums_other_root_hours(directory, timed_day):
    usage.configure(directory, enabled=True)
    older = recorder(directory)
    older.connected(stamp=stamp(timed_day, 0))
    older.turn_started("first", stamp=stamp(timed_day, 0))
    older.turn_completed("first", stamp=stamp(timed_day, 20))
    newer = recorder(directory)
    newer.connected(stamp=stamp(timed_day, 15))
    newer.turn_started("next", stamp=stamp(timed_day, 15))
    assert older.observe(ROOT, None, counts(40), stamp=stamp(timed_day, 25)) == "stale"
    newer.turn_completed("next", stamp=stamp(timed_day, 30))
    newer.close()

    review = recorder(directory, seat="review", thread="review-root")
    review.connected(stamp=stamp(timed_day, 14))
    review.disconnected(stamp=stamp(timed_day, 24))
    team = usage.report(directory)["timing"]
    engine = usage.report(directory, seat="engine")["timing"]
    assert (team["connected_seconds"], engine["connected_seconds"]) == (40, 30)
    assert (team["active_seconds"], engine["active_seconds"]) == (30, 30)
    assert team["tokens_per_hour"] is None


def test_clock_discontinuity_does_not_credit_tail_or_match_tokens_in_old_wall_span(
    directory, timed_day
):
    usage.configure(directory, enabled=True)
    active = recorder(directory)
    active.connected(stamp=stamp(timed_day, 0))
    active.turn_started("first", stamp=stamp(timed_day, 0))
    active.observe(ROOT, None, counts(5), fresh=True, stamp=stamp(timed_day, 30))
    active.observe(ROOT, None, counts(6), stamp=stamp(timed_day, 40, wall=2))
    active.observe(ROOT, None, counts(7), stamp=stamp(timed_day, 48, wall=10))
    active.observe(ROOT, None, counts(8), stamp=stamp(timed_day, 73, wall=35))
    active.observe(ROOT, None, counts(9), stamp=stamp(timed_day, 74, wall=36))
    active.turn_completed("first", stamp=stamp(timed_day, 75, wall=37))

    result = usage.report(directory)
    assert result["totals"]["root"]["totalTokens"] == 27
    assert result["timing"]["clock_gaps"] == 1
    assert result["timing"]["active_seconds"] == result["timing"]["connected_seconds"] == 37
    assert result["timing"]["inclusive_tokens"] == 18


def test_utc_split_and_cross_day_token_batch(directory, timed_day):
    usage.configure(directory, enabled=True)
    active = recorder(directory)
    active.connected(stamp=stamp(timed_day, 86395))
    active.turn_started("first", stamp=stamp(timed_day, 86395))
    active.observe(ROOT, None, counts(4), fresh=True, stamp=stamp(timed_day, 86399))
    active.observe(ROOT, None, counts(9), stamp=stamp(timed_day, 86401))
    active.observe(ROOT, None, counts(10), stamp=stamp(timed_day, 86405))
    active.turn_completed("first", stamp=stamp(timed_day, 86410))
    result = usage.report(directory)
    assert result["totals"]["root"]["totalTokens"] == 30
    assert result["timing"]["inclusive_tokens"] == 15
    before, after = result["timing"]["days"].values()
    assert (before["connected_seconds"], before["inclusive_tokens"]) == (5, 12)
    assert (after["connected_seconds"], after["inclusive_tokens"]) == (10, 3)


def test_legacy_v1_store_read_write_compatibility_and_timing_prune(directory, timed_day):
    with usage._connect(directory, write=True, create=True) as db, usage.store.transaction(db):
        usage._ensure_settings(db, timed_day)
        db.execute("UPDATE settings SET enabled=1, retention_days=1, max_threads=1 WHERE id=1")
        db.execute(
            "INSERT INTO threads VALUES('opaque',NULL,'engine','opaque',1,0,?,'[5,0,0,0,0,5]',0)",
            (timed_day,),
        )
        db.execute("INSERT INTO daily VALUES('opaque',?,'[5,0,0,0,0,5]',0,0)", (timed_day,))
    path = directory / usage.DATABASE
    original = path.read_bytes()
    assert usage.report(directory)["totals"]["root"]["totalTokens"] == 5
    assert usage.report(directory)["timing"]["tokens_per_hour"] is None
    assert path.read_bytes() == original

    active = recorder(directory)
    active.connected(stamp=stamp(timed_day, 0))
    active.disconnected(stamp=stamp(timed_day, 30))
    with closing(sqlite3.connect(path)) as db:
        # The pre-timing schema version and v1 queries remain usable after the additive upgrade.
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert db.execute("SELECT totals FROM daily").fetchall() == [("[5,0,0,0,0,5]",)]
        assert db.execute("PRAGMA auto_vacuum").fetchone() == (1,)
    newer = recorder(directory, seat="review", thread="review-root")
    newer.connected(stamp=stamp(timed_day + 1, 0))
    newer.disconnected(stamp=stamp(timed_day + 1, 40))
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT seat,day FROM timing_daily").fetchall() == [
            ("review", timed_day + 1)
        ]
        assert db.execute("SELECT seat FROM timing_owners").fetchall() == [("review",)]
