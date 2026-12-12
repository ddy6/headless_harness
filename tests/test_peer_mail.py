from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest
from test_peer_links import initialize, pair

from harness import mail, peer_links, peer_mail, store
from harness.managed import DISCONNECTED, ENDPOINT_PREFIX


@pytest.fixture
def teams(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private-state"))
    return initialize(tmp_path / "first"), initialize(tmp_path / "second")


def connect(team):
    _, deployment, lineage, thread = team
    endpoint = f"{ENDPOINT_PREFIX}/tmp/harness-mail-{store.new_id()[:8]}/inbox"
    with store.connect(deployment.directory, deployment.id) as db, store.transaction(db):
        db.execute("UPDATE generations SET endpoint=? WHERE lineage=?", (endpoint, lineage))
    return peer_links.Actor(lineage, 1, thread, endpoint)


def send(team, actor, link, client_id="test-request", body="review ready", **kwargs):
    return peer_mail.publish(team[0], actor, link["id"], message_id=client_id, body=body, **kwargs)


def receive(team, actor, action, reference, **kwargs):
    key = "id" if action in {"pickup", "claim"} else "claim_id"
    return peer_mail.operate(team[0], actor, {"action": action, key: reference, **kwargs})


def test_empty_inbox_does_not_create_mail_or_pairing_state(teams):
    source, target = teams
    reader = connect(target)
    _, state = peer_links._source(target[0])
    assert peer_mail.inbox(target[0], reader) == []
    assert peer_mail.operator_metadata(target[1], lineage=target[2]) == []
    path = state / "peer-links.sqlite3"
    assert not path.exists()
    grant = pair(source, target)
    before = path.read_bytes()
    assert peer_mail.inbox(target[0], reader) == []
    assert path.read_bytes() == before
    with peer_links._links(state) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert (
            db.execute("SELECT name FROM sqlite_master WHERE name='peer_messages'").fetchone()
            is None
        )
        old = [dict(row) for row in db.execute("SELECT * FROM peer_links")]
    send(source, connect(source), grant)
    with peer_links._links(state) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert [dict(row) for row in db.execute("SELECT * FROM peer_links")] == old
    assert peer_links.list_links(target[0]) == [grant]


def test_operator_metadata_is_recipient_only_and_bounded(teams, tmp_path):
    source, target = teams
    foreign = initialize(tmp_path / "third")
    sender = connect(source)
    grant = pair(source, target)
    one = send(source, sender, grant)
    two = send(source, sender, grant, client_id="second")
    assert peer_mail.operator_metadata(source[1]) == peer_mail.operator_metadata(foreign[1]) == []
    assert peer_mail.operator_metadata(target[1], lineage=foreign[2]) == []
    assert peer_mail.operator_metadata(target[1], lineage=target[2]) == [two, one]
    assert peer_mail.operator_metadata(target[1], limit=1) == [two]
    with pytest.raises(ValueError, match="List up to 100"):
        peer_mail.operator_metadata(target[1], limit=101)


def test_offline_publish_and_reconnect_preserve_original_claim(teams):
    source, target = teams
    sender = connect(source)
    link = pair(source, target)
    ledger_paths = [team[1].directory / "state.sqlite3" for team in teams]
    before = [path.read_bytes() for path in ledger_paths]
    sent = send(source, sender, link, body="résumé prêt")
    assert sent["id"].startswith("peer:") and sent["status"] == "pending"
    assert sent["size"] == len("résumé prêt".encode())
    assert sent["sender_deployment"] == source[1].id
    assert send(source, sender, link, body="résumé prêt") == sent
    assert [path.read_bytes() for path in ledger_paths] == before
    assert peer_mail.inbox(source[0], sender) == []

    detached = peer_links.Actor(target[2], 1, target[3], DISCONNECTED)
    with pytest.raises(store.StateConflict, match="current connected writer"):
        peer_mail.inbox(target[0], detached)
    reader = connect(target)
    assert peer_mail.inbox(target[0], reader) == [sent]
    assert "body" not in sent and "claim_id" not in sent
    claimed = receive(target, reader, "claim", sent["id"])
    assert claimed["claim_id"].startswith("peer-claim:") and "body" not in claimed

    new_reader = connect(target)
    before_read = [path.read_bytes() for path in ledger_paths]
    with pytest.raises(store.StateConflict, match="current connected writer"):
        receive(target, reader, "read", claimed["claim_id"])
    assert receive(target, new_reader, "pickup", sent["id"]) == {**claimed, "body": "résumé prêt"}
    assert receive(target, new_reader, "read", claimed["claim_id"]) == {"body": "résumé prêt"}
    assert receive(target, new_reader, "ack", claimed["claim_id"]) is True
    assert receive(target, new_reader, "ack", claimed["claim_id"]) is True
    with pytest.raises(store.StateConflict, match="different terminal receipt"):
        receive(target, new_reader, "ack", claimed["claim_id"], disposition="declined")
    assert peer_mail.inbox(target[0], new_reader) == [{**sent, "status": "acked"}]
    assert [path.read_bytes() for path in ledger_paths] == before_read


def test_foreign_actor_and_changed_idempotency_refuse(teams, tmp_path):
    source, target = teams
    foreign = initialize(tmp_path / "third")
    sender, reader, unrelated = (connect(team) for team in (*teams, foreign))
    link = pair(source, target)
    other_link = pair(source, foreign)
    sent = send(source, sender, link)
    claim = receive(target, reader, "claim", sent["id"])
    for destination in (link, other_link):
        with pytest.raises(store.StateConflict, match="already binds a different request"):
            send(
                source,
                sender,
                destination,
                body="changed" if destination == link else "review ready",
            )
    with pytest.raises(store.StateConflict, match="current peer grant"):
        send(foreign, unrelated, link)
    with pytest.raises(store.StateConflict, match="current connected writer"):
        send(source, mail.Root(sender.lineage, sender.epoch, sender.thread), link)
    for action, reference in (
        ("pickup", sent["id"]),
        ("read", claim["claim_id"]),
        ("ack", claim["claim_id"]),
    ):
        with pytest.raises(store.StateConflict, match="No matching peer inbox item"):
            receive(foreign, unrelated, action, reference)
    with pytest.raises(store.StateConflict, match="no longer owns"):
        peer_mail.inbox(target[0], replace(reader, thread=store.new_id()))
    assert peer_mail.inbox(foreign[0], unrelated) == []


def test_correlated_reply_requires_original_claim_and_exact_reverse_grant(teams, tmp_path):
    source, target = teams
    sender, reader = (connect(team) for team in teams)
    outgoing = pair(source, target)
    incoming = pair(target, source)
    foreign = initialize(tmp_path / "third")
    distinct = pair(target, foreign)
    sent = send(source, sender, outgoing)
    with pytest.raises(store.StateConflict, match="original claimed message"):
        send(target, reader, incoming, reply_to=sent["id"])
    receive(target, reader, "claim", sent["id"])
    with pytest.raises(store.StateConflict, match="exact reverse route"):
        send(target, reader, distinct, reply_to=sent["id"])
    reply = send(target, reader, incoming, body="accepted", reply_to=sent["id"])
    assert reply["id"] != sent["id"] and reply["reply_to"] == sent["id"]
    assert peer_mail.inbox(source[0], sender) == [reply]
    assert receive(source, sender, "pickup", reply["id"])["body"] == "accepted"
    with pytest.raises(store.StateConflict, match="consumed"):
        send(target, reader, incoming, client_id="second-reply", reply_to=sent["id"])
    peer_links.remove(source[0], outgoing["id"])
    with pytest.raises(store.StateConflict, match="original claimed message"):
        send(target, reader, incoming, client_id="second-reply", reply_to=sent["id"])


def test_revocation_after_lookup_holds_original_without_reusing_it(teams, monkeypatch):
    source, target = teams
    sender, reader = (connect(team) for team in teams)
    grant = pair(source, target)
    monkeypatch.setattr(mail, "DEPLOYMENT_PAYLOAD_LIMIT", len("review ready"))
    sent = send(source, sender, grant)
    found = peer_mail._lookup

    def revoke(repo, root, field, reference):
        link = found(repo, root, field, reference)
        peer_links.remove(repo, link)
        return link

    with monkeypatch.context() as guard:
        guard.setattr(peer_mail, "_lookup", revoke)
        with pytest.raises(store.StateConflict, match="No current peer grant"):
            receive(target, reader, "pickup", sent["id"])
    assert peer_mail.inbox(target[0], reader) == [{**sent, "status": "held"}]
    fresh = pair(source, target)
    with pytest.raises(store.StateConflict, match="already binds a different request"):
        send(source, sender, fresh)
    with pytest.raises(store.StateConflict, match="No current peer grant"):
        receive(target, reader, "pickup", sent["id"])
    new_message = send(source, sender, fresh, client_id="after-regrant")
    assert new_message["id"] != sent["id"]
    assert receive(target, reader, "pickup", new_message["id"])["body"] == "review ready"
    assert peer_mail.inbox(target[0], reader)[-1] == {**sent, "status": "held"}
    _, state = peer_links._source(source[0])
    with peer_links._links(state) as db:
        assert (
            db.execute(
                "SELECT body FROM peer_messages WHERE id=?", (sent["id"].removeprefix("peer:"),)
            ).fetchone()[0]
            is None
        )


def test_simultaneous_publish_and_pickup_deduplicate(teams):
    source, target = teams
    sender, reader = (connect(team) for team in teams)
    link = pair(source, target)

    def race(operation):
        barrier = Barrier(3)

        def race_once(_):
            barrier.wait(5)
            return operation()

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(race_once, range(3), timeout=15))
        assert results == [results[0]] * 3
        return results[0]

    record = race(lambda: send(source, sender, link))
    assert peer_mail.inbox(target[0], reader) == [record]
    result = race(lambda: receive(target, reader, "pickup", record["id"]))
    assert result["body"] == "review ready"


def test_opposite_links_deliver_concurrently_with_distinct_senders(teams):
    first, second = teams
    a, b = (connect(team) for team in teams)
    ab, ba = pair(first, second), pair(second, first)
    barrier = Barrier(2)

    def publish(team, actor, link, body):
        barrier.wait(5)
        return send(team, actor, link, body=body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        forward = pool.submit(publish, first, a, ab, "from first")
        reverse = pool.submit(publish, second, b, ba, "from second")
        going, returning = forward.result(timeout=10), reverse.result(timeout=10)
    assert going["id"] != returning["id"]
    assert peer_mail.inbox(first[0], a) == [returning]
    assert peer_mail.inbox(second[0], b) == [going]


def test_per_sender_payload_budget_recovers_on_terminal_acknowledgment(teams, monkeypatch):
    source, target = teams
    sender, reader = (connect(team) for team in teams)
    link = pair(source, target)
    monkeypatch.setattr(mail, "PAYLOAD_LIMIT", 8)
    monkeypatch.setattr(mail, "DEPLOYMENT_PAYLOAD_LIMIT", 10)
    with pytest.raises(ValueError, match="payload limit"):
        send(source, sender, link, body="é" * 5)
    sent = send(source, sender, link, body="é" * 4)
    with pytest.raises(store.StateConflict, match="retained peer payload budget"):
        send(source, sender, link, client_id="over-budget", body="abc")
    reverse = pair(target, source)
    assert send(target, reader, reverse, body="12345678")["status"] == "pending"
    claim = receive(target, reader, "pickup", sent["id"])
    receive(target, reader, "ack", claim["claim_id"], disposition="held")
    with pytest.raises(store.StateConflict, match="no longer open"):
        receive(target, reader, "read", claim["claim_id"])
    assert send(source, sender, link, body="é" * 4) == {**sent, "status": "held"}
    assert send(source, sender, link, client_id="over-budget", body="abc")["status"] == "pending"


def test_pickup_rolls_back_claim_when_body_does_not_match_digest(teams):
    source, target = teams
    sender, reader = (connect(team) for team in teams)
    sent = send(source, sender, pair(source, target))
    _, state = peer_links._source(source[0])
    with peer_links._links(state, write=True) as db:
        db.execute(
            "UPDATE peer_messages SET body='changed' WHERE id=?",
            (sent["id"].removeprefix("peer:"),),
        )
    with pytest.raises(store.StateConflict, match="recorded payload"):
        receive(target, reader, "pickup", sent["id"])
    assert peer_mail.inbox(target[0], reader) == [sent]
