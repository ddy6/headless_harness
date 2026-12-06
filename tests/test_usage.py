from concurrent.futures import ThreadPoolExecutor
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
