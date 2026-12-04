import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from os import environ
from pathlib import Path
from subprocess import DEVNULL, PIPE, run
from sys import executable
from threading import Barrier

import pytest

from . import live_peer


def create_mailbox(tmp_path, intent):
    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    path = directory / "peer.sqlite"
    live_peer.initialize(path, intent, "root-engine", "root-review")
    return path


@pytest.fixture
def mailbox(tmp_path):
    return create_mailbox(tmp_path, "test-intent")


def as_seat(monkeypatch, mailbox, seat, step, **kwargs):
    monkeypatch.setenv("CODEX_THREAD_ID", f"root-{seat}")
    return live_peer.operate(mailbox, seat, step, **kwargs)


def join_both(monkeypatch, mailbox):
    for seat in ("engine", "review"):
        as_seat(monkeypatch, mailbox, seat, "join", turn_hint=f"turn-{seat}")


def test_single_correlated_dialogue(mailbox, monkeypatch):
    as_seat(monkeypatch, mailbox, "engine", "join", turn_hint="turn-engine")
    assert as_seat(monkeypatch, mailbox, "engine", "publish")["state"] == "pending"
    with pytest.raises(live_peer.FixtureError, match="must publish"):
        as_seat(monkeypatch, mailbox, "engine", "progress")
    as_seat(monkeypatch, mailbox, "review", "join", turn_hint="turn-review")
    assert as_seat(monkeypatch, mailbox, "review", "claim")["state"] == "pending"
    with pytest.raises(live_peer.FixtureError, match="must claim"):
        as_seat(monkeypatch, mailbox, "review", "reply", choice="blue")

    sent = as_seat(monkeypatch, mailbox, "engine", "publish", turn_hint="turn-engine")["event"]
    progress = as_seat(monkeypatch, mailbox, "engine", "progress")["event"]
    assert progress["progress_sum"] == 28
    assert as_seat(monkeypatch, mailbox, "engine", "consume")["state"] == "pending"
    claim = as_seat(monkeypatch, mailbox, "review", "claim", turn_hint="turn-review")
    assert claim["request"] == live_peer.REQUEST
    duplicate = as_seat(monkeypatch, mailbox, "review", "claim")
    assert duplicate == {"state": "already-recorded", "step_id": claim["event"]["step_id"]}
    reply = as_seat(monkeypatch, mailbox, "review", "reply", choice="green")
    with pytest.raises(live_peer.FixtureError, match="different reply"):
        as_seat(monkeypatch, mailbox, "review", "reply", choice="blue")
    received = as_seat(monkeypatch, mailbox, "engine", "consume")["event"]
    assert as_seat(monkeypatch, mailbox, "engine", "consume")["state"] == "already-recorded"

    assert claim["event"]["message_id"] == sent["message_id"]
    assert reply["decision_event"]["message_id"] == sent["message_id"]
    assert received["request_id"] == reply["event"]["request_id"] == sent["message_id"]
    assert received["message_id"] == reply["event"]["message_id"] != sent["message_id"]
    assert received["choice"] == "green"
    trace = live_peer.inspect(mailbox)
    assert trace["scope"] == "cooperative-synthetic-mailbox"
    assert trace["bindings"] == {"engine": "root-engine", "review": "root-review"}
    steps = trace["events"]
    assert [entry["step"] for entry in steps] == [
        "join",
        "join",
        "publish",
        "progress",
        "claim",
        "decision",
        "reply",
        "consume",
    ]
    assert [entry["seq"] for entry in steps] == list(range(1, 9))
    assert len({entry["step_id"] for entry in steps}) == 8
    assert all(entry["wall_ns"] > 0 for entry in steps)
    assert [entry["monotonic_ns"] for entry in steps] == sorted(
        entry["monotonic_ns"] for entry in steps
    )


def test_wrong_or_missing_context_cannot_act(mailbox, monkeypatch):
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    with pytest.raises(live_peer.FixtureError, match="CODEX_THREAD_ID"):
        live_peer.operate(mailbox, "engine", "join")
    monkeypatch.setenv("CODEX_THREAD_ID", "root-review")
    with pytest.raises(live_peer.FixtureError, match="CODEX_THREAD_ID"):
        live_peer.operate(mailbox, "engine", "join", turn_hint="turn-engine")
    with pytest.raises(live_peer.FixtureError, match="cannot perform"):
        live_peer.operate(mailbox, "review", "publish")
    assert live_peer.inspect(mailbox)["events"] == []


def test_conflicting_supplied_turn_hint_makes_no_change(mailbox, monkeypatch):
    join_both(monkeypatch, mailbox)
    with pytest.raises(live_peer.FixtureError, match="differs from the seat's prior hint"):
        as_seat(monkeypatch, mailbox, "engine", "publish", turn_hint="a-later-turn")
    assert [entry["step"] for entry in live_peer.inspect(mailbox)["events"]] == ["join", "join"]


def test_racing_claims_have_only_one_payload_and_one_effect(mailbox, monkeypatch):
    join_both(monkeypatch, mailbox)
    as_seat(monkeypatch, mailbox, "engine", "publish")
    monkeypatch.setenv("CODEX_THREAD_ID", "root-review")
    barrier = Barrier(2)

    def claim():
        barrier.wait(timeout=2)
        return live_peer.operate(mailbox, "review", "claim", wait=1)

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(claim)
        second = workers.submit(claim)
        results = [first.result(timeout=3), second.result(timeout=3)]
    assert sorted(result["state"] for result in results) == ["already-recorded", "recorded"]
    assert sum("request" in result for result in results) == 1
    assert sum(event["step"] == "claim" for event in live_peer.inspect(mailbox)["events"]) == 1


def test_poll_deadline_and_lock_contention_are_bounded(mailbox, monkeypatch):
    join_both(monkeypatch, mailbox)
    monkeypatch.setenv("CODEX_THREAD_ID", "root-review")
    current = 0.0

    def advance(delay):
        nonlocal current
        current += delay

    monkeypatch.setattr(live_peer, "monotonic", lambda: current)
    monkeypatch.setattr(live_peer, "sleep", advance)
    assert live_peer.operate(mailbox, "review", "claim", wait=5)["state"] == "pending"
    assert current == pytest.approx(5)
    with sqlite3.connect(mailbox) as blocker:
        blocker.execute("BEGIN IMMEDIATE")
        assert live_peer.operate(mailbox, "review", "claim", wait=2) == {
            "state": "pending",
            "reason": "fixture database busy",
        }
    assert current == pytest.approx(7)
    assert [entry["step"] for entry in live_peer.inspect(mailbox)["events"]] == ["join", "join"]


@pytest.mark.parametrize("wait", [-1, 5.01, float("nan"), float("inf")])
def test_rejects_unbounded_poll_wait(mailbox, wait):
    with pytest.raises(live_peer.FixtureError, match="0 to 5 seconds"):
        live_peer.operate(mailbox, "review", "claim", wait=wait)


def test_protects_existing_and_public_fixtures(mailbox):
    assert mailbox.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        live_peer.initialize(mailbox, "replacement", "root-engine", "root-review")
    assert live_peer.inspect(mailbox)["intent_id"] == "test-intent"
    mailbox.chmod(0o644)
    with pytest.raises(live_peer.FixtureError, match="owner-only"):
        live_peer.inspect(mailbox)


def test_cli_applies_context_check(mailbox, monkeypatch):
    module = Path(__file__).with_name("live_peer.py")
    command = [executable, module, "--db", mailbox, "join", "--seat", "engine"]
    monkeypatch.setenv("CODEX_THREAD_ID", "root-review")
    rejected = run(command, capture_output=True, text=True, check=False)
    assert rejected.returncode == 2
    assert json.loads(rejected.stdout)["state"] == "error"
    monkeypatch.setenv("CODEX_THREAD_ID", "root-engine")
    accepted = run(command, capture_output=True, text=True, check=True)
    assert json.loads(accepted.stdout)["event"]["seat"] == "engine"


def run_peer_process(mailbox, seat, step, *options, drop_receipt=False, check=True):
    driver = Path(__file__).with_name("live_peer.py")
    return run(
        [executable, driver, "--db", mailbox, step, "--seat", seat, *options],
        env={**environ, "CODEX_THREAD_ID": f"root-{seat}"},
        stdout=DEVNULL if drop_receipt else PIPE,
        stderr=PIPE,
        text=True,
        timeout=8,
        check=check,
    )


def test_review_process_can_leave_before_claim_and_cannot_reclaim_after_commit(mailbox):
    run_peer_process(mailbox, "engine", "join", "--turn-id", "turn-engine")
    run_peer_process(mailbox, "review", "join", "--turn-id", "turn-review")
    parked = run_peer_process(mailbox, "review", "claim", "--turn-id", "turn-review")
    assert json.loads(parked.stdout)["state"] == "pending"
    assert [event["step"] for event in live_peer.inspect(mailbox)["events"]] == ["join", "join"]

    run_peer_process(mailbox, "engine", "publish", "--turn-id", "turn-engine")
    with ThreadPoolExecutor(max_workers=2) as workers:
        claims = [
            workers.submit(
                run_peer_process,
                mailbox,
                "review",
                "claim",
                "--turn-id",
                "turn-review",
                "--wait",
                "1",
            )
            for _ in range(2)
        ]
        responses = [json.loads(claim.result().stdout) for claim in claims]
    observed = next(response for response in responses if response["state"] == "recorded")
    retry = next(response for response in responses if response["state"] == "already-recorded")
    assert observed["request"] == live_peer.REQUEST
    assert retry == {"state": "already-recorded", "step_id": observed["event"]["step_id"]}

    other_turn = run_peer_process(
        mailbox, "review", "claim", "--turn-id", "turn-review-changed", check=False
    )
    assert other_turn.returncode == 2
    assert json.loads(other_turn.stdout)["state"] == "error"
    ledger = live_peer.inspect(mailbox)["events"]
    assert [event for event in ledger if event["step"] == "claim"] == [observed["event"]]


@pytest.mark.parametrize("lost_step", ["publish", "claim", "reply", "consume"])
def test_commit_with_lost_output_can_be_reconciled_by_step_id_in_a_separate_intent(
    tmp_path, lost_step
):
    intent = f"lost-{lost_step}"
    mailbox = create_mailbox(tmp_path, intent)
    dialogue = [
        ("engine", "join", ()),
        ("review", "join", ()),
        ("engine", "publish", ()),
        ("engine", "progress", ()),
        ("review", "claim", ()),
        ("review", "reply", ("--choice", "green")),
        ("engine", "consume", ()),
    ]
    for seat, step, options in dialogue:
        options += ("--turn-id", f"turn-{seat}")
        if step == lost_step:
            lost = run_peer_process(mailbox, seat, step, *options, drop_receipt=True)
            assert lost.stdout is None
            before = live_peer.inspect(mailbox)["events"]
            replay = run_peer_process(mailbox, seat, step, *options)
            assert json.loads(replay.stdout) == {
                "state": "already-recorded",
                "step_id": f"{intent}:{seat}:{step}",
            }
            assert live_peer.inspect(mailbox)["events"] == before
        else:
            completed = run_peer_process(mailbox, seat, step, *options)
            assert json.loads(completed.stdout)["state"] == "recorded"

    result = live_peer.inspect(mailbox)
    assert result["intent_id"] == intent
    events = result["events"]
    assert [event["step"] for event in events] == [
        "join",
        "join",
        "publish",
        "progress",
        "claim",
        "decision",
        "reply",
        "consume",
    ]
    assert events[-2]["message_id"] == events[-1]["message_id"] == f"{intent}:reply"
    assert events[-2]["request_id"] == events[-1]["request_id"] == f"{intent}:request"
