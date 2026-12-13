import json
import sqlite3
import subprocess
from contextlib import closing

import pytest

from harness import launch, managed, managed_delegation, return_clock, store, waits
from harness.cli import main
from harness.discovery import deployment_for, discover
from harness.managed_wait import TOOL
from harness.wake import route as verified_route

ROOT = "8a877cd6-e351-414c-879d-e093335b0c31"
REVIEWER = "4dfbe1bb-9af7-4357-ae00-4052125c5af4"
ORIGINAL = "original-root-turn"
REVIEW = "reviewer-assignment-turn"
HANDLE = "482"
COMMAND_ITEM = "original-background-command"
ASSIGNMENT_ITEM = "one-direct-assignment"


@pytest.fixture
def project(tmp_path, monkeypatch, capsys, trust_checkout):
    worktree = tmp_path / "project"
    subprocess.run(["git", "init", "-q", worktree], check=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    trust_checkout(worktree)
    monkeypatch.chdir(worktree)
    assert main(["init", "--json"]) == 0
    capsys.readouterr()
    monkeypatch.setattr(
        launch.host,
        "host_report",
        lambda: {
            "cli_path": "/fixture/codex",
            "cli_version": "0.173.0",
            "models": {},
            "native_launch_available": True,
        },
    )
    monkeypatch.setattr(managed, "availability", lambda report: None)
    return worktree


def command(capsys, flags, *, exit_code=0):
    assert main([*flags, "--json"]) == exit_code
    return json.loads(capsys.readouterr().out)


def assert_unreserved(project):
    deployment = deployment_for(discover(project))
    with store.connect(deployment.directory, deployment.id, readonly=True) as db:
        assert store.seats(db) == []
        assert db.execute("SELECT count(*) FROM launch_intents").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM waits").fetchone()[0] == 0


def test_wait_preview_is_explicit_and_has_no_reservation(project, capsys):
    ordinary = command(capsys, ["launch", "engine", "--managed", "--dry-run"])
    assert ordinary["wake_mode"] == "manual"
    assert "managed_wait_reviewer" not in ordinary["resolved"]
    opted = command(capsys, ["launch", "engine", "--managed", "--automatic-return", "--dry-run"])
    resolved = opted["resolved"]
    assert opted["wake_mode"] == "guarded-dispatch"
    assert opted["workspace_mode"] == "read-only" and opted["cli_available"]
    assert opted["reservation"] is None and "managed_mail_handlers" not in resolved
    assert (
        resolved["managed_wait_reviewer"]
        == managed_delegation.profile_names(resolved, names=("reviewer",))["reviewer"]
    )
    assert_unreserved(project)


@pytest.mark.parametrize("case", ["unmanaged", "reviewer-without-wait-duty"])
def test_invalid_wait_topologies_leave_no_reservation(project, capsys, monkeypatch, case):
    monkeypatch.setattr(managed, "run", lambda *args: pytest.fail("invalid seat reached launch"))
    flags = ["launch", "engine", "--automatic-return"]
    if case != "unmanaged":
        flags.append("--managed")
    if case == "reviewer-without-wait-duty":
        config = project / ".harness" / "team.toml"
        config.write_text(config.read_text().replace('"wait-owner", ', "", 1))
        error = command(capsys, flags, exit_code=2)
        assert "wait-owner duty" in error["message"]
    else:
        error = command(capsys, flags, exit_code=2)
        assert "requires --managed" in error["message"]
    assert_unreserved(project)


def test_writable_wait_preview_requires_broker_owned_startup(project, capsys):
    preview = command(
        capsys,
        ["launch", "engine", "--managed", "--workspace-write", "--automatic-return", "--dry-run"],
    )
    spec = preview["resolved"]
    assert preview["cli_available"]
    assert spec["managed_startup_roles"] == managed_delegation.profile_names(
        spec, names=("reviewer",)
    )
    assert spec["managed_wait_reviewer"] == spec["managed_startup_roles"]["reviewer"]
    assert_unreserved(project)


class Writer:
    """Provide verified native facts while the real CLI and SQLite paths run."""

    def __init__(self, box):
        self.box = box
        self.lifetime = object()
        self.active = ORIGINAL
        self.requests = []
        self.submissions = []
        slot = box.spec["slots"]["reviewer"]
        self.reviewer = {
            "parent": ROOT,
            "child": REVIEWER,
            "task_path": "/root/reviewer",
            "profile": box.spec.get("managed_wait_reviewer")
            or box.spec["managed_mail_handlers"]["reviewer"],
            "model": slot["model"],
            "effort": slot["effort"],
            "permission_profile": ":read-only",
            "approval_policy": "on-request",
            "spawn_turn": "startup-root",
            "spawn_item": "native-spawn",
            "boot_turn": "boot-reviewer",
        }

    def writer_for(self, thread, turn):
        if (thread, turn) == (ROOT, "matched-controller-turn"):
            return "controller"
        return "terminal" if (thread, turn) == (ROOT, ORIGINAL) else None

    def root_settings(self, thread):
        assert thread == ROOT
        return self.box.start_settings

    def admitted_turn(self, thread, turn):
        return (thread, turn) == (ROOT, self.active) and turn is not None

    def ready_participants(self):
        return [self.reviewer]

    def request(self, method, params):
        assert (method, params) == ("thread/backgroundTerminals/list", {"threadId": ROOT})
        self.requests.append(method)
        return {"data": [{"itemId": COMMAND_ITEM, "processId": HANDLE}]}

    def idle_after(self, thread, turn):
        return (thread, turn, self.active) == (ROOT, ORIGINAL, None)

    def begin_idle_turn(self, boundary, params, *, eligible):
        assert eligible()
        assert self.idle_after(params["threadId"], boundary)
        self.submissions.append(params)
        return ("fixture-controller-ticket", len(self.submissions))

    def finish_idle_turn(self, ticket, attempt):
        assert (ticket, attempt) == ("fixture-controller-ticket", 1)
        with self.box.connect() as db:
            row = waits.packet(db, self.submissions[0]["clientUserMessageId"])
            assert row["pushed"] == 1 and row["phase"] == "push-unknown"
        return {"turn": {"id": "matched-controller-turn"}}


@pytest.fixture
def start(project, monkeypatch, capsys):
    def start(*flags):
        launched = []

        def pretend_terminal(deployment, reservation, alias, worktree, spec, argv):
            box = managed.ManagedMailbox(
                deployment, reservation, alias, worktree, spec, "managed-mail:fixture"
            )
            box.transport = Writer(box)
            box.started(
                {
                    "thread": {"id": ROOT, "cwd": str(worktree)},
                    "model": spec["model"],
                    "reasoningEffort": spec["effort"],
                    "approvalPolicy": "on-request",
                    "activePermissionProfile": {"id": ":read-only"},
                    "sandbox": {"type": "readOnly"},
                }
            )
            box.admitted(ROOT, ORIGINAL)
            launched.append(box)
            return {"fixture": True}

        monkeypatch.setattr(launch.os, "isatty", lambda fd: True)
        monkeypatch.setattr("harness.codex_compat.qualify", lambda *a, **kw: "fixture-receipt")
        monkeypatch.setattr(managed, "run", pretend_terminal)
        result = command(capsys, ["launch", "engine", "--managed", *flags])
        assert result["fixture"] and len(launched) == 1
        return launched[0]

    return start


def callback(box, tool, args, *, child=False, participant=None):
    params = {
        "tool": tool,
        "threadId": REVIEWER if child else ROOT,
        "turnId": REVIEW if child else ORIGINAL,
        "arguments": args,
    }
    return (
        box.child_tool(params, participant or box.transport.reviewer) if child else box.tool(params)
    )


def result(response):
    assert response["success"], response["contentItems"]
    return json.loads(response["contentItems"][0]["text"])


def observe(box, method, item):
    box.event({"method": method, "params": {"threadId": ROOT, "turnId": ORIGINAL, "item": item}})


def interacted(box, item_id=ASSIGNMENT_ITEM):
    item = {
        "type": "subAgentActivity",
        "kind": "interacted",
        "agentThreadId": REVIEWER,
        "id": item_id,
    }
    observe(box, "item/started", item)
    observe(box, "item/completed", item)


def finish_parent(box):
    box.transport.active = None
    box.event(
        {
            "method": "turn/completed",
            "params": {"threadId": ROOT, "turn": {"id": ORIGINAL, "status": "completed"}},
        }
    )


def prepare(box, monkeypatch, *, cutoff=None):
    now = [100]
    monkeypatch.setattr(
        box.job_returns,
        "clock",
        lambda: return_clock.ClockReading("monotonic_ns", "fixture-boot", now[0]),
    )
    args = {"action": "prepare", "handle": HANDLE, "due_in_seconds": 1}
    if cutoff is not None:
        args["latest_dispatch_in_seconds"] = cutoff
    assert not callback(box, TOOL, args)["success"]
    observe(
        box, "item/started", {"type": "commandExecution", "id": COMMAND_ITEM, "processId": HANDLE}
    )
    grant = result(callback(box, TOOL, args))
    assert grant["reviewer"] == "/root/reviewer" and grant["original_handle"] == HANDLE
    assert grant["parent"] == ROOT and grant["epoch"] == box.root.epoch and grant["allowance"] == 1
    assert grant["due_ns"] == 1_000_000_100
    assert len(box.transport.requests) == 1
    return grant, now


def test_mail_only_has_no_wait_authority(start):
    box = start("--delegate-mail")
    assert box.job_returns is None
    assert result(callback(box, managed.TOOL, {"action": "list"})) is not None
    assert not callback(box, TOOL, {"action": "prepare", "handle": HANDLE, "due_in_seconds": 0})[
        "success"
    ]
    assert not callback(box, TOOL, {"action": "due", "cycle": "unbound"}, child=True)["success"]
    with box.connect() as db:
        assert waits.open_for(db, box.root) is None


@pytest.mark.parametrize("branch", ["delivery", "withdrawn", "expired", "ambiguous"])
def test_wait_owner_and_exact_assignment_guard_one_attempt(start, monkeypatch, branch):
    box = start("--automatic-return")
    grant, now = prepare(box, monkeypatch, cutoff=2 if branch == "expired" else None)
    cycle = grant["cycle"]
    due = {"action": "due", "cycle": cycle}
    with box.connect() as db:
        row = waits.packet(db, cycle)
        assert (row["job"], row["owner"], row["phase"]) == (HANDLE, REVIEWER, "assignment-unknown")
        assert {
            row[0] for row in db.execute("SELECT duty FROM child_duties WHERE child=?", (REVIEWER,))
        } == {"wait-owner"}

    for action in ("read", "ack"):
        response = callback(box, managed.TOOL, {"action": action, "claim_id": "any"}, child=True)
        assert not response["success"] and "pinned slot" in response["contentItems"][0]["text"]
    assert not callback(box, TOOL, due)["success"]
    assert not callback(box, TOOL, due, child=True)["success"]
    interacted(box)
    if branch == "ambiguous":
        interacted(box, "second-interaction")
    if branch == "withdrawn":
        assert result(callback(box, TOOL, {"action": "withdraw", "cycle": cycle})) == {
            "cycle": cycle,
            "phase": "withdrawn",
            "attempt_reserved": False,
        }
    finish_parent(box)
    now[0] = grant["latest_dispatch_ns"] if branch == "expired" else grant["due_ns"]
    assert not callback(box, TOOL, {"action": "due", "cycle": "other"}, child=True)["success"]
    assert not callback(
        box, TOOL, due, child=True, participant={**box.transport.reviewer, "child": "foreign"}
    )["success"]
    response = callback(box, TOOL, due, child=True)
    if branch == "ambiguous":
        assert not response["success"]
    else:
        assert result(response) == {
            "cycle": cycle,
            "disposition": {
                "delivery": "push-delivered",
                "withdrawn": "closed",
                "expired": "expired",
            }[branch],
        }
    if branch == "delivery":
        assert not callback(box, TOOL, due, child=True)["success"]
        (params,) = box.transport.submissions
        assert params["clientUserMessageId"] == cycle and params["threadId"] == ROOT
        assert f"shell session {HANDLE}" in params["input"][0]["text"]
    else:
        assert box.transport.submissions == []
    with box.connect() as db:
        row = waits.packet(db, cycle)
        assert (row["checked"], row["pushed"]) == (int(branch == "delivery"),) * 2
        assert row["assignment"] == (None if branch == "ambiguous" else ASSIGNMENT_ITEM)
        if branch == "delivery":
            assert json.loads(row["push_receipt"])["id"] == "matched-controller-turn"
            assert row["turn"] == "matched-controller-turn"
            assert row["inspection"] is None


def test_only_returned_parent_can_report_the_original_job(start, monkeypatch):
    box = start("--automatic-return")
    grant, now = prepare(box, monkeypatch)
    cycle = grant["cycle"]
    args = {"action": "report", "cycle": cycle, "handle": HANDLE, "status": "completed"}
    assert not callback(box, TOOL, args)["success"]
    assert not callback(box, TOOL, args, child=True)["success"]
    interacted(box)
    finish_parent(box)
    now[0] = grant["due_ns"]
    result(callback(box, TOOL, {"action": "due", "cycle": cycle}, child=True))
    turn = "matched-controller-turn"
    box.transport.active = turn

    def report(data):
        return box.tool({"tool": TOOL, "threadId": ROOT, "turnId": turn, "arguments": data})

    for changes in (
        {"cycle": "other"},
        {"handle": "other"},
        {"status": "unknown"},
        {"turn": turn},
        {"source": "native"},
    ):
        assert not report({**args, **changes})["success"]
    with box.connect() as db:
        assert waits.open_for(db, box.root)["id"] == cycle
    expected = {
        "cycle": cycle,
        "phase": "closed",
        "source": "parent-reported",
        "status": "completed",
    }
    assert result(report(args)) == result(report(args)) == expected
    assert not report({**args, "status": "failed"})["success"]
    with box.connect() as db:
        assert waits.open_for(db, box.root) is None
        receipt = json.loads(waits.packet(db, cycle)["inspection"])
        assert receipt == {
            "kind": "session",
            "reference": HANDLE,
            "turn": turn,
            "source": "parent-reported",
            "status": "completed",
        }
        assert (
            db.execute(
                "SELECT count(*) FROM events WHERE kind='wait-inspection-reported'"
            ).fetchone()[0]
            == 1
        )


@pytest.fixture
def hybrid_box(start, monkeypatch):
    from types import SimpleNamespace

    from harness import wake

    build = launch.host.codex_build
    monkeypatch.setattr(
        launch.host, "codex_build", lambda report: {**build(report), "entry_sha256": "1" * 64}
    )
    box = start()
    assert box.spec["wait_policy"] == "auto"
    t = box.transport
    t.return_origin = lambda turn: turn
    t.connection_healthy = lambda: True
    t.consumed_completion = lambda turn: None
    now = [100]
    t._closing = SimpleNamespace(
        wait=lambda seconds: now.__setitem__(0, now[0] + round(1e9 * seconds))
    )
    monkeypatch.setattr(
        box.job_returns, "clock", lambda: return_clock.ClockReading("monotonic_ns", "test", now[0])
    )
    t.timer_interrupted = lambda stop, delay: stop.is_set() or t._closing.wait(delay)
    monkeypatch.setattr(wake, "route", lambda b, r: t.mode)
    observe(
        box, "item/started", {"type": "commandExecution", "id": COMMAND_ITEM, "processId": HANDLE}
    )
    return box, now


def reserve_hybrid(box, mode, delay=5):
    box.transport.mode = mode
    args = dict(action="prepare", handle=HANDLE, due_in_seconds=delay)
    packet = result(callback(box, TOOL, args))
    assert packet["mode"] == mode and packet["allowance"] == 1
    assert not callback(box, TOOL, args)["success"]
    interacted(box)
    if mode == "native":
        finish_parent(box)
    return dict(action="timer", cycle=packet["cycle"])


@pytest.mark.parametrize("stage", ["prepare", "timer", "report"])
@pytest.mark.parametrize("fault", ["parent-on", "child-on", "lost", "loop"])
def test_paged_open_requires_wake_off_through_report(hybrid_box, monkeypatch, stage, fault):
    from harness import wake

    box, now = hybrid_box
    t = box.transport
    monkeypatch.setattr(wake, "route", verified_route)
    monkeypatch.setattr(wake, "owns", lambda transport: transport is t)
    t.single_level = False
    t.wake_options = {wake.OVERRIDE: False}
    pages = []
    current = "prepare"

    def rpc(method, params):
        assert method == "experimentalFeature/list"
        actor = params["threadId"]
        if "cursor" not in params:
            return {
                "data": [
                    dict(name="multi_agent_v2", enabled=True),
                    dict(name="multi_agent_v2_dynamic_tools", enabled=True),
                ],
                "nextCursor": "more",
            }
        assert params["cursor"] == "more"
        pages.append((current, actor))
        if current == stage and fault == "lost":
            raise OSError("unavailable")
        if current == stage and fault == "loop":
            return {"data": [], "nextCursor": "more"}
        enabled = current == stage and (actor, fault) in {
            (ROOT, "parent-on"),
            (REVIEWER, "child-on"),
        }
        return {"data": [dict(name=wake.FLAG, enabled=enabled)]}

    t._request = rpc
    prepare_args = dict(action="prepare", handle=HANDLE, due_in_seconds=5)
    if stage == current:
        assert not callback(box, TOOL, prepare_args)["success"]
        with box.connect() as db:
            assert not waits.open_for(db, box.root)
        assert pages and not t.submissions
        return
    args = reserve_hybrid(box, "open")
    current = "timer"
    response = callback(box, TOOL, args, child=True)
    assert response["success"] == (stage == "report")
    assert now[0] == 5000000100
    if stage == "report":
        current = "report"
        report = dict(action="report", cycle=args["cycle"], handle=HANDLE, status="completed")
        assert not callback(box, TOOL, report)["success"]
    assert (stage, ROOT) in pages
    if fault == "child-on":
        assert (stage, REVIEWER) in pages
    assert not callback(box, TOOL, args, child=True)["success"]
    assert not callback(box, TOOL, prepare_args)["success"]
    with box.connect() as db:
        row = waits.packet(db, args["cycle"])
        assert row["phase"] == ("held" if stage == "timer" else "final-pending")
        assert row["checked"] == 1 and not row["pushed"] and not row["transfer_allowed"]
        assert row["owner"] == REVIEWER and not t.submissions


@pytest.mark.parametrize(
    "case",
    [
        "busy",
        "early",
        "expired",
        "boot",
        "disconnect",
        "ambiguous",
        "withdrawn",
        "changed",
        "different",
        "duplicate",
        "stale",
    ],
)
def test_timer_no_retry(hybrid_box, case, monkeypatch):
    box, now = hybrid_box
    args = reserve_hybrid(box, "native")
    cycle = args["cycle"]
    t = box.transport
    assert not callback(box, TOOL, dict(args, action="due"), child=True)["success"]
    if case == "busy":
        t.active = "typing"
    if case == "early":
        t._closing.wait = lambda seconds: False
    if case == "expired":
        now[0] += 126 * 10**9
    if case == "boot":
        monkeypatch.setattr(
            box.job_returns,
            "clock",
            lambda: return_clock.ClockReading("monotonic_ns", "different", now[0]),
        )
    if case == "disconnect":
        t.connection_healthy = lambda: False
    if case == "ambiguous":
        interacted(box, "another")
    if case == "different":
        args = dict(args, cycle="invalid")
    if case == "stale":
        t.lifetime = object()
    with box.connect() as db:
        if case == "withdrawn":
            waits.withdraw(db, box.root, cycle)
        if case == "changed":
            db.execute("UPDATE waits SET deadline=deadline+1")
        with pytest.raises(store.StateConflict):
            waits.record_turn(db, box.root, cycle, "copied")
    response = callback(box, TOOL, args, child=True)
    assert response["success"] == (case == "duplicate"), response
    assert not callback(box, TOOL, args, child=True)["success"]
    with box.connect() as db:
        row = waits.packet(db, cycle)
        assert row["owner"] == REVIEWER and not row["pushed"] and not row["transfer_allowed"]
        assert row["phase"] != "closed" and not t.submissions
        if case == "duplicate":
            with pytest.raises(store.StateConflict):
                waits.withdraw(db, box.root, cycle)
        if case in {"busy", "early"}:
            assert row["phase"] == "held"


def indexed_returns(home, parent, child):
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    with closing(sqlite3.connect(home / "state_5.sqlite")) as db:
        db.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, rollout_path TEXT)")
        for thread, events in [(ROOT, parent), (REVIEWER, child)]:
            path = sessions / f"rollout-{thread}.jsonl"
            header = {"type": "session_meta", "payload": {"id": thread}}
            path.write_text("".join(json.dumps(row) + "\n" for row in [header, *events]))
            db.execute("INSERT INTO threads VALUES(?,?)", (thread, str(path)))
        db.commit()


@pytest.mark.parametrize("mode", ["native", "open"])
@pytest.mark.parametrize(
    "outcome",
    [
        "running",
        "completed",
        "failed",
        "wrong-poll",
        "input",
        "progress",
        "other",
        "late",
        "missing",
        "copied",
        "wrong-assignment",
        "foreign-session",
        "extra-frame",
        "wrong-frame-turn",
        "other-instruction",
        "misplaced-frame",
        "after-poll",
        "wrong-report",
    ],
)
def test_timer_one_witness(hybrid_box, monkeypatch, tmp_path, mode, outcome):
    check_timer_report(hybrid_box, monkeypatch, tmp_path, mode, outcome)


@pytest.mark.parametrize(
    "outcome",
    [
        "absent",
        "redacted",
        "opaque",
        "missing-turn",
        "different-turn",
        "wrong-target",
        "missing-ids",
        "empty-ids",
        "reused-id",
        "wrong-id",
        "mail-turn",
        "conflict",
        "duplicate",
        "timeout",
        "not-bool",
        "extra",
        "bad-message",
        "malformed",
        "non-object",
    ],
)
def test_open_needs_complete_indexed_exchange(hybrid_box, monkeypatch, tmp_path, outcome):
    check_timer_report(hybrid_box, monkeypatch, tmp_path, "open", outcome)


@pytest.mark.parametrize("mode", ["native", "open"])
@pytest.mark.parametrize(
    "outcome",
    [
        "completed",
        "running",
        "failed",
        "wrong-target",
        "malformed-body",
        "bad-prefix",
        "extra-field",
        "duplicate-key",
        "missing",
        "copied",
        "duplicate-interaction",
        "duplicate-completion",
        "wrong-actor",
        "foreign-origin",
        "no-start",
        "early-child",
        "missing-timer",
        "extra-tool",
        "stale-output",
        "mixed-child",
        "second-input",
        "missing-input",
        "wrong-sender",
        "copied-input",
        "wrong-start",
        "duplicate-assignment",
        "late-tool",
        "wrong-poll",
        "wrong-report",
        "wrong-poll-turn",
        "wrong-output-turn",
        "duplicate-final",
        "late",
        "input",
        "progress",
        "other",
        "extra-lf",
        "crlf",
        "extra-code",
        "report-extra-lf",
        "report-crlf",
        "report-extra-code",
        "changed-status",
        "changed-receipt",
        "duplicate-report-key",
        "duplicate-result-key",
    ],
)
def test_protected_timer(hybrid_box, monkeypatch, tmp_path, mode, outcome):
    check_timer_report(hybrid_box, monkeypatch, tmp_path, mode, outcome, protected=True)


@pytest.mark.parametrize("mode", ["open", "native"])
@pytest.mark.parametrize("protected", [False, True])
@pytest.mark.parametrize(
    "case",
    [
        "ordered",
        "equal",
        "late-final",
        "after-wake",
        "early-delivery",
        "early-poll",
        "early-output",
        "early-report",
        "missing-time",
        "conflicting-error",
        "conflicting-timeout",
        "conflicting-status",
    ],
)
def test_return_order_and_result(hybrid_box, monkeypatch, tmp_path, mode, protected, case):
    check_timer_report(
        hybrid_box, monkeypatch, tmp_path, mode, "completed", protected=protected, case=case
    )


@pytest.mark.parametrize("mode", ["open", "native"])
@pytest.mark.parametrize(
    "delay,count,outcome",
    [
        (46, 1, "completed"),
        (120, 2, "running"),
        (300, 5, "failed"),
        (600, 10, "completed"),
        (600, 60, "running"),
    ],
)
@pytest.mark.parametrize("visible", [False, True])
def test_timer_continuations(
    hybrid_box, monkeypatch, tmp_path, mode, delay, count, outcome, visible
):
    check_timer_report(
        hybrid_box,
        monkeypatch,
        tmp_path,
        mode,
        outcome,
        protected=True,
        delay=delay,
        continuations=count,
        visible=visible,
    )


@pytest.mark.parametrize("mode", ["open", "native"])
@pytest.mark.parametrize(
    "fault",
    [
        "extra-code-in-timer",
        "stale-timer",
        "wrong-cell",
        "changed-cell",
        "malformed",
        "interim-output",
        "termination",
        "boolean-time",
        "other-tool",
        "namespace",
        "unsupported",
        "duplicate-key",
        "missing-yield",
        "orphan",
        "overlap",
        "reused",
        "missing-id",
        "wrong-id",
        "foreign-turn",
        "backward",
        "extra-call",
        "mixed-input",
        "early-message",
        "unfinished",
        "stale",
        "ambiguous",
        "extra-output",
        "conflicting-error",
        "duplicate-completion",
        "duplicate-final",
        "wrong-actor",
        "wrong-target",
        "duplicate-interaction",
        "mixed-child",
        "wrong-poll",
    ],
)
@pytest.mark.parametrize("visible", [False, True])
def test_unproven_timer_continuation(hybrid_box, monkeypatch, tmp_path, mode, fault, visible):
    check_timer_report(
        hybrid_box,
        monkeypatch,
        tmp_path,
        mode,
        fault,
        protected=True,
        delay=120,
        continuations=2,
        visible=visible,
    )


def yield_timer(child, cycle, count, fault, entry):
    # The callback and grant are real. Only the host's indexed frames are simulated.
    output = "Script running with cell ID g2:2\nWall time 31.0 seconds\nOutput:\n"
    completed = [
        dict(type="input_text", text="Script completed\nWall time 15.0 seconds\nOutput:\n"),
        dict(type="input_text", text=json.dumps({"final": "WAIT_READY " + cycle})),
    ]
    child[2]["payload"]["input"] = (
        'text(await tools.harness_wait({action:"timer",cycle:"' + cycle + '"}))\n'
    )
    if count > 2:
        child[2]["payload"]["input"] = (
            "const result = await tools.harness_wait("
            + json.dumps(dict(action="timer", cycle=cycle))
            + "); text(JSON.stringify(result));"
        )
    if count == 60:
        child[2]["payload"]["input"] = (
            '// @exec: {"yield_time_ms":10000}\n' + child[2]["payload"]["input"]
        )
    first = child[3]["payload"]
    first["output"] = output
    for index in range(count):
        uid = f"continuation-{index}"
        child[-2:-2] = [
            entry(
                "function_call",
                namespace="functions",
                name="wait",
                call_id=uid,
                arguments=json.dumps(dict(cell_id="g2:2", yield_time_ms=60000)),
            ),
            entry(
                "function_call_output",
                call_id=uid,
                output=completed if index == count - 1 else output,
            ),
        ]
    for item in child[4:-2]:
        item["timestamp"] = 2
    call, receipt = (item["payload"] for item in child[-4:-2])
    if fault == "extra-code-in-timer":
        child[2]["payload"]["input"] += "text(1)"
    elif fault == "stale-timer":
        child[2]["payload"]["input"] = child[2]["payload"]["input"].replace(cycle, "old")
    elif fault == "wrong-cell":
        call["arguments"] = '{"cell_id":"g2:1"}'
    elif fault == "changed-cell":
        child[5]["payload"]["output"] = output.replace("g2:2", "g2:3")
    elif fault == "malformed":
        first["output"] = output.replace("g2:2", "")
    elif fault == "interim-output":
        first["output"] += "result"
    elif fault == "termination":
        call["arguments"] = '{"cell_id":"g2:2","terminate":true}'
    elif fault == "boolean-time":
        call["arguments"] = '{"cell_id":"g2:2","yield_time_ms":true}'
    elif fault == "other-tool":
        call["name"] = "exec"
    elif fault == "namespace":
        call["namespace"] = "other"
    elif fault == "unsupported":
        call["arguments"] = '{"cell_id":"g2:2","extra":true}'
    elif fault == "duplicate-key":
        call["arguments"] = '{"cell_id":"g2:3","cell_id":"g2:2"}'
    elif fault == "missing-yield":
        first["output"] = completed
    elif fault == "orphan":
        child.pop(-4)
    elif fault == "overlap":
        child[5], child[6] = child[6], child[5]
    elif fault == "reused":
        call["call_id"] = receipt["call_id"] = "timer"
    elif fault == "missing-id":
        call.pop("call_id")
        receipt.pop("call_id")
    elif fault == "wrong-id":
        receipt["call_id"] = "other"
    elif fault == "foreign-turn":
        call["internal_chat_message_metadata_passthrough"] = {"turn_id": "old"}
    elif fault == "backward":
        child[5]["timestamp"] = 3
    elif fault == "extra-call":
        child.insert(4, child[2])
    elif fault == "mixed-input":
        child.insert(4, child[1])
    elif fault == "early-message":
        child.insert(4, child[-2])
    elif fault == "unfinished":
        receipt["output"] = output
    elif fault == "stale":
        completed[1]["text"] = '{"final":"WAIT_READY old"}'
    elif fault == "ambiguous":
        completed[1]["text"] = '{"final":"old",' + completed[1]["text"][1:]
    elif fault == "extra-output":
        completed.append(completed[-1])
    elif fault == "conflicting-error":
        receipt["error"] = "interrupted"
    elif fault == "duplicate-completion":
        child.insert(-2, child[-3])
    elif fault == "duplicate-final":
        child.insert(-1, child[-2])


def check_timer_report(
    hybrid_box,
    monkeypatch,
    tmp_path,
    mode,
    outcome,
    *,
    protected=False,
    case=None,
    delay=5,
    continuations=0,
    visible=False,
):
    from harness import hybrid, native_poll
    from harness import native_return as nr

    box, now = hybrid_box
    t = box.transport
    args = reserve_hybrid(box, mode, delay)
    cycle = args["cycle"]
    marker = result(callback(box, TOOL, args, child=True))["final"]
    assert marker == nr.final(cycle) and now[0] == delay * 10**9 + 100
    active = t.active = "return" if mode == "native" else ORIGINAL
    if mode == "native":
        t.writer_for = lambda thread, turn: "completion"
        box.admitted(ROOT, active)
    elif outcome == "different-turn":
        active = t.active = "other-turn"
        t.writer_for = lambda thread, turn: "terminal"
        box.admitted(ROOT, active)
    if outcome == "late":
        now[0] += 120 * 10**9
    status = outcome if outcome in ("running", "failed") else "completed"
    report = dict(action="report", cycle=cycle, handle=HANDLE, status=status)

    def event(kind, stamp=4, **attrs):
        return dict(type="event_msg", timestamp=stamp, payload=dict(type=kind, **attrs))

    def entry(kind, **attrs):
        return dict(type="response_item", timestamp=5, payload=dict(type=kind, **attrs))

    def call(name, uid, **kw):
        return entry(
            "function_call",
            name=name,
            namespace="collaboration",
            arguments=json.dumps(kw),
            call_id=uid,
            internal_chat_message_metadata_passthrough={"turn_id": ORIGINAL},
        )

    child = [event("task_complete", 3, turn_id=REVIEW, last_agent_message=marker)]
    history = [
        call(
            "followup_task",
            ASSIGNMENT_ITEM,
            target="/root/other" if outcome == "wrong-target" else "/root/reviewer",
            message="wrong" if outcome == "wrong-assignment" else nr.assignment(cycle),
        ),
        entry("function_call_output", call_id=ASSIGNMENT_ITEM, output=""),
    ]
    if protected:
        # Synthetic framing only. No secret, ciphertext or replayable message.
        assignment = history[0]["payload"]
        history[0]["timestamp"] = 1
        body = json.loads(assignment["arguments"])
        body["message"] = "gAAAA" + "A" * 95
        if outcome == "malformed-body":
            body["message"] += "!"
        if outcome == "bad-prefix":
            body["message"] = "gAAAA"
        if outcome == "extra-field":
            body["other"] = 1
        assignment["arguments"] = json.dumps(body)
        assert not nr.matches_assignment(assignment, box.job_returns.grant, ASSIGNMENT_ITEM)
        if outcome == "duplicate-key":
            assignment["arguments"] = '{"target":"/root/other",' + assignment["arguments"][1:]
        child[:0] = [
            event(
                "task_started",
                0 if outcome == "early-child" else 2,
                turn_id=REVIEW,
                root_turn_id="old" if outcome == "foreign-origin" else ORIGINAL,
            ),
            entry(
                "agent_message",
                author="/other" if outcome == "wrong-sender" else "/root",
                recipient="/root/reviewer",
                internal_chat_message_metadata_passthrough={
                    "turn_id": "old" if outcome == "copied-input" else REVIEW
                },
            ),
            entry("custom_tool_call", name="exec", namespace="functions", call_id="timer"),
            entry(
                "custom_tool_call_output", call_id="old" if outcome == "stale-output" else "timer"
            ),
            entry("message", role="assistant"),
        ]
        for item in child[1:-1]:
            item["timestamp"] = 2
        if continuations:
            yield_timer(child, cycle, continuations, outcome, entry)
            if visible:
                body["message"] = nr.assignment(cycle)
                assignment["arguments"] = json.dumps(body)
        if outcome == "late-tool":
            child[2]["timestamp"] = 4
        if outcome == "missing-input":
            child.pop(1)
        if outcome == "no-start":
            child.pop(0)
        if outcome == "missing-timer":
            del child[2:4]
        if outcome == "extra-tool":
            child.insert(2, child[2])
        if outcome == "mixed-child":
            child.insert(2, event("turn_aborted", turn_id=REVIEW))
        if outcome == "second-input":
            child.insert(1, child[1])
    if mode == "native":
        history.extend(
            [
                event("task_complete", 2, turn_id=ORIGINAL),
                event("task_started", turn_id=active, root_turn_id=ORIGINAL),
            ]
        )
    else:
        if outcome == "absent":
            history.pop(0)
        elif outcome == "redacted":
            history[0] = entry("reasoning")
        elif outcome == "opaque":
            history[0]["payload"]["arguments"] = "opaque"
        elif outcome == "missing-turn":
            history[0]["payload"]["internal_chat_message_metadata_passthrough"] = None
        output = {
            "completed": '{"message":"Wait completed.","timed_out":false}',
            "conflict": '{"timed_out":true,"timed_out":false}',
            "duplicate": '{"timed_out":false,"timed_out":false}',
            "timeout": '{"timed_out":true}',
            "not-bool": '{"timed_out":0}',
            "extra": '{"timed_out":false,"error":"interrupted"}',
            "bad-message": '{"timed_out":false,"message":"Canceled"}',
            "malformed": "{",
            "non-object": "[]",
        }.get(outcome, '{"timed_out":false}')
        wait_id = {"empty-ids": "", "reused-id": ASSIGNMENT_ITEM}.get(outcome, "wait")
        mailbox = call("wait_agent", wait_id, timeout_ms=125000)
        receipt = entry(
            "function_call_output",
            call_id="other" if outcome == "wrong-id" else wait_id,
            output=output,
        )
        if outcome == "missing-ids":
            del mailbox["payload"]["call_id"], receipt["payload"]["call_id"]
        if outcome == "mail-turn":
            mailbox["payload"]["internal_chat_message_metadata_passthrough"]["turn_id"] = "other"
        history.extend([mailbox, receipt])
    history.append(
        entry(
            "agent_message",
            author="/root/other" if outcome == "other" else "/root/reviewer",
            recipient="/root",
            internal_chat_message_metadata_passthrough={"turn_id": active},
            content=[
                dict(
                    type="input_text",
                    text="Message Type: FINAL_ANSWER\nTask name: /root\nSender: /root/reviewer\nPayload:\n"
                    + marker,
                )
            ],
        )
    )
    if outcome == "duplicate-final":
        history.append(history[-1])
    if outcome in {"input", "progress"}:
        history.append(entry("message", role="user" if outcome == "input" else "assistant"))
    data = (
        {"session_id": int(HANDLE)}
        if status == "running"
        else {"exit_code": int(status == "failed")}
    )
    history.extend(
        [
            entry(
                "custom_tool_call",
                name="exec",
                call_id="poll",
                input=native_poll.source("9" if outcome == "wrong-poll" else HANDLE),
            ),
            entry(
                "custom_tool_call_output",
                call_id="poll",
                output=[
                    dict(
                        type="input_text",
                        text="Script completed\nWall time 0.01 seconds\nOutput:\n",
                    ),
                    dict(type="input_text", text=json.dumps(dict(data, output="private"))),
                ],
            ),
        ]
    )

    def frame(state):
        return entry(
            "message",
            role="developer",
            internal_chat_message_metadata_passthrough={
                "turn_id": "old" if outcome == "wrong-frame-turn" else active
            },
            content=[dict(type="input_text", text=f"<command_sessions>{state}</command_sessions>")],
        )

    before = frame(
        "exited; poll to collect " + ("99999" if outcome == "foreign-session" else HANDLE)
    )
    if outcome == "other-instruction":
        before["payload"]["content"][0]["text"] += "more"
    position = -3 if (mode == "native") != (outcome == "misplaced-frame") else -2
    history.insert(position, before)
    if outcome == "extra-frame":
        history.insert(-2, before)
    history.append(
        frame("running " + HANDLE if status == "running" or outcome == "after-poll" else "none")
    )
    args = report if outcome != "wrong-report" else dict(report, cycle="other")
    history.append(
        entry(
            "custom_tool_call",
            namespace="functions",
            name="exec",
            call_id="report",
            input="const r = await tools.harness_wait("
            + json.dumps(args)
            + "); text(JSON.stringify(r));",
        )
    )
    if protected:
        poll, output, _, wrapped = (e["payload"] for e in history[-4:])
        endings = {"extra-lf": "\n\n", "crlf": "\r\n", "extra-code": "\ntext(1);\n"}
        poll["input"] += endings.get(outcome, "\n")
        wrapped["input"] += (
            endings.get(outcome.removeprefix("report-"), "\n")
            if outcome.startswith("report-")
            else "\n"
        )
        if outcome in {"wrong-poll-turn", "wrong-output-turn"}:
            wrong = poll if outcome == "wrong-poll-turn" else output
            wrong["internal_chat_message_metadata_passthrough"] = {"turn_id": "other"}
        if outcome == "changed-status":
            output["output"][1]["text"] = '{"output":"private","exit_code":1}'
        if outcome == "duplicate-result-key":
            output["output"][1]["text"] = '{"output":"private","exit_code":1,"exit_code":0}'
        if outcome == "duplicate-report-key":
            wrapped["input"] = wrapped["input"].replace('{"action"', '{"action":"close","action"')
        if outcome == "changed-receipt":
            with box.connect() as db:
                db.execute("UPDATE waits SET push_receipt='{}'")
    history.insert(0, event("task_started", 1, turn_id=ORIGINAL, root_turn_id=ORIGINAL))
    if outcome == "duplicate-assignment":
        history.insert(1, history[1])
    if outcome == "wrong-start":
        history[0]["payload"]["turn_id"] = "other"
    if outcome == "copied":
        child[-1]["payload"]["turn_id"] = "earlier"
    if case:
        # Parent and reviewer are indexed separately. Keep both streams ordered
        # for late-final so only the cross-thread comparison can catch it.
        def stamp(second):
            return f"2026-01-01T00:00:{second:02d}.000Z"

        for item, second in zip(history, [0, 1, 2, 3, 10, 11, 12, 13, 14, 15, 16], strict=True):
            item["timestamp"] = stamp(second)
        seconds = [3, 3, 4, 9, 9, 10] if protected else [10]
        for item, second in zip(child, seconds, strict=True):
            item["timestamp"] = stamp(second)
        if case == "late-final":
            child[-1]["timestamp"] = stamp(17)
        if case == "after-wake":
            child[-1]["timestamp"] = stamp(11)
        if case == "equal":
            for item in history[4:]:
                item["timestamp"] = stamp(10)
        if case == "missing-time":
            del history[-4]["timestamp"]
        if case.startswith("early-"):
            delivery = 6 if mode == "native" else 5
            index = {
                "early-delivery": delivery,
                "early-poll": -4,
                "early-output": -3,
                "early-report": -1,
            }[case]
            history[index]["timestamp"] = stamp(9)
        result_block = history[-3]["payload"]["output"][1]
        observed = json.loads(result_block["text"])
        observed.update(chunk_id="1", wall_time_seconds=0.1, original_token_count=3)
        if case == "conflicting-error":
            observed["error"] = "interrupted"
        if case == "conflicting-timeout":
            observed["timed_out"] = True
        if case == "conflicting-status":
            observed["status"] = "running"
        result_block["text"] = json.dumps(observed)
    home = tmp_path.resolve() / "native-index"
    indexed_returns(home, history, child)
    monkeypatch.setenv("CODEX_HOME", str(home))
    items = [
        dict(type="subAgentActivity", kind=k, agentThreadId=REVIEWER, id=i)
        for k, i in [("interacted", ASSIGNMENT_ITEM), ("completed", "subagent-completed-" + REVIEW)]
    ]
    if outcome == "missing":
        items.pop()
    if outcome in {"duplicate-interaction", "duplicate-completion"}:
        items.insert(0, items[int(outcome == "duplicate-completion")])
    if outcome == "wrong-actor":
        items[0]["agentThreadId"] = ROOT
    turns = [
        dict(
            id=active,
            status="inProgress",
            items=[] if mode == "native" else items,
            rootTurnId=ORIGINAL,
        )
    ]
    if mode == "native":
        turns.append(dict(id=ORIGINAL, status="completed", items=items))
    t._request = lambda m, p: {"data": turns}

    def invoke(arguments):
        return box.tool(dict(tool=TOOL, threadId=ROOT, turnId=active, arguments=arguments))

    with box.connect() as db:
        seat = db.execute("SELECT * FROM generations").fetchone()
        view = hybrid.view(box.spec, db, seat)
        assert view["effective"] == mode and view["owner"] == "reviewer"
        assert not any(v in json.dumps(view) for v in (ROOT, REVIEWER, cycle))
        pending_receipt = waits.packet(db, cycle)["push_receipt"]
    response = invoke(report)
    expected = outcome == status and case in (None, "ordered", "equal")
    assert response["success"] == expected, response
    assert not invoke(report)["success"]
    with box.connect() as db:
        row = waits.packet(db, cycle)
        assert row["checked"] == 1 and row["pushed"] == int(response["success"])
        assert "private" not in str(row["inspection"])
        assert (row["phase"] == "closed") == response["success"]
        if not response["success"]:
            assert row["phase"] == "final-pending" and not row["inspection"]
            assert row["owner"] == REVIEWER and not row["transfer_allowed"]
            assert row["push_receipt"] == pending_receipt
    if status == "running":
        again = result(invoke(dict(action="prepare", handle=HANDLE, due_in_seconds=10)))
        assert again["cycle"] != cycle and again["due_ns"] == now[0] + 10**10
    assert not t.submissions
