import pytest

from harness import store, waits
from harness.managed_wait import ParentSessions


class Transport:
    thread = "root"

    def __init__(self, pages):
        self.pages = iter(pages)
        self.active = True

    def admitted_turn(self, thread, turn):
        return self.active and (thread, turn) == ("root", "original")

    def request(self, method, params):
        assert method == "thread/backgroundTerminals/list" and params["threadId"] == self.thread
        return next(self.pages)


def item(sessions, method="item/started", *, thread="root", turn="original", item_id="cmd"):
    sessions.observe(
        "root",
        {
            "method": method,
            "params": {
                "threadId": thread,
                "turnId": turn,
                "item": {"type": "commandExecution", "processId": "482", "id": item_id},
            },
        },
    )


def test_original_command_matches_live_item_and_process_across_pages():
    sessions = ParentSessions()
    sessions.admitted("original")
    item(sessions)
    transport = Transport(
        [{"data": [], "nextCursor": "next"}, {"data": [{"itemId": "cmd", "processId": "482"}]}]
    )
    assert sessions.running(transport, "root", "original", "482") == waits.OwnedResult(
        "root", "session", "482", "running"
    )


@pytest.mark.parametrize(
    "scenario",
    [
        "other-thread",
        "other-turn",
        "competing-item",
        "duplicate",
        "completed",
        "changed-turn",
        "stale-native",
        "wrong-live-item",
    ],
)
def test_refuse_unverified_or_superseded_handle(scenario):
    sessions = ParentSessions()
    sessions.admitted("original")
    item(
        sessions,
        thread="foreign" if scenario == "other-thread" else "root",
        turn="foreign" if scenario == "other-turn" else "original",
    )
    if scenario == "competing-item":
        item(sessions, item_id="another")
    if scenario == "completed":
        item(sessions, "item/completed")
    if scenario == "changed-turn":
        sessions.admitted("new")
    row = {"itemId": "another" if scenario == "wrong-live-item" else "cmd", "processId": "482"}
    transport = Transport([{"data": [row, row] if scenario == "duplicate" else [row]}])
    if scenario == "stale-native":
        transport.active = False
    with pytest.raises(store.StateConflict):
        sessions.running(transport, "root", "original", "482")


@pytest.mark.parametrize(
    "case", ["accepted", "busy", "wrong-reviewer", "withdrawn", "unknown", "race", "cutoff"]
)
def test_reviewed_cycle_spends_one_dispatch_on_the_original_binding(bound_team, case):
    from harness import return_clock
    from harness.managed_transport import GraphTurnBusy
    from harness.managed_wait import ManagedReturn

    directory, root, peer = bound_team

    def connect():
        return store.connect(directory, "team")

    class Writer(Transport):
        thread = root.thread
        lifetime = object()
        writes = 0

        def admitted_turn(self, thread, turn):
            return (thread, turn) == (root.thread, "original")

        def idle_after(self, thread, boundary):
            return (thread, boundary) == (root.thread, "original") and case != "busy"

        def begin_idle_turn(self, boundary, params, *, eligible):
            assert eligible()
            if case == "race":
                raise GraphTurnBusy()
            assert params["threadId"] == root.thread and "482" in params["input"][0]["text"]
            assert params["clientUserMessageId"] == grant.cycle
            self.writes += 1
            return (None, 1)

        def finish_idle_turn(self, *ticket):
            # Acknowledgements wait outside the ledger lock.
            with connect() as db:
                assert waits.packet(db, grant.cycle)["pushed"] == 1
            if case == "unknown":
                raise OSError("lost response")
            return {"turn": {"id": "fresh"}}

    writer = Writer([{"data": [{"itemId": "cmd", "processId": "482"}]}])
    sessions = ParentSessions()
    sessions.admitted("original")
    sessions.observe(
        root.thread,
        {
            "method": "item/started",
            "params": {
                "threadId": root.thread,
                "turnId": "original",
                "item": {"type": "commandExecution", "id": "cmd", "processId": "482"},
            },
        },
    )
    stamp = return_clock.ClockReading("monotonic_ns", "boot", 100)
    child = "engine-reviewer"
    grant = ManagedReturn.prepare(
        connect,
        sessions,
        writer,
        root=root,
        child=child,
        turn="original",
        handle="482",
        due=110,
        clock=stamp,
        cutoff=150 if case == "cutoff" else None,
    )

    def invoke(caller):
        return grant.due(
            connect,
            writer,
            caller=caller,
            cycle=grant.cycle,
            assignment_receipt="assigned",
            read_clock=lambda: return_clock.ClockReading("monotonic_ns", "boot", 10**17),
        )

    if case == "wrong-reviewer":
        with pytest.raises(store.StateConflict):
            invoke("review-reviewer")
    else:
        if case == "withdrawn":
            with connect() as db:
                waits.withdraw(db, root, grant.cycle)
        outcome = invoke(child)
        assert (
            outcome.disposition
            == {
                "accepted": "push-delivered",
                "busy": "parent-busy",
                "withdrawn": "closed",
                "unknown": "push-unknown",
                "race": "push-busy",
                "cutoff": "expired",
            }[case]
        )
        if case not in {"withdrawn"}:
            with pytest.raises(store.StateConflict):
                invoke(child)
    assert writer.writes == int(case in {"accepted", "unknown"})
    with connect() as db:
        row = waits.packet(db, grant.cycle)
        assert row["pushed"] == int(case in {"accepted", "unknown", "race"})
        assert row["job"] == "482"
        assert row["turn"] == ("fresh" if case == "accepted" else None)
        assert row["inspection"] is None
        if case == "withdrawn":
            assert row["phase"] == "withdrawn" and row["assignment"] == "assigned"
