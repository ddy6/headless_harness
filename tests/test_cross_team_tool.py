import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from harness import cli, mail, managed, peer_links, store, waits
from harness.managed_wait import ManagedReturn
from tests.test_peer_links import initialize, pair


def mailbox(endpoint):
    repo, deployment, lineage, thread = endpoint
    address = f"managed-mail:/tmp/harness-mail-{thread}/inbox"
    with store.connect(deployment.directory, deployment.id) as db, store.transaction(db):
        db.execute("UPDATE generations SET endpoint=? WHERE lineage=?", (address, lineage))
    box = managed.ManagedMailbox(deployment, {}, "lead", repo.worktree, {}, address)
    box.root = mail.Root(lineage, 1, thread)
    box.transport = SimpleNamespace(
        admitted_turn=lambda owner, turn: (owner, turn) == (thread, "t")
    )
    return box


def invoke(box, arguments, *, thread=None, turn="t", success=True):
    result = box.tool(
        {
            "tool": "harness_mail",
            "threadId": thread or box.root.thread,
            "turnId": turn,
            "arguments": arguments,
        }
    )
    assert result["success"] is success, result
    body = result["contentItems"][0]["text"]
    return json.loads(body) if success else body


def test_original_managed_tool_roundtrip_across_two_deployments(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    first, second = (initialize(tmp_path / name) for name in ("a", "b"))
    sender, recipient = mailbox(first), mailbox(second)
    to_recipient = pair(first, second)["id"]
    args = {"action": "send", "to": "link:" + to_recipient, "id": "first", "body": "review ready"}

    invoke(sender, args, thread=store.new_id(), success=False)
    invoke(sender, args, turn="ended", success=False)
    child = store.new_id()
    child_result = sender.child_tool(
        {"threadId": child, "tool": managed.TOOL, "arguments": args}, {"child": child}
    )
    assert not child_result["success"]
    assert not invoke(recipient, {"action": "list"})
    message = invoke(sender, args)
    assert message["id"].startswith("peer:")
    assert invoke(sender, args)["id"] == message["id"]
    listed = invoke(recipient, {"action": "list"})
    assert [item["id"] for item in listed] == [message["id"]]
    assert "body" not in listed[0]
    monkeypatch.chdir(second[0].worktree)
    listing = cli.dispatch(cli.parser().parse_args(["inbox", "list", "lead"]))
    assert listing["messages"] == listed
    assert not cli.dispatch(cli.parser().parse_args(["inbox", "list", "other"]))["messages"]
    pickup = {"action": "pickup", "id": message["id"]}
    invoke(sender, pickup, success=False)
    original_endpoint = recipient.endpoint
    recipient.endpoint = "managed-mail:/tmp/harness-mail-expired/inbox"
    invoke(recipient, pickup, success=False)
    recipient.endpoint = original_endpoint
    claimed = invoke(recipient, pickup)
    assert claimed["body"] == "review ready"
    assert invoke(recipient, {"action": "ack", "claim_id": claimed["claim_id"]})
    to_sender = pair(second, first)["id"]
    reply = invoke(
        recipient,
        {
            "action": "send",
            "to": "link:" + to_sender,
            "id": "reply",
            "reply_to": message["id"],
            "body": "review received",
        },
    )
    assert invoke(sender, {"action": "pickup", "id": reply["id"]})["body"] == "review received"
    peer_links.remove(first[0], to_recipient)
    invoke(sender, {**args, "id": "later"}, success=False)


def test_notification_defers_busy_receiver_and_suppresses_after_pickup(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    first, second = (initialize(tmp_path / name) for name in ("a", "b"))
    sender, recipient = mailbox(first), mailbox(second)
    grant = pair(first, second)["id"]
    hints = []
    monkeypatch.setattr(
        managed, "signal_endpoint", lambda endpoint, ref: hints.append((endpoint, ref))
    )
    message = invoke(sender, {"action": "send", "to": "link:" + grant, "id": "r", "body": "text"})
    assert hints == [(recipient.endpoint, message["id"])]
    requests = []

    def submit(method, params):
        requests.append((method, params))
        return {"turnId": params["expectedTurnId"]}

    recipient.request_notice = submit
    recipient.active_turn = "current-turn"
    monkeypatch.setattr(waits, "open_for", lambda db, root: {"phase": "armed"})
    recipient.receive(message["id"])
    assert not requests
    monkeypatch.setattr(waits, "open_for", lambda db, root: None)
    recipient.receive("@peer-mail")
    recipient.receive(message["id"])
    assert not requests
    claim = invoke(recipient, {"action": "pickup", "id": message["id"]})
    invoke(recipient, {"action": "ack", "claim_id": claim["claim_id"]})
    recipient.active_turn = None
    recipient.receive("@peer-mail")
    recipient.receive(message["id"])
    assert not requests


def test_wait_cannot_overtake_an_inflight_cross_team_submission(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    first, second = (initialize(tmp_path / name) for name in ("a", "b"))
    sender, recipient = mailbox(first), mailbox(second)
    grant = pair(first, second)["id"]
    notice = invoke(sender, {"action": "send", "to": "link:" + grant, "id": "r", "body": "x"})
    submitted, release = Event(), Event()

    def native_request(method, params):
        submitted.set()
        assert release.wait(5)
        return {"turn": {"id": "accepted"}}

    def prepare():
        return ManagedReturn.prepare(
            recipient.connect,
            SimpleNamespace(running=lambda *args: object()),
            SimpleNamespace(admitted_turn=lambda *args: True, lifetime=object()),
            root=recipient.root,
            child="reviewer",
            turn="active",
            handle="owned",
            due=10,
            clock=SimpleNamespace(clock_source="test", boot_id="boot"),
            deployment=recipient.deployment,
        )

    monkeypatch.setattr(waits, "prepare", lambda *args, **kwargs: {"id": "cycle", "job": "owned"})
    recipient.request_notice = native_request
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(recipient.receive, notice["id"])
        try:
            assert submitted.wait(5)
            with pytest.raises(store.UnresolvedEffect, match="Cross-team notice"):
                prepare()
        finally:
            release.set()
        result.result(timeout=5)
    assert prepare().handle == "owned"
