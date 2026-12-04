import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from subprocess import run
from sys import executable
from threading import Barrier

import pytest

from . import live_peer


@pytest.fixture
def mailbox(tmp_path):
    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    path = directory / "peer.sqlite"
    live_peer.initialize(path, "test-intent", "root-engine", "root-review")
    return path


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
