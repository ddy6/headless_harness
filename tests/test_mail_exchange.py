import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest

from harness import cli, dispatch, graph, mail, managed, managed_delegation, store, waits
from harness.config import compile_config, preset_files
from harness.discovery import Deployment
from harness.managed_policy import RootPermissions

DEPLOYMENT_ID = "mail-exchange-fixture"


@dataclass(frozen=True)
class Team:
    directory: Path
    engine: mail.Root
    review: mail.Root

    def connect(self, *, readonly=False):
        return store.connect(self.directory, DEPLOYMENT_ID, readonly=readonly)


def bind(db, alias, spec, directory):
    reservation = store.reserve_launch(
        db,
        alias,
        expected_epoch=0,
        config_digest="fixture-spec",
        role_revision=spec["role_revision"],
        worktree=str(directory),
        spec=spec,
    )
    return commit_binding(db, reservation, alias)


def commit_binding(db, reservation, alias):
    epoch = reservation["epoch"]
    thread = f"fixture-{alias}-{epoch}"
    store.launch_attempt(db, reservation)
    store.commit_binding(
        db,
        reservation,
        parent=thread,
        endpoint=f"fixture-endpoint-{alias}",
        policy={"source": "synthetic-fixture"},
        children=[],
    )
    return mail.Root(reservation["lineage"], epoch, thread)


def advance_fixture_epoch(db, root, alias):
    """Stage the successor rows with SQLite because refresh belongs to S06."""
    epoch = root.epoch + 1
    reservation = {
        "intent": store.new_id(),
        "lineage": root.lineage,
        "epoch": epoch,
        "nonce": f"fixture-{alias}-successor",
    }
    with store.transaction(db):
        previous = db.execute(
            "SELECT id FROM launch_intents WHERE lineage=? AND epoch=?", (root.lineage, root.epoch)
        ).fetchone()
        db.execute(
            "UPDATE generations SET phase='superseded' WHERE lineage=? AND epoch=?",
            (root.lineage, root.epoch),
        )
        db.execute(
            """INSERT INTO generations(lineage,epoch,phase,config_digest,role_revision,worktree)
                    SELECT lineage,?,'reserved',config_digest,role_revision,worktree FROM generations
                    WHERE lineage=? AND epoch=?""",
            (epoch, root.lineage, root.epoch),
        )
        db.execute("UPDATE lineages SET epoch=? WHERE id=?", (epoch, root.lineage))
        db.execute(
            "INSERT INTO launch_intents VALUES(?,?,?,?, 'reserved')",
            (reservation["intent"], root.lineage, epoch, store.fingerprint(reservation["nonce"])),
        )
        db.execute(
            "INSERT INTO launch_specs SELECT ?,spec,cli_version FROM launch_specs WHERE intent=?",
            (reservation["intent"], previous["id"]),
        )
    return commit_binding(db, reservation, alias)


@pytest.fixture
def team(tmp_path):
    directory = tmp_path / "deployment"
    directory.mkdir(mode=0o700)
    store.initialize(directory, DEPLOYMENT_ID)
    manifest = compile_config(preset_files("small-team"))
    with store.connect(directory, DEPLOYMENT_ID) as db:
        engine = bind(db, "engine", manifest["roots"]["engine"], tmp_path)
        review = bind(db, "review", manifest["roots"]["review"], tmp_path)
        mail.approve_roles(db, manifest["routes"]["by_role"])
    return Team(directory, engine, review)


def request(db, team, *, message_id="request-1", body=None, expires=None):
    return mail.publish(
        db,
        team.directory,
        team.engine,
        to="review",
        kind="decision",
        body={"options": ["blue", "green"]} if body is None else body,
        message_id=message_id,
        expires=expires,
    )


def publish_reply(db, team, root, request_id):
    return mail.publish(
        db,
        team.directory,
        root,
        to="engine",
        kind="decision-reply",
        body={"decision": "green"},
        message_id=f"reply-{request_id}",
        reply_to=request_id,
    )


def test_managed_root_uses_bound_turn_and_can_recover_its_claim(team):
    deployment = Deployment(DEPLOYMENT_ID, team.directory)
    mailbox = managed.ManagedMailbox(deployment, {}, "review", team.directory, {}, "fixture")
    mailbox.thread = team.review.thread
    mailbox.root = team.review
    mailbox.transport = SimpleNamespace(admitted_turn=lambda thread, turn: turn == "original")
    with team.connect() as db:
        envelope = request(db, team)
    params = {
        "threadId": team.review.thread,
        "turnId": "original",
        "tool": managed.TOOL,
        "arguments": {"action": "claim", "id": envelope["id"]},
    }
    assert not mailbox.tool({**params, "threadId": team.engine.thread})["success"]
    assert not mailbox.tool({**params, "turnId": "new"})["success"]
    first = mailbox.tool(params)
    assert first["success"] and mailbox.tool(params) == first
    token = json.loads(first["contentItems"][0]["text"])["claim_id"]
    assert mailbox.operate(team.review, {"action": "read", "claim_id": token})["body"] == {
        "options": ["blue", "green"]
    }
    assert mailbox.operate(team.review, {"action": "ack", "claim_id": token}) is True
    assert not mailbox.tool(params)["success"]


def test_managed_settings_observation_preserves_binding_and_claim(team):
    deployment = Deployment(DEPLOYMENT_ID, team.directory)
    endpoint = "managed-mail:fixture"
    initial = ("gpt-6.2-astra", "high")
    current = ("gpt-6.2-sol", "xhigh")
    mailbox = managed.ManagedMailbox(
        deployment, {}, "review", team.directory, {}, endpoint, start_settings=initial
    )
    mailbox.thread = team.review.thread
    mailbox.root = team.review
    verified = current
    mailbox.transport = SimpleNamespace(root_settings=lambda thread: verified)
    event = {"method": "thread/settings/updated", "params": {"threadId": team.review.thread}}

    with team.connect() as db:
        db.execute(
            "UPDATE generations SET endpoint=?,policy=? WHERE lineage=? AND epoch=?",
            (
                endpoint,
                store.encoded({"profile": ":read-only"}),
                team.review.lineage,
                team.review.epoch,
            ),
        )
        envelope = request(db, team)
        claim = mail.claim(db, team.review, envelope["id"])
        original_claim = tuple(
            db.execute("SELECT * FROM claims WHERE id=?", (claim["claim"],)).fetchone()
        )
        seats = store.seats(db)
    assert (
        managed._resume_settings(
            deployment, team.review, initial, binding={"profile": ":read-only"}
        )
        == initial
    )

    mailbox.event({**event, "params": {"threadId": team.engine.thread}})
    verified = (current[0], None)
    mailbox.event(event)
    with team.connect() as db:
        assert not db.execute("SELECT 1 FROM observed_settings").fetchone()

    verified = current
    mailbox.event(event)
    mailbox.event(event)
    assert (
        managed._resume_settings(
            deployment, team.review, initial, binding={"profile": ":read-only"}
        )
        == current
    )
    with team.connect() as db:
        assert store.seats(db) == seats
        assert tuple(
            db.execute("SELECT * FROM claims WHERE id=?", (claim["claim"],)).fetchone()
        ) == (original_claim)
        assert (
            db.execute("SELECT count(*) FROM events WHERE kind='model-observed'").fetchone()[0] == 1
        )
        db.execute(
            "UPDATE generations SET endpoint=? WHERE lineage=?",
            (managed.DISCONNECTED, team.review.lineage),
        )

    verified = initial
    mailbox.event(event)
    assert (
        managed._resume_settings(
            deployment, team.review, initial, binding={"profile": ":read-only"}
        )
        == current
    )
    with team.connect() as db:
        successor = advance_fixture_epoch(db, team.review, "review")
        db.execute(
            "UPDATE generations SET endpoint=?,policy=? WHERE lineage=? AND epoch=?",
            (
                endpoint,
                store.encoded({"profile": ":read-only"}),
                successor.lineage,
                successor.epoch,
            ),
        )
    with pytest.raises(store.StateConflict, match="no current managed generation"):
        managed._resume_settings(
            deployment, team.review, initial, binding={"profile": ":read-only"}
        )
    with pytest.raises(store.StateConflict, match="permission profile"):
        managed._resume_settings(deployment, successor, initial, binding={"profile": "another"})
    assert (
        managed._resume_settings(deployment, successor, initial, binding={"profile": ":read-only"})
        == initial
    )
    mailbox.event(event)
    with team.connect() as db:
        assert [
            tuple(row) for row in db.execute("SELECT epoch,model,effort FROM observed_settings")
        ] == [(team.review.epoch, *current)]


def test_root_pickup_recovers_one_claim_and_defers_ack(team):
    mailbox = managed.ManagedMailbox(
        Deployment(DEPLOYMENT_ID, team.directory), {}, "review", team.directory, {}, "fixture"
    )
    with team.connect() as db:
        message = request(db, team)
    args = {"action": "pickup", "id": message["id"]}
    with pytest.raises(store.StateConflict, match="Another lineage"):
        mailbox.operate(team.engine, args)
    received = mailbox.operate(team.review, args)
    assert received["body"] == {"options": ["blue", "green"]}
    assert received["id"] == message["id"]
    assert mailbox.operate(team.review, args) == received
    with team.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 1
        assert mail.inbox(db, "review")[0]["status"] == "claimed"
    assert mailbox.operate(team.review, {"action": "ack", "claim_id": received["claim_id"]})
    with pytest.raises(store.StateConflict):
        mailbox.operate(team.review, args)


def test_workspace_resume_checks_control_paths_before_reopening(team):
    deployment = Deployment(DEPLOYMENT_ID, team.directory)
    owner = {"lineage": team.review.lineage, "epoch": team.review.epoch}
    spec = {"managed_workspace_write": True}
    pinned = RootPermissions.for_generation(
        team.directory, owner, spec, control_dirs=[team.directory / "local-runtime"]
    )
    current = RootPermissions.for_generation(team.directory, owner, spec)
    assert pinned.name == current.name
    with team.connect() as db:
        db.execute(
            "UPDATE generations SET policy=?,endpoint=? WHERE lineage=? AND epoch=?",
            (
                store.encoded(pinned.binding()),
                "managed-mail:disconnected",
                team.review.lineage,
                team.review.epoch,
            ),
        )
    defaults = ("fixture-model", "medium")
    assert (
        managed._resume_settings(deployment, team.review, defaults, binding=pinned.binding())
        == defaults
    )
    with pytest.raises(store.StateConflict, match="permission profile"):
        managed._resume_settings(deployment, team.review, defaults, binding=current.binding())


def test_delegated_checkpoint_pins_original_child_claim_and_refuses_wrong_actors(team, monkeypatch):
    root = team.review
    with team.connect() as db, store.transaction(db):
        spec = json.loads(mail._actor(db, root)["spec"])
        spec["instruction_digests"] = {slot["role"]: "d" * 64 for slot in spec["slots"].values()}
        spec["managed_mail_handlers"] = managed_delegation.profile_names(spec)
        db.execute(
            "UPDATE launch_specs SET spec=? WHERE intent IN (SELECT id FROM launch_intents WHERE lineage=?)",
            (store.encoded(spec), root.lineage),
        )
    box = managed.ManagedMailbox(
        Deployment(DEPLOYMENT_ID, team.directory), {}, "review", team.directory, spec, "fixture"
    )
    box.root = root
    monkeypatch.setattr(managed, "time", SimpleNamespace(monotonic=lambda: 130.0))
    box.turn_started = 10.0
    slot = spec["slots"]["reviewer"]
    participant = {
        "child": "native-reviewer",
        "parent": root.thread,
        "task_path": "/root/reviewer",
        "profile": spec["managed_mail_handlers"]["reviewer"],
        "model": slot["model"],
        "effort": slot["effort"],
        "permission_profile": ":read-only",
        "approval_policy": "on-request",
        "spawn_turn": "initial-parent",
        "spawn_item": "original-spawn",
        "boot_turn": "child-ready",
    }
    box.transport = SimpleNamespace(ready_participants=lambda: [participant])
    with team.connect() as db:
        request(db, team)
    args = {"action": "checkpoint"}
    first = box.operate(root, args)
    assert first["status"] == "claimed" and first["slot"] == "reviewer"
    token = first["claims"][0]["claim"]
    repeated = box.operate(root, args)
    assert repeated["status"] == "already-claimed" and repeated["claims"] == first["claims"]
    box.previous = root

    def fresh_connection(*, prior):
        assert prior == [participant | {"slot": "reviewer"}]
        return [participant]

    box.transport = SimpleNamespace(ready_participants=fresh_connection)
    assert box.operate(root, args) == repeated
    box.transport = SimpleNamespace(ready_participants=lambda *, prior: [])
    assert box.operate(root, args) == {"status": "held", "slot": None, "claims": []}
    box.previous = None
    box.transport = SimpleNamespace(ready_participants=lambda: [participant])
    with pytest.raises(store.StateConflict):
        box.operate(root, {"action": "read", "claim_id": token})

    def child(action, source=participant, **fields):
        return box.child_tool(
            {
                "tool": "harness_mail",
                "threadId": source["child"],
                "arguments": {"action": action, **fields},
            },
            source,
        )

    assert not child("send", to="engine", id="child-send", body="wrong")["success"]
    assert not child("read", participant | {"child": "different-child"}, claim_id=token)["success"]
    assert not child("read", participant | {"profile": "default"}, claim_id=token)["success"]
    assert child("read", claim_id=token)["success"]
    helper = participant["child"]
    job = waits.OwnedResult(root.thread, "session", "fixture-job", "running")
    with team.connect() as db:
        with store.transaction(db):
            db.execute("INSERT INTO child_duties VALUES(?,?)", (helper, "wait-owner"))
        cycle = waits.prepare(
            db, root, helper, job, clock="fixture", boot="fixture", deadline=100, expires=200
        )["id"]
    assert box.operate(root, args)["status"] == "held"
    assert not child("read", claim_id=token)["success"]
    assert not child("ack", claim_id=token)["success"]
    with team.connect() as db:
        waits.record_turn(db, root, cycle, "manual")
        waits.inspected(db, root, cycle, job, turn="manual", first_action=True)
    with team.connect() as db, store.transaction(db):
        db.execute("DELETE FROM child_duties WHERE child=?", (participant["child"],))
    assert not child("ack", claim_id=token)["success"]
    with team.connect() as db, store.transaction(db):
        db.execute("INSERT INTO child_duties VALUES(?,?)", (participant["child"], "peer-mail"))
    assert child("ack", claim_id=token)["success"]
    assert child("ack", claim_id=token)["success"]
    assert not child("read", claim_id=token)["success"]
    assert box.operate(root, args)["status"] == "not-due"


def test_managed_datagram_only_delivers_authorized_pending_mail_once(team, monkeypatch):
    deployment = Deployment(DEPLOYMENT_ID, team.directory)
    mailbox = managed.ManagedMailbox(deployment, {}, "review", team.directory, {}, "fixture")
    mailbox.root = team.review
    mailbox.active_turn = "peer-working"
    submissions = []

    def request_notice(method, params):
        submissions.append((method, params))
        return {"turnId": params["expectedTurnId"]}

    monkeypatch.setattr(mailbox, "request_notice", request_notice)
    mailbox.receive("nonexistent")
    with team.connect() as db:
        message = request(db, team)
    mailbox.receive(message["id"])
    mailbox.receive(message["id"])
    assert not submissions
    mailbox.active_turn = None

    def idle(method, params):
        submissions.append((method, params))
        return {"turn": {"id": "one"}}

    monkeypatch.setattr(mailbox, "request_notice", idle)
    mailbox.receive(message["id"])
    mailbox.receive(message["id"])
    assert len(submissions) == 1 and submissions[0][0] == "turn/start"
    with team.connect() as db:
        assert mail.inbox(db, "review")[0]["status"] == "pending"


def test_correlated_exchange_preserves_immutable_ids_and_deduplicates_replays(team):
    with team.connect() as db:
        assert [row["alias"] for row in mail.peers(db, "engine")] == ["review"]
        outgoing = request(db, team)
        assert (
            outgoing["recipient"] == team.review.lineage
            and outgoing["recipient_epoch"] == team.review.epoch
        )
        assert request(db, team) == outgoing
        with pytest.raises(store.StateConflict, match="different request"):
            request(db, team, body={"different": "payload"})
        with pytest.raises(store.StateConflict, match="claim before reply"):
            publish_reply(db, team, team.review, outgoing["id"])

    with team.connect() as db:
        incoming = mail.claim(db, team.review, outgoing["id"])
        assert incoming["owner"] == team.review.thread
        assert mail.claim(db, team.review, outgoing["id"]) is None
        assert mail.read_claim(
            db, team.directory, team.review, incoming["owner"], incoming["claim"]
        ) == {"options": ["blue", "green"]}
        assert mail.acknowledge(db, team.review, incoming["owner"], incoming["claim"])
        requester = advance_fixture_epoch(db, team.engine, "engine")
        reply = publish_reply(db, team, team.review, outgoing["id"])
        assert reply["reply_to"] == outgoing["id"]
        assert reply["recipient"] == outgoing["sender"] == requester.lineage
        assert reply["recipient_epoch"] == requester.epoch
        assert publish_reply(db, team, team.review, outgoing["id"]) == reply

    with team.connect() as db:
        incoming_reply = mail.claim(db, requester, reply["id"])
        assert mail.read_claim(
            db, team.directory, requester, incoming_reply["owner"], incoming_reply["claim"]
        ) == {"decision": "green"}
        assert mail.acknowledge(db, requester, incoming_reply["owner"], incoming_reply["claim"])
        assert mail.claim(db, requester, reply["id"]) is None
        assert db.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 2
        assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 2


def test_distinct_connections_racing_claim_persist_only_one_owner(team):
    with team.connect() as db:
        envelope = request(db, team)
    barrier = Barrier(2)

    def compete():
        barrier.wait(timeout=3)
        with team.connect() as db:
            return mail.claim(db, team.review, envelope["id"])

    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(compete) for _ in range(2)]
        outcomes = [future.result(timeout=7) for future in futures]
    assert outcomes.count(None) == 1
    winner = next(outcome for outcome in outcomes if outcome is not None)
    with team.connect(readonly=True) as db:
        receipt = db.execute(
            "SELECT id,owner FROM claims WHERE message=?", (envelope["id"],)
        ).fetchone()
        assert dict(receipt) == {"id": winner["claim"], "owner": team.review.thread}


@pytest.mark.parametrize("notice_before_refresh", [False, True])
def test_pending_mail_crosses_recipient_epoch_but_notice_attempts_stay_pinned(
    team, notice_before_refresh
):
    attempts = []

    def send(reservation):
        attempts.append(reservation)
        return dispatch.NoticeReceipt(dispatch.NoticeOutcome.DELIVERED, "fixture-receipt")

    with team.connect() as db:
        envelope = request(db, team)
    old_endpoint = dispatch.NoticeEndpoint(
        team.review.thread, team.review.epoch, dispatch.EndpointState.IDLE
    )
    if notice_before_refresh:
        assert (
            mail.attempt_notice(
                team.connect, team.engine, envelope["id"], old_endpoint, sender=send
            ).outcome
            is dispatch.NoticeOutcome.DELIVERED
        )
    with team.connect() as db:
        successor = advance_fixture_epoch(db, team.review, "review")
    assert (
        mail.attempt_notice(
            team.connect, team.engine, envelope["id"], old_endpoint, sender=send
        ).outcome
        is dispatch.NoticeOutcome.NOT_RESERVED
    )
    if notice_before_refresh:
        new_endpoint = dispatch.NoticeEndpoint(
            successor.thread, successor.epoch, dispatch.EndpointState.IDLE
        )
        assert (
            mail.attempt_notice(
                team.connect, team.engine, envelope["id"], new_endpoint, sender=send
            ).outcome
            is dispatch.NoticeOutcome.NOT_RESERVED
        )
    with team.connect() as db:
        with pytest.raises(store.StateConflict, match="owns this binding"):
            mail.claim(db, team.review, envelope["id"])
        assert mail.claim(db, successor, envelope["id"])["owner"] == successor.thread
        assert mail.inbox(db, "review")[0]["recipient_epoch"] == team.review.epoch
        records = db.execute("SELECT parent,epoch FROM delivery_attempts").fetchall()
        assert [tuple(row) for row in records] == (
            [(team.review.thread, team.review.epoch)] if notice_before_refresh else []
        )
    assert len(attempts) == int(notice_before_refresh)


def test_sender_epoch_change_holds_existing_claim_actions(team):
    with team.connect() as db:
        envelope = request(db, team)
        claim = mail.claim(db, team.review, envelope["id"])
        advance_fixture_epoch(db, team.engine, "engine")

    with team.connect() as db:
        for action in (
            lambda: mail.read_claim(
                db, team.directory, team.review, claim["owner"], claim["claim"]
            ),
            lambda: mail.acknowledge(db, team.review, claim["owner"], claim["claim"]),
        ):
            try:
                outcome = action()
            except store.StateConflict:
                pass
            else:
                assert outcome is None or outcome is False
        assert mail.inbox(db, "review")[0]["status"] in {"claimed", "held"}
        assert (
            db.execute("SELECT sender_epoch FROM claims WHERE id=?", (claim["claim"],)).fetchone()[
                0
            ]
            == 1
        )


def test_successor_cannot_reply_against_unresolved_predecessor_claim(team):
    with team.connect() as db:
        envelope = request(db, team)
        claim = mail.claim(db, team.review, envelope["id"])
        successor = advance_fixture_epoch(db, team.review, "review")
        with pytest.raises(store.StateConflict):
            mail.read_claim(db, team.directory, successor, claim["owner"], claim["claim"])
        assert mail.claim(db, successor, envelope["id"]) is None
        with pytest.raises(store.StateConflict):
            publish_reply(db, team, successor, envelope["id"])
        assert mail.inbox(db, "engine") == []


def test_revoked_request_route_holds_reply_even_with_reverse_route_approved(team):
    with team.connect() as db:
        envelope = request(db, team)
        claim = mail.claim(db, team.review, envelope["id"])
        mail.approve_roles(db, {"integrator": ["engineer"]})
        with pytest.raises(store.StateConflict):
            publish_reply(db, team, team.review, envelope["id"])
        assert not mail.acknowledge(db, team.review, claim["owner"], claim["claim"])
        assert mail.inbox(db, "review")[0]["status"] == "held"
        assert mail.inbox(db, "engine") == []


class SimulatedInterruption(BaseException):
    """The process stops between the adapter action and its receipt write."""


def test_interrupted_notice_preserves_unknown_reservation_and_never_sends_again(team):
    calls = []
    endpoint = dispatch.NoticeEndpoint(
        team.review.thread, team.review.epoch, dispatch.EndpointState.IDLE
    )

    def interrupt(attempt):
        calls.append(attempt.attempt_id)
        with team.connect(readonly=True) as observer:
            row = observer.execute(
                "SELECT outcome FROM delivery_attempts WHERE id=?", (attempt.attempt_id,)
            ).fetchone()
            assert row["outcome"] == "unknown"
        raise SimulatedInterruption

    with team.connect() as db:
        envelope = request(db, team)
    with pytest.raises(SimulatedInterruption):
        mail.attempt_notice(team.connect, team.engine, envelope["id"], endpoint, sender=interrupt)
    result = mail.attempt_notice(
        team.connect, team.engine, envelope["id"], endpoint, sender=interrupt
    )
    assert result.outcome is dispatch.NoticeOutcome.NOT_RESERVED
    with team.connect() as db:
        assert dict(db.execute("SELECT id,outcome FROM delivery_attempts").fetchone()) == {
            "id": calls[0],
            "outcome": "unknown",
        }
        assert mail.claim(db, team.review, envelope["id"]) is not None
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("state", "receipt", "expected", "attempts", "message_state"),
    [
        (dispatch.EndpointState.BUSY, None, dispatch.NoticeOutcome.BUSY, 0, "pending"),
        (
            dispatch.EndpointState.DISCONNECTED,
            None,
            dispatch.NoticeOutcome.DISCONNECTED,
            0,
            "pending",
        ),
        (dispatch.EndpointState.DENIED, None, dispatch.NoticeOutcome.DENIED, 0, "held"),
        (
            dispatch.EndpointState.IDLE,
            dispatch.NoticeOutcome.DISCONNECTED,
            dispatch.NoticeOutcome.DISCONNECTED,
            1,
            "pending",
        ),
        (
            dispatch.EndpointState.IDLE,
            dispatch.NoticeOutcome.DENIED,
            dispatch.NoticeOutcome.DENIED,
            1,
            "held",
        ),
        (
            dispatch.EndpointState.IDLE,
            dispatch.NoticeOutcome.AMBIGUOUS,
            dispatch.NoticeOutcome.AMBIGUOUS,
            1,
            "pending",
        ),
    ],
)
def test_transport_outcomes_keep_authorized_inbox_work_and_hold_policy_denials(
    team, state, receipt, expected, attempts, message_state
):
    def send(attempt):
        assert receipt is not None
        return dispatch.NoticeReceipt(receipt, "fixture-transport-receipt")

    with team.connect() as db:
        envelope = request(db, team)
    endpoint = dispatch.NoticeEndpoint(team.review.thread, team.review.epoch, state)
    result = mail.attempt_notice(team.connect, team.engine, envelope["id"], endpoint, sender=send)
    assert result.outcome is expected
    with team.connect() as db:
        rows = db.execute("SELECT outcome FROM delivery_attempts").fetchall()
        assert len(rows) == attempts
        if rows:
            assert rows[0]["outcome"] == expected.value
        assert mail.inbox(db, "review")[0]["status"] == message_state
        claimed = mail.claim(db, team.review, envelope["id"])
        assert (claimed is None) == (message_state == "held")


@pytest.mark.parametrize(
    ("state", "active_turn", "method"),
    [
        (dispatch.EndpointState.BUSY, "active-1", "turn/steer"),
        (dispatch.EndpointState.IDLE, None, "turn/start"),
    ],
)
def test_peer_notice_targets_current_work_and_preserves_default_mail(
    team, state, active_turn, method
):
    with team.connect() as db:
        envelope = request(db, team, body={"private": "fixture-body"})
    sent = []
    endpoint = dispatch.NoticeEndpoint(team.review.thread, team.review.epoch, state, active_turn)

    def rpc(operation, params):
        sent.append((operation, params))
        assert operation == method
        assert params["threadId"] == team.review.thread
        assert params.get("expectedTurnId") == active_turn
        text = params["input"][0]["text"]
        assert envelope["id"] in text and "fixture-body" not in text
        with team.connect(readonly=True) as observer:
            attempt = observer.execute("SELECT id,outcome FROM delivery_attempts").fetchone()
            assert (attempt["id"], attempt["outcome"]) == (params["clientUserMessageId"], "unknown")
        return {"turnId": active_turn} if active_turn else {"turn": {"id": "new-or-active"}}

    def resolve(lineage):
        assert lineage == team.review.lineage
        return dispatch.PeerChannel(endpoint, rpc)

    first = mail.notify_published(team.connect, team.engine, envelope, resolve)
    assert first.outcome is dispatch.NoticeOutcome.DELIVERED
    assert (
        mail.notify_published(team.connect, team.engine, envelope, resolve).outcome
        is dispatch.NoticeOutcome.NOT_RESERVED
    )
    assert len(sent) == 1
    with team.connect() as db:
        assert mail.inbox(db, "review")[0]["status"] == "pending"
        claim = mail.claim(db, team.review, envelope["id"])
        assert mail.read_claim(db, team.directory, team.review, claim["owner"], claim["claim"]) == {
            "private": "fixture-body"
        }


def test_turn_mismatch_falls_back_to_same_message_without_resending(team):
    with team.connect() as db:
        envelope = request(db, team)
    endpoint = dispatch.NoticeEndpoint(
        team.review.thread, team.review.epoch, dispatch.EndpointState.BUSY, "previous"
    )
    methods = []

    def rpc(method, params):
        methods.append(method)
        return {"turnId": "different"}

    def resolve(_):
        return dispatch.PeerChannel(endpoint, rpc)

    assert (
        mail.notify_published(team.connect, team.engine, envelope, resolve).outcome
        is dispatch.NoticeOutcome.AMBIGUOUS
    )
    assert (
        mail.notify_published(team.connect, team.engine, envelope, resolve).outcome
        is dispatch.NoticeOutcome.NOT_RESERVED
    )
    assert methods == ["turn/steer"]
    with team.connect() as db:
        assert mail.claim(db, team.review, envelope["id"]) is not None


def test_cli_commits_before_it_looks_up_the_peer_channel(team, monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "discover", lambda _: SimpleNamespace(worktree=tmp_path))
    monkeypatch.setattr(cli, "deployment_for", lambda _: Deployment(DEPLOYMENT_ID, team.directory))
    path = tmp_path / "request.json"
    path.write_text('{"work": "review"}')
    args = cli.parser().parse_args(
        ["mail", "send", "--id", "stored", "--to", "review", "--kind", "work", "--file", str(path)]
    )

    def offline(lineage):
        assert lineage == team.review.lineage
        with team.connect(readonly=True) as db:
            assert mail.inbox(db, "review")[0]["id"] == "stored"
        raise ConnectionError("fixture peer is offline")

    native = SimpleNamespace(actor=lambda: team.engine, peer_channel=offline)
    result = cli.dispatch(args, native=native)
    assert result["result"]["status"] == "pending"
    assert result["notice"] == "unavailable"
    with team.connect() as db:
        assert mail.claim(db, team.review, "stored") is not None


def test_attachment_digest_is_private_and_checked_on_read(team):
    body = {"private": "x" * mail.INLINE_LIMIT}
    with team.connect() as db:
        envelope = request(db, team, body=body)
        summary = mail.inbox(db, "review")[0]
        assert "inline" not in summary and "private" not in summary
        attachment = team.directory / "attachments" / envelope["digest"]
        original = attachment.read_bytes()
        assert original.decode() == store.encoded(body)
        attachment.write_bytes(original.replace(b"x", b"y", 1))
        with pytest.raises(store.StateConflict, match="digest"):
            mail.claim(db, team.review, envelope["id"], read_from=team.directory)
        assert mail.inbox(db, "review")[0]["status"] == "pending"
        assert db.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 0
        attachment.write_bytes(original)
        claim = mail.claim(db, team.review, envelope["id"])
        assert (
            mail.read_claim(db, team.directory, team.review, claim["owner"], claim["claim"]) == body
        )
        attachment.write_bytes(original.replace(b"x", b"y", 1))
        with pytest.raises(store.StateConflict, match="digest"):
            mail.read_claim(db, team.directory, team.review, claim["owner"], claim["claim"])


@pytest.mark.parametrize("lost", [True, False])
def test_managed_graph_respects_wait_owner_and_dispatches_once(team, monkeypatch, lost):
    from harness.managed_transport import GraphPermissionPending, ManagedTransportError

    plan = {
        "schema": 1,
        "slices": [
            {
                "id": "test",
                "nodes": [
                    {"id": "build", "kind": "work", "seat": "engine", "task": "Run fixture."}
                ],
            }
        ],
    }
    graph.apply(team.directory, plan, expected_revision=None)
    box = managed.ManagedMailbox(
        Deployment(DEPLOYMENT_ID, team.directory),
        {},
        "engine",
        team.directory,
        {"managed_graph": True},
        "fixture",
    )
    box.root, box.thread = team.engine, team.engine.thread
    calls = []
    pending = True

    def start(boundary, params):
        if pending:
            raise GraphPermissionPending()
        calls.append(params["clientUserMessageId"])
        if lost:
            raise ManagedTransportError("fixture lost reply")
        return {"turn": {"id": "work-turn"}}

    box.transport = SimpleNamespace(
        idle_after=lambda thread, boundary: boundary == "original",
        start_graph_turn=start,
        admitted_turn=lambda t, u: u == "work-turn",
    )
    monkeypatch.setattr(waits, "open_for", lambda *args: {"phase": "armed"})
    box.graph.finished_turn({"id": "original", "status": "completed"})
    assert not calls and graph.cursor(team.directory)["current"]["phase"] == "queued"
    monkeypatch.setattr(waits, "open_for", lambda *args: None)
    box.graph.finished_turn({"id": "original", "status": "interrupted"})
    box.receive("@graph")
    assert not calls
    original = graph.cursor(team.directory)["current"]
    box.graph.finished_turn({"id": "original", "status": "completed"})
    held = graph.cursor(team.directory)
    assert held["current"]["occurrence"] == original["occurrence"]
    assert held["current"]["phase"] == "queued" and held["blocked"] is None and not calls
    assert (
        graph.reserve(team.directory, seat="engine", lineage="foreign", epoch=2, boundary="other")
        is None
    )
    pending = False
    box.receive("@graph")
    assert graph.cursor(team.directory)["current"]["occurrence"] == original["occurrence"]
    assert len(calls) == 1
    if lost:
        assert graph.cursor(team.directory)["blocked"] == "delivery-unknown"
        return
    params = {
        "threadId": box.thread,
        "turnId": "work-turn",
        "tool": "harness_graph",
        "arguments": {"token": calls[0], "outcome": "done", "evidence": "passed"},
    }
    assert not box.tool({**params, "threadId": team.review.thread})["success"]
    assert not box.tool({**params, "turnId": "other"})["success"]
    assert box.tool(params)["success"]
    assert not box.tool(params)["success"]
    assert graph.cursor(team.directory)["current"]["phase"] == "awaiting-turn"
    box.graph.finished_turn({"id": "work-turn", "status": "completed"})
    assert graph.cursor(team.directory)["complete"]


def test_logical_resolution_only_before_attempt(team):
    with team.connect() as db:
        for mode in ("seat", "generation"):
            mail.publish(
                db,
                team.directory,
                team.engine,
                to=mode + ":review",
                kind="test",
                message_id=mode,
                body="target",
            )
        successor = advance_fixture_epoch(db, team.review, "review")
        assert mail.claim(db, successor, "generation") is None
        claim = mail.claim(db, successor, "seat")
        assert (
            mail.read_claim(db, team.directory, successor, successor.thread, claim["claim"])
            == "target"
        )
        assert mail.acknowledge(db, successor, successor.thread, claim["claim"])
        publish_reply(db, team, successor, "seat")
        with pytest.raises(store.StateConflict):
            mail.publish(
                db,
                team.directory,
                successor,
                to="engine",
                kind="result",
                body="later",
                reply_to="seat",
            )
