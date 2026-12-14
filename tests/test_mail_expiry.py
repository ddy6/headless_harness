"""Exclusive deadlines across local mailbox authorization, writes and release."""

import hashlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from threading import Event
from types import SimpleNamespace

import pytest

from harness import dispatch, mail, maintenance, managed, store


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=20.25)
    monkeypatch.setattr(mail, "time", SimpleNamespace(time=lambda: clock.now))
    return clock


def send(active, **options):
    db, directory, engine, _ = active
    return mail.publish(
        db, directory, engine, to="review", kind="work", message_id="m", expires=30, **options
    )


def snapshot(db):
    return {
        table: [tuple(r) for r in db.execute(f"SELECT * FROM {table}")]
        for table in ("messages", "claims", "effects", "delivery_attempts", "events")
    }


def slow(monkeypatch, name, clock, end):
    original = getattr(mail, name)

    def delayed(*args, **kwargs):
        result = original(*args, **kwargs)
        clock.now = end
        return result

    monkeypatch.setattr(mail, name, delayed)


@pytest.mark.parametrize(
    "op", ["send", "claim", "pickup", "read", "recover", "ack", "effect", "reply", "attachment"]
)
@pytest.mark.parametrize("end", [29.99, 30, 31, 20.2])
def test_local_deadline_during_operation(active, clock, op, end, monkeypatch):
    db, directory, engine, review = active
    body = "x" * 5000
    if op not in ("send", "attachment"):
        send(active, body=body)
    if op in ("read", "recover", "ack", "reply", "effect"):
        token = mail.claim(db, review, "m")["claim"]
    clock.now = 21
    before = snapshot(db)
    hook = "_read_body" if op in ("pickup", "read", "recover") else "_allowed"
    slow(monkeypatch, "_attachment" if op == "attachment" else hook, clock, end)

    def run():
        if op in ("send", "attachment"):
            return send(active, body=body)
        if op == "reply":
            return mail.publish(
                db, directory, review, to="engine", kind="reply", reply_to="m", body="response"
            )
        if op == "effect":
            return mail.reserve_claim_effect(db, review, review.thread, token, "work", "start", {})
        if op == "claim":
            return mail.claim(db, review, "m")
        if op == "read":
            return mail.read_claim(db, directory, review, review.thread, token)
        if op == "ack":
            return mail.acknowledge(db, review, review.thread, token)
        return mail.claim(db, review, "m", read_from=directory, resume_owned=True)["body"]

    if end == 29.99:
        result = run()
        assert result
        if op in ("read", "pickup", "recover"):
            assert result == body
        if op == "reply":
            assert result["expires"] == 30
    else:
        with pytest.raises(store.StateConflict, match="expired|backwards"):
            run()
        assert snapshot(db) == before
        if op == "attachment":
            assert not list((directory / "attachments").iterdir())


@pytest.mark.parametrize("prior", ["none", "shared", "missing", "untracked"])
@pytest.mark.parametrize("stage", ["link", "event", "commit"])
def test_attachment_rollback_and_backup(active, clock, monkeypatch, prior, stage):
    db, directory, engine, _ = active
    body = "x" * 5000
    raw = store.encoded(body).encode()
    assets = directory / "attachments"
    assets.mkdir(mode=0o700, exist_ok=True)
    path = assets / hashlib.sha256(raw).hexdigest()
    if prior in ("shared", "missing"):
        mail.publish(db, directory, engine, to="review", kind="work", message_id="prior", body=body)
        if prior == "missing":
            path.unlink()
    if prior == "untracked":
        path.write_bytes(raw)
        path.chmod(0o600)
    original = path.stat() if path.exists() else None
    before = snapshot(db)
    event = store.event
    transaction = store.transaction

    def late_event(*args):
        event(*args)
        if args[1] == "mail-published":
            clock.now = 30

    @contextmanager
    def late_commit(db):
        with transaction(db):
            yield
        clock.now = 30

    if stage == "link":
        slow(monkeypatch, "_attachment", clock, 30)
    elif stage == "event":
        monkeypatch.setattr(store, "event", late_event)
    else:
        monkeypatch.setattr(store, "transaction", late_commit)
    with pytest.raises(store.StateConflict, match="expired"):
        send(active, body=body)
    if stage == "commit":
        assert db.execute("SELECT size FROM messages WHERE id='m'").fetchone()[0] == len(raw)
    else:
        assert snapshot(db) == before
    if original:
        assert original.st_ino == path.stat().st_ino
    dest = directory / "copy"
    dest.mkdir(mode=0o700)
    maintenance._copy_assets(directory, dest)
    for base in (directory, dest):
        if stage == "commit" or prior != "none":
            assert (base / "attachments" / path.name).read_bytes() == raw
        else:
            assert not list((base / "attachments").glob("*"))


def test_outer_transaction_owns_all_attachment_links(active, clock):
    db, directory, _, _ = active
    before = snapshot(db)
    with pytest.raises(RuntimeError, match="abort"):
        with store.transaction(db):
            send(active, body="x" * 5000, _inside=True)
            mail.publish(
                db,
                directory,
                active[2],
                to="review",
                kind="work",
                body="y" * 5000,
                _inside=True,
                now=21,
            )
            assert len(list((directory / "attachments").iterdir())) == 2
            raise RuntimeError("abort")
    assert snapshot(db) == before
    assert not list((directory / "attachments").iterdir())


def test_replaced_attachment_is_not_removed(active, clock):
    db, directory, _, _ = active
    with pytest.raises(RuntimeError, match="abort"):
        with store.transaction(db):
            send(active, body="x" * 5000, _inside=True)
            (path,) = (directory / "attachments").iterdir()
            replacement = directory / "replacement"
            replacement.write_bytes(path.read_bytes())
            inode = replacement.stat().st_ino
            replacement.replace(path)
            raise RuntimeError("abort")
    assert path.stat().st_ino == inode


def test_lost_commit_confirmation_keeps_file(active, clock):
    db, directory, engine, review = active

    class LostResponse:
        def __getattr__(self, name):
            return getattr(db, name)

        def commit(self):
            db.commit()
            raise OSError("confirmation lost")

    body = "x" * 5000
    with pytest.raises(OSError, match="confirmation lost"):
        send((LostResponse(), directory, engine, review), body=body)
    assert mail.claim(db, review, "m", read_from=directory)["body"] == body


def test_reuse_after_concurrent_rollback(bound_team, clock, monkeypatch):
    directory, engine, review = bound_team
    body = "x" * 5000
    started = Event()

    def other():
        started.set()
        with store.connect(directory, "team") as db:
            mail.publish(
                db, directory, engine, to="review", kind="work", message_id="other", body=body
            )
            return mail.claim(db, review, "other", read_from=directory)["body"]

    with ThreadPoolExecutor(1) as pool:
        with store.connect(directory, "team") as db:
            original = mail._attachment
            attempts = []

            def pause(*args):
                original(*args)
                attempts.append(pool.submit(other))
                assert started.wait(3) and not attempts[0].done()
                clock.now = 30

            with monkeypatch.context() as patch:
                patch.setattr(mail, "_attachment", pause)
                with pytest.raises(store.StateConflict, match="expired"):
                    send((db, directory, engine, review), body=body)
            assert not list((directory / "attachments").iterdir())
        assert attempts[0].result(timeout=6) == body
    assert len(list((directory / "attachments").iterdir())) == 1


def test_reply_cannot_extend_or_reset_claim_time(active, clock):
    db, directory, _, review = active
    send(active, body="original")
    clock.now = 22
    claim = mail.claim(db, review, "m")["claim"]

    def reply(expiry):
        return mail.publish(
            db,
            directory,
            review,
            to="engine",
            kind="reply",
            reply_to="m",
            expires=expiry,
            body="reply",
            message_id="r",
        )

    before = snapshot(db)
    with pytest.raises(store.StateConflict, match="outlive"):
        reply(31)
    clock.now = 21
    with pytest.raises(store.StateConflict, match="backwards"):
        reply(29)
    with pytest.raises(store.StateConflict, match="backwards"):
        mail.read_claim(db, directory, review, review.thread, claim)
    assert snapshot(db) == before
    clock.now = 22
    assert reply(29)["expires"] == 29
    clock.now = 29
    assert reply(29)["status"] == "pending"
    assert mail.claim(db, active[2], "r", read_from=directory) is None


@pytest.mark.parametrize("operation", ["send", "pickup", "ack"])
@pytest.mark.parametrize("after_commit", [True, False])
def test_write_and_lost_receipt(active, clock, monkeypatch, operation, after_commit):
    db, directory, engine, review = active
    if operation != "send":
        send(active, body="text")
    if operation == "ack":
        claim = mail.claim(db, review, "m")["claim"]
    before = snapshot(db)
    transaction = store.transaction

    @contextmanager
    def delayed(db):
        with transaction(db):
            yield
        clock.now = 30

    if after_commit:
        monkeypatch.setattr(store, "transaction", delayed)
    else:
        # Advance at the actual SQLite write, after the last pre-write check.
        def advance(sql):
            if sql.startswith(("INSERT INTO messages", "UPDATE messages", "UPDATE claims")):
                clock.now = 30

        db.set_trace_callback(advance)
    try:
        with pytest.raises(store.StateConflict, match="expired"):
            if operation == "send":
                send(active, body="text")
            elif operation == "ack":
                mail.acknowledge(db, review, review.thread, claim)
            else:
                mail.claim(db, review, "m", read_from=directory)
    finally:
        db.set_trace_callback(None)
    if not after_commit:
        assert snapshot(db) == before
        return
    assert (
        mail.inbox(db)[0]["status"]
        == {"send": "pending", "pickup": "claimed", "ack": "acked"}[operation]
    )
    stored = snapshot(db)
    if operation == "ack":
        assert mail.acknowledge(db, review, review.thread, claim)
        assert snapshot(db) == stored
    else:
        assert mail.claim(db, review, "m", read_from=directory, resume_owned=True) is None
        assert snapshot(db)["claims"] == stored["claims"]


def test_managed_close_withholds_claimed_body(active, clock):
    db, directory, _, review = active
    send(active, body="text")

    @contextmanager
    def connect():
        yield db
        clock.now = 30

    box = SimpleNamespace(connect=connect, deployment=SimpleNamespace(directory=directory))
    with pytest.raises(store.StateConflict, match="expired"):
        managed.ManagedMailbox.operate(box, review, dict(action="pickup", id="m"))
    assert mail.inbox(db)[0]["status"] == "claimed"


@pytest.mark.parametrize("point", ["grant", "batch"])
def test_delegated_batch_checks_all_deadlines(active, clock, monkeypatch, point):
    db, directory, engine, review = active
    send(active, body="first")
    mail.publish(db, directory, engine, to="review", kind="work", body="second", expires=80)
    child = dispatch.ChildBinding(
        "review-reviewer",
        review.thread,
        1,
        "reviewer",
        "luna",
        frozenset({"peer-mail"}),
        dispatch.ChildState.READY,
    )
    before = snapshot(db)
    if point == "grant":
        slow(monkeypatch, "_allowed", clock, 30)
    else:
        original = mail._claim

        def late(*args):
            receipt = original(*args)
            if receipt["message"] != "m":
                clock.now = 30
            return receipt

        monkeypatch.setattr(mail, "_claim", late)
    with pytest.raises(store.StateConflict, match="expired"):
        mail.boundary(db, review, 400, observe=lambda: (child,))
    assert snapshot(db) == before


@pytest.mark.parametrize("point", ["before", "after", "in-time"])
def test_notice_checks_after_grant_and_committed_reservation(active, clock, monkeypatch, point):
    db, _, engine, review = active
    send(active, body="text")
    if point == "before":
        slow(monkeypatch, "notice_blocked", clock, 30)
    calls = []

    @contextmanager
    def connect():
        yield db
        if point == "after":
            clock.now = 30

    def notice():
        return mail.attempt_notice(
            connect,
            engine,
            "m",
            dispatch.NoticeEndpoint(review.thread, review.epoch, dispatch.EndpointState.IDLE),
            sender=calls.append,
        )

    if point == "before":
        with pytest.raises(store.StateConflict, match="expired"):
            notice()
        assert not snapshot(db)["delivery_attempts"]
    else:
        assert notice().outcome == dispatch.NoticeOutcome.AMBIGUOUS
        assert len(snapshot(db)["delivery_attempts"]) == 1
        assert notice().reservation is None
    assert len(calls) == int(point == "in-time")


def test_late_notice_receipt_cannot_reopen_attempt(active, clock):
    db, _, engine, review = active
    send(active, body="text")
    calls = []

    def deliver(reservation):
        calls.append(reservation)
        clock.now = 30
        return dispatch.NoticeReceipt(dispatch.NoticeOutcome.DELIVERED, "late")

    def notice():
        return mail.attempt_notice(
            lambda: nullcontext(db),
            engine,
            "m",
            dispatch.NoticeEndpoint(review.thread, review.epoch, dispatch.EndpointState.IDLE),
            sender=deliver,
        )

    assert notice().outcome == dispatch.NoticeOutcome.AMBIGUOUS
    assert notice().reservation is None
    assert len(calls) == 1
    assert tuple(db.execute("SELECT outcome,receipt FROM delivery_attempts").fetchone()) == (
        "ambiguous",
        None,
    )


def test_managed_encode_crossing_expiry_withholds_response(active, clock, monkeypatch):
    db, directory, _, review = active
    send(active, body="private content")
    box = object.__new__(managed.ManagedMailbox)
    box.root = review
    box.deployment = SimpleNamespace(directory=directory)
    box.lock = nullcontext()
    box.connect = lambda: nullcontext(db)
    box.transport = SimpleNamespace(admitted_turn=lambda *args: True)
    box.job_returns = None
    encode = store.encoded

    def delayed(result):
        text = encode(result)
        if "private content" in text:
            clock.now = 30
        return text

    monkeypatch.setattr(store, "encoded", delayed)
    result = box.tool(
        dict(
            threadId=review.thread,
            turnId="turn",
            tool=managed.TOOL,
            arguments=dict(action="pickup", id="m"),
        )
    )
    assert not result["success"]
    assert "expired" in str(result) and "private content" not in str(result)
    assert mail.inbox(db)[0]["status"] == "claimed"


def test_expired_claim_keeps_unresolved_work(active, clock):
    db, _, _, review = active
    send(active, body="text")
    token = mail.claim(db, review, "m")["claim"]
    assert mail.reserve_claim_effect(db, review, review.thread, token, "one", "work", {})
    prior = snapshot(db)
    clock.now = 30
    assert not mail.acknowledge(db, review, review.thread, token)
    assert not mail.reserve_claim_effect(db, review, review.thread, token, "two", "work", {})
    for key in ("claims", "effects"):
        assert snapshot(db)[key] == prior[key]
