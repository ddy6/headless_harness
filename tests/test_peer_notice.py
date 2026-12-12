from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from test_peer_links import endpoints as endpoints
from test_peer_links import initialize, pair
from test_peer_mail import connect, receive, send

from harness import dispatch, peer_links, peer_mail, peer_notice, store, waits
from harness.managed import DISCONNECTED


def attempts(team):
    _, state = peer_links._source(team[0])
    with peer_links._links(state) as db:
        if (
            db is None
            or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='peer_notice_attempts'"
            ).fetchone()
        ):
            return []
        return [
            dict(row) for row in db.execute("SELECT * FROM peer_notice_attempts ORDER BY rowid")
        ]


def test_commit_precedes_offline_hint_and_original_reconnect_receipt(endpoints):
    source, target = endpoints
    sender, link = connect(source), pair(source, target)
    hinted = []

    def signal(endpoint, reference):
        # Each exclusive lock is available, and a separate reader sees committed mail.
        for repo, deployed, _, _ in endpoints:
            with store.connect(deployed.directory, deployed.id):
                pass
        assert peer_mail.operator_metadata(target[1])[0]["id"] == reference
        hinted.append((endpoint, reference))
        raise OSError("fixture endpoint unavailable")

    sent = send(source, sender, link, signal=signal)
    assert send(source, sender, link, signal=signal) == sent
    assert hinted == [(DISCONNECTED, sent["id"])] * 2
    assert attempts(target) == []
    reader = connect(target)
    assert list(peer_notice.pending(target[1], reader)) == [sent["id"]]

    def request(method, params):
        (row,) = attempts(target)
        assert row["outcome"] == "unknown" and row["id"] == params["clientUserMessageId"]
        assert method == "turn/start" and params["threadId"] == reader.thread
        assert sent["id"] in params["input"][0]["text"]
        assert "review ready" not in params["input"][0]["text"]
        return {"turn": {"id": "original-return"}}

    outcome = peer_notice.receive(target[0], reader, sent["id"], None, request)
    assert outcome.outcome == dispatch.NoticeOutcome.DELIVERED
    (row,) = attempts(target)
    assert (row["outcome"], row["receipt"], row["expected_turn"]) == (
        "delivered",
        "original-return",
        None,
    )
    assert list(peer_notice.pending(target[1], reader)) == []
    denied = peer_notice.receive(target[0], reader, sent["id"], None, lambda *args: pytest.fail())
    assert denied.outcome == dispatch.NoticeOutcome.NOT_RESERVED
    assert peer_mail.inbox(target[0], reader) == [{**sent, "notice_outcome": "delivered"}]


def test_concurrent_hints_only_steer_the_exact_active_turn(endpoints):
    source, target = endpoints
    sender, reader = (connect(team) for team in endpoints)
    sent = send(source, sender, pair(source, target))
    barrier, calls = Barrier(2), []

    def request(method, params):
        calls.append((method, params["expectedTurnId"]))
        return {"turnId": "exact-active"}

    def notify(_):
        barrier.wait(5)
        return peer_notice.receive(target[0], reader, sent["id"], "exact-active", request).outcome

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(notify, range(2), timeout=10))
    assert sorted(outcomes) == [
        dispatch.NoticeOutcome.DELIVERED,
        dispatch.NoticeOutcome.NOT_RESERVED,
    ]
    assert calls == [("turn/steer", "exact-active")]
    (row,) = attempts(target)
    assert row["expected_turn"] == row["receipt"] == "exact-active"


@pytest.mark.parametrize(
    ("behavior", "status"),
    [("stale", "rejected"), ("wrong-turn", "ambiguous"), ("lost", "ambiguous")],
)
def test_failed_active_attempt_never_retries_or_starts_new_turn(endpoints, behavior, status):
    source, target = endpoints
    sender, reader = (connect(team) for team in endpoints)
    sent = send(source, sender, pair(source, target))
    calls = []

    def request(method, params):
        calls.append((method, params.get("expectedTurnId")))
        if behavior == "stale":
            raise dispatch.PeerInputRefused()
        if behavior == "lost":
            raise OSError("fixture reply lost")
        return {"turnId": "wrong-turn"}

    result = peer_notice.receive(target[0], reader, sent["id"], "prior-turn", request)
    assert result.outcome == status
    denied = peer_notice.receive(target[0], reader, sent["id"], None, request)
    assert denied.outcome == dispatch.NoticeOutcome.NOT_RESERVED
    assert calls == [("turn/steer", "prior-turn")]
    assert [(r["outcome"], r["receipt"]) for r in attempts(target)] == [(status, None)]
    assert peer_mail.inbox(target[0], reader) == [{**sent, "notice_outcome": status}]


def test_interrupted_attempt_keeps_unknown_after_ordinary_pickup(endpoints):
    source, target = endpoints
    sender, reader = (connect(team) for team in endpoints)
    link = pair(source, target)
    sent = send(source, sender, link)

    def interrupted(*args):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        peer_notice.receive(target[0], reader, sent["id"], None, interrupted)
    (reserved,) = attempts(target)
    assert reserved["outcome"] == "unknown"
    with store.connect(target[1].directory, target[1].id):
        assert peer_notice.unsettled(target[1], reader, reader.endpoint) == reserved["id"]
    reader = connect(target)
    assert list(peer_notice.pending(target[1], reader)) == []
    result = receive(target, reader, "pickup", sent["id"])
    assert result["body"] == "review ready"
    assert receive(target, reader, "ack", result["claim_id"])
    assert attempts(target) == [reserved]
    peer_links.remove(target[0], link["id"])
    expected = [{**sent, "status": "acked", "notice_outcome": "unknown"}]
    assert peer_mail.inbox(target[0], reader) == peer_mail.operator_metadata(target[1]) == expected
    with store.connect(target[1].directory, target[1].id):
        # Pickup proves message consumption, not the fate of the earlier native input.
        assert peer_notice.unsettled(target[1], reader, reader.endpoint) == reserved["id"]
    with store.connect(source[1].directory, source[1].id):
        assert peer_notice.unsettled(source[1], sender, sender.endpoint) is None


def test_append_receipt_if_grant_revoked_during_submitted_notice(endpoints):
    source, target = endpoints
    sender, reader = (connect(team) for team in endpoints)
    grant = pair(source, target)
    sent = send(source, sender, grant)
    later = send(source, sender, grant, client_id="revoke-before-reserve")

    def revoke(method, params):
        assert method == "turn/start"
        peer_links.remove(source[0], grant["id"])
        return {"turn": {"id": "submitted-before-revoke"}}

    result = peer_notice.receive(target[0], reader, sent["id"], None, revoke)
    assert result.outcome == dispatch.NoticeOutcome.DELIVERED
    assert attempts(target)[0]["receipt"] == "submitted-before-revoke"
    assert list(peer_notice.pending(target[1], reader)) == []
    denied = peer_notice.receive(target[0], reader, later["id"], None, lambda *args: pytest.fail())
    assert denied.outcome == dispatch.NoticeOutcome.NOT_RESERVED
    assert len(attempts(target)) == 1


def test_open_wait_defers_without_consuming_the_attempt(endpoints):
    source, target = endpoints
    sender, reader = (connect(team) for team in endpoints)
    sent = send(source, sender, pair(source, target))
    child = {
        "child": store.new_id(),
        "parent": reader.thread,
        "slot": "reviewer",
        "ordinal": 0,
        "role": "reviewer",
        "model": "luna",
        "effort": "medium",
        "duties": ["wait-owner"],
    }
    dep = target[1]
    job = waits.OwnedResult(reader.thread, "session", "fixture-job", "running")
    with store.connect(dep.directory, dep.id) as db:
        with store.transaction(db):
            store.bind_child_in_transaction(db, reader.lineage, reader.epoch, reader.thread, child)
            db.execute(
                """INSERT INTO launch_specs(intent,spec)
                   SELECT id,? FROM launch_intents WHERE lineage=? AND epoch=?""",
                (store.encoded({"slots": {"reviewer": child}}), reader.lineage, reader.epoch),
            )
        cycle = waits.prepare(
            db, reader, child["child"], job, clock="fixture", boot="boot", deadline=100
        )["id"]
    held = peer_notice.receive(target[0], reader, sent["id"], None, lambda *args: pytest.fail())
    assert held.outcome == dispatch.NoticeOutcome.HELD
    assert attempts(target) == []
    assert list(peer_notice.pending(dep, reader)) == [sent["id"]]
    with store.connect(dep.directory, dep.id) as db:
        waits.record_turn(db, reader, cycle, "manual")
        waits.inspected(db, reader, cycle, job, turn="manual", first_action=True)
    delivered = peer_notice.receive(
        target[0], reader, sent["id"], None, lambda *args: {"turn": {"id": "after-wait"}}
    )
    assert delivered.outcome == dispatch.NoticeOutcome.DELIVERED


def test_candidate_pages_release_locks_skip_stale_and_have_a_high_water(
    endpoints, tmp_path, monkeypatch
):
    stale_source, target = endpoints
    fresh_source = initialize(tmp_path / "third")
    stale, reader, fresh = (connect(team) for team in (*endpoints, fresh_source))
    stale_grant, fresh_grant = pair(stale_source, target), pair(fresh_source, target)
    red = send(stale_source, stale, stale_grant)
    green = send(fresh_source, fresh, fresh_grant)
    with store.connect(stale_source[1].directory, stale_source[1].id) as db, store.transaction(db):
        db.execute("UPDATE lineages SET retired=1 WHERE id=?", (stale.lineage,))
    monkeypatch.setattr(peer_notice, "_PAGE_SIZE", 1)
    candidates = peer_notice.pending(target[1], reader)
    assert next(candidates) == red["id"]
    denied = peer_notice.receive(target[0], reader, red["id"], None, lambda *args: pytest.fail())
    assert denied.outcome == dispatch.NoticeOutcome.NOT_RESERVED
    after_snapshot = send(fresh_source, fresh, fresh_grant, client_id="later")
    assert list(candidates) == [green["id"]]
    result = peer_notice.receive(
        target[0], reader, green["id"], None, lambda *args: {"turn": {"id": "fresh-source-return"}}
    )
    assert result.outcome == dispatch.NoticeOutcome.DELIVERED
    assert list(peer_notice.pending(target[1], reader)) == [red["id"], after_snapshot["id"]]
