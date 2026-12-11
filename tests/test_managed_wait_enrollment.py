import json
import subprocess

import pytest

from harness import launch, managed, managed_delegation, return_clock, store, waits
from harness.cli import main
from harness.discovery import deployment_for, discover
from harness.managed_wait import TOOL

ROOT = "8a877cd6-e351-414c-879d-e093335b0c31"
REVIEWER = "4dfbe1bb-9af7-4357-ae00-4052125c5af4"
ORIGINAL = "original-root-turn"
REVIEW = "reviewer-assignment-turn"
HANDLE = "482"
COMMAND_ITEM = "original-background-command"
ASSIGNMENT_ITEM = "one-direct-assignment"


@pytest.fixture
def project(tmp_path, monkeypatch, capsys):
    worktree = tmp_path / "project"
    subprocess.run(["git", "init", "-q", worktree], check=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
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
