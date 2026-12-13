import io
import json
import os
import subprocess
import sys
from pathlib import Path
from threading import Event, Thread

import pytest
from test_dashboard_terminal import fixture as fixture
from test_dashboard_terminal import proof, reserve, state
from test_discovery import add_commit, git
from test_maintenance import retire

import harness
from harness import control_stdio, dashboard_terminal, launch, mail, managed, store, teams
from harness import terminal_open as opener
from harness.cli import main
from harness.confirmations import Confirmations


def request(operation, identifier, **fields):
    return {"schema": 1, "id": identifier, "op": operation, **fields}


def frame(value):
    return (json.dumps(value) + "\n").encode("ascii")


def reply(session, operation, identifier, **fields):
    result = session.handle(request(operation, identifier, **fields))
    assert (result["schema"], result["id"], result["op"]) == (1, identifier, operation)
    return result["result"] if result["ok"] else result["error"]


def negotiated():
    session = control_stdio.Session(host_problem="Fixture host disabled")
    # Host capability probing belongs to the real subprocess test. This fixture controls the opener.
    hello = reply(session, "hello", "1")
    assert hello == {
        "protocol": 1,
        "cli_version": harness.__version__,
        "terminal_actions": [],
        "reason": "Fixture host disabled",
    }
    session.host_problem = None
    return session


def preview(session, repo, deployment, identifier="2", **overrides):
    fields = {
        "deployment": deployment.id,
        "worktree_key": teams.worktree_key(repo.worktree),
        "seat": "engine",
    } | overrides
    return reply(session, "preview-terminal", identifier, **fields)


def test_stdio_entry_point_negotiates_then_correlates_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "unused-state"))
    env = {**os.environ, "PYTHONPATH": str(Path(harness.__file__).resolve().parents[1])}
    requests = [
        request("confirm", "before", ticket="no-ticket"),
        request("hello", "schema", schema=True),
        request("hello", "extra", shell="forbidden"),
        request("hello", "hello"),
        request("hello", "hello"),
        request("hello", "again"),
        request(
            "preview-terminal", "arbitrary", deployment="d", worktree_key="w", seat="../engine"
        ),
        request(
            "preview-terminal",
            "access",
            deployment="d",
            worktree_key="w",
            seat="engine",
            access=None,
        ),
        request("exec", "exec"),
    ]
    completed = subprocess.run(
        [sys.executable, "-m", "harness.cli", "teams", "control", "--stdio"],
        cwd=tmp_path,
        env=env,
        input=b"".join(map(frame, requests)),
        capture_output=True,
        check=True,
        timeout=12,
    )
    responses = [json.loads(line) for line in completed.stdout.splitlines()]
    assert len(responses) == len(requests) and completed.stderr == b""
    for sent, observed in zip(requests, responses, strict=True):
        assert (observed["schema"], observed["id"], observed["op"]) == (1, sent["id"], sent["op"])
    hello = responses.pop(3)
    assert hello["ok"] and hello["result"]["protocol"] == 1
    assert hello["result"]["cli_version"] == harness.__version__
    assert set(hello["result"]["terminal_actions"]) <= {"launch", "reattach", "resume"}
    assert all(not item["ok"] and item["error"]["category"] == "validation" for item in responses)
    assert not (tmp_path / "unused-state").exists()


@pytest.mark.parametrize(
    "bad",
    [
        b"\xff\n",
        b"{}\n",
        b"{\n",
        b"true\n",
        b'{"id":"a","id":"b"}\n',
        b"x" * control_stdio.MAX_LINE + b"\n",
    ],
)
def test_untrustworthy_frames_close_before_next_request(bad):
    stream, output = io.BytesIO(bad + frame(request("hello", "good"))), io.BytesIO()
    session = control_stdio.Session(host_problem="fixture")
    control_stdio._stream(stream, output, session)
    assert output.getvalue() == b"" and not session.negotiated


def test_exact_frame_limit_and_unterminated_input():
    line = frame(request("hello", "hello"))
    limit = line[:-1] + b" " * (control_stdio.MAX_LINE - len(line)) + b"\n"
    incomplete = frame(request("confirm", "incomplete", ticket="fixture"))[:-1]
    output = io.BytesIO()
    control_stdio._stream(
        io.BytesIO(limit + incomplete), output, control_stdio.Session(host_problem="fixture")
    )
    [response] = output.getvalue().splitlines()
    assert json.loads(response)["result"]["protocol"] == 1


@pytest.mark.parametrize(
    ("terminal", "tmux", "managed_supported", "actions"),
    [
        (False, False, False, []),
        (True, False, True, []),
        (True, True, False, ["reattach"]),
        (True, True, True, ["launch", "reattach", "resume"]),
    ],
)
def test_hello_reports_partial_or_missing_capability(
    monkeypatch, terminal, tmux, managed_supported, actions
):
    def require_terminal():
        if not terminal:
            raise launch.LaunchUnavailable("Terminal unavailable on this host.")

    monkeypatch.setattr(dashboard_terminal, "_require_terminal", require_terminal)
    monkeypatch.setattr(
        dashboard_terminal.shutil,
        "which",
        lambda name: "/fixture/tmux" if tmux and name == "tmux" else None,
    )
    monkeypatch.setattr(dashboard_terminal.host, "host_report", lambda: {})
    monkeypatch.setattr(
        managed, "availability", lambda _: None if managed_supported else "unsupported"
    )
    hello = reply(control_stdio.Session(), "hello", "hello")
    assert hello["terminal_actions"] == actions
    assert (hello["reason"] is None) == (len(actions) == 3)


def test_preview_is_read_only_and_receipt_replays_without_private_pin(fixture):
    repo, deployment, tmux, windows = fixture
    one, two = negotiated(), negotiated()
    offer = preview(one, repo, deployment, access="read-only")
    assert offer["expires_in_seconds"] == 120
    assert offer["proposal"]["candidate_build"]["launcher"] == "/fixture/codex"
    assert offer["proposal"] == {
        "candidate_build": offer["proposal"]["candidate_build"],
        "deployment": deployment.id,
        "worktree_key": teams.worktree_key(repo.worktree),
        "team": "local-dev",
        "seat": "engine",
        "configuration_worktree": str(repo.worktree),
        "target_worktree": str(repo.worktree),
        "action": "launch",
        "role": "engineer",
        "model": "gpt-6.2-sol",
        "effort": "xhigh",
        "access": "read-only",
        "wait_summary": "WAIT manual → manual · parent · command · idle · Keep the original handle for manual inspection.",
        "graph_enrollment": "off",
        "graph_revision": None,
        "generation": {"state": "new", "lineage": None, "thread": None, "epoch": None},
        "previous_generation": None,
    }
    assert not (deployment.directory / "terminal-open").exists()
    assert reply(two, "confirm", "2", ticket=offer["ticket"])["category"] == "conflict"
    assert not tmux.creates and not windows
    receipt = reply(one, "confirm", "3", ticket=offer["ticket"])
    assert receipt["state"] == "window_requested" and receipt["category"] is None
    assert receipt["proposal"] == offer["proposal"]
    assert reply(one, "confirm", "4", ticket=offer["ticket"]) == receipt
    assert len(tmux.creates) == len(windows) == 1
    _, attempt = state(deployment)
    assert attempt["token"] not in json.dumps(receipt) and windows[0][3] not in json.dumps(receipt)
    assert receipt["receipt_reference"] == "window:" + store.fingerprint(windows[0][3])


def test_reattach_reviews_only_current_writer_capability_and_rechecks_on_confirm(fixture):
    repo, deployment, tmux, windows = fixture
    opener.open_terminal(repo, "engine", detach=True)
    endpoint = managed.ENDPOINT_PREFIX + "/tmp/fixture"
    owner = reserve(repo, deployment, endpoint, spec={"wait_policy": "auto"})
    directory, ticket = state(deployment)
    lineage = owner["lineage"]
    writer = dict(lineage=lineage, epoch=1, thread="fixture-native", endpoint=endpoint)

    def observe(address, mode):
        with store.connect(deployment.directory, deployment.id) as db, store.transaction(db):
            store.event(
                db,
                "wait-capability",
                lineage,
                1,
                {"endpoint": store.fingerprint(address), "mode": mode},
            )

    with proof(directory, ticket, writer), managed.seat_lock(deployment.directory, lineage):
        observe(endpoint + "-old", "native")
        session = negotiated()
        prior = preview(session, repo, deployment)
        assert "awaiting verified writer" in prior["proposal"]["wait_summary"]
        observe(endpoint, "native")
        live = preview(session, repo, deployment, "3")
        proposal = live["proposal"]
        assert proposal["action"] == "reattach"
        assert proposal["wait_summary"] == (
            "WAIT auto → native · parent · command · idle · "
            "Use one bounded call. Verify the reviewer at WAIT preparation."
        )
        assert (
            proposal["wait_summary"]
            == dashboard_terminal.describe(repo, "engine")["details"]["WAIT"]
        )
        assert endpoint not in json.dumps(proposal)
        with store.connect(deployment.directory, deployment.id, readonly=True) as db:
            assert not store.pending_returns(db)
        observe(endpoint, "open")
        receipt = reply(session, "confirm", "4", ticket=live["ticket"])
        assert receipt["state"] == "refused" and receipt["proposal"] == proposal
        assert (
            "WAIT auto → open"
            in preview(session, repo, deployment, "5")["proposal"]["wait_summary"]
        )
        assert len(tmux.creates) == 1 and not windows


def test_stale_configuration_refusal_is_cached_for_original_proposal(fixture):
    repo, deployment, tmux, windows = fixture
    session = negotiated()
    offer = preview(session, repo, deployment)
    path = repo.worktree / ".harness/team.toml"
    original = path.read_bytes()
    path.write_bytes(original + b"\n# Changed after preview\n")
    receipt = reply(session, "confirm", "3", ticket=offer["ticket"])
    assert (receipt["state"], receipt["category"]) == ("refused", "conflict")
    assert receipt["proposal"] == offer["proposal"]
    path.write_bytes(original)
    assert reply(session, "confirm", "4", ticket=offer["ticket"]) == receipt
    assert tmux.creates == windows == []


@pytest.mark.parametrize(
    ("error", "category", "state"),
    [
        (
            dashboard_terminal.TerminalControlError("validation", "Invalid access."),
            "validation",
            "refused",
        ),
        (launch.LaunchUnavailable("Unsupported host."), "unavailable", "refused"),
        (store.StateConflict("Original owner changed."), "conflict", "refused"),
        (store.UnresolvedEffect("Original terminal is unverified."), "unresolved", "unresolved"),
        (ValueError("Private exception details"), "unresolved", "unresolved"),
    ],
)
def test_typed_receipts_cache_each_refusal_and_uncertainty(
    fixture, monkeypatch, error, category, state
):
    repo, deployment, _, _ = fixture
    session = negotiated()
    offer = preview(session, repo, deployment)
    invocations = []

    def fail(*args):
        invocations.append(args)
        raise error

    monkeypatch.setattr(dashboard_terminal, "perform", fail)
    receipt = reply(session, "confirm", "3", ticket=offer["ticket"])
    assert (receipt["state"], receipt["category"]) == (state, category)
    assert "Private" not in receipt["message"]
    assert reply(session, "confirm", "4", ticket=offer["ticket"]) == receipt
    assert len(invocations) == 1


def test_resume_projection_uses_frozen_role_and_reused_alias_refuses(fixture):
    repo, deployment, tmux, windows = fixture
    original = reserve(
        repo, deployment, managed.DISCONNECTED, spec={"role": "old-role", "model": "old-model"}
    )
    session = negotiated()
    offer = preview(session, repo, deployment)
    proposal = offer["proposal"]
    assert proposal["action"] == "resume" and proposal["role"] == "old-role"
    assert proposal["generation"] == {
        "state": "current",
        "lineage": original["lineage"],
        "epoch": 1,
        "thread": "fixture-native",
    }
    assert (
        preview(session, repo, deployment, "override", access="read-only")["category"] == "conflict"
    )
    with store.connect(deployment.directory, deployment.id) as db:
        retire(db, mail.Root(original["lineage"], 1, "fixture-native"))
    new = reserve(repo, deployment)
    assert new["lineage"] != original["lineage"]
    with store.connect(deployment.directory, deployment.id) as db:
        store.record_exec_failure(db, new, OSError("fixture failed exec"))
    receipt = reply(session, "confirm", "3", ticket=offer["ticket"])
    assert receipt["state"] == "refused" and receipt["proposal"] == proposal
    assert tmux.creates == windows == []


def test_lost_acknowledgement_keeps_one_attempt_and_cached_unresolved(fixture, monkeypatch):
    repo, deployment, tmux, windows = fixture
    session = negotiated()
    offer = preview(session, repo, deployment)

    def lose(*args):
        windows.append(args)
        raise OSError("private-unexpected-detail")

    monkeypatch.setattr(dashboard_terminal, "_show", lose)
    receipt = reply(session, "confirm", "3", ticket=offer["ticket"])
    assert (receipt["state"], receipt["category"]) == ("unresolved", "unresolved")
    assert "private-unexpected-detail" not in json.dumps(receipt)
    assert receipt["proposal"] == offer["proposal"]
    assert reply(session, "confirm", "4", ticket=offer["ticket"]) == receipt
    assert len(tmux.creates) == len(windows) == 1
    directory, attempt = state(deployment)
    window = json.loads((directory / "window.json").read_text())
    assert window["phase"] == "queued" and window["ticket"] == attempt["token"]
    assert receipt["receipt_reference"] == "window:" + store.fingerprint(window["id"])
    assert window["id"] not in json.dumps(receipt)


def test_linked_target_moved_after_preview_and_failed_retry_generation(
    fixture, tmp_path, monkeypatch, capsys
):
    repo, deployment, tmux, windows = fixture
    git(repo.worktree, "symbolic-ref", "HEAD", "refs/heads/main")
    add_commit(repo.worktree)
    linked = tmp_path / "linked"
    git(repo.worktree, "worktree", "add", "-q", "--detach", linked)
    monkeypatch.chdir(linked)
    assert main(["init", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["deployment"] == deployment.id
    session = negotiated()
    failed = reserve(repo, deployment)
    with store.connect(deployment.directory, deployment.id) as db:
        store.record_exec_failure(db, failed, OSError("fixture failed exec"))
    offer = preview(session, repo, deployment, worktree_key=teams.worktree_key(linked))
    proposal = offer["proposal"]
    assert (
        proposal["configuration_worktree"] == proposal["target_worktree"] == str(linked.resolve())
    )
    assert proposal["generation"] == {
        "state": "new_epoch",
        "lineage": failed["lineage"],
        "epoch": 2,
        "thread": None,
    }
    assert proposal["previous_generation"] == {
        "state": "current",
        "lineage": failed["lineage"],
        "epoch": 1,
        "thread": None,
    }
    monkeypatch.chdir(tmp_path)
    linked.rename(tmp_path / "moved")
    refused = reply(session, "confirm", "3", ticket=offer["ticket"])
    assert refused["state"] == "refused" and refused["category"] in {"conflict", "unavailable"}
    assert tmux.creates == windows == []


def test_monotonic_expiry_cached_finish_and_bounded_running_claim():
    clock = [0]
    tickets = Confirmations(clock=lambda: clock[0])
    target = ("deployment", "config")
    expired = tickets.offer(target, lambda: pytest.fail("expired ticket executed"), expires_in=120)
    clock[0] = 120
    with pytest.raises(store.StateConflict, match="unavailable"):
        tickets.perform(expired)
    started, finish = Event(), Event()

    def effect():
        started.set()
        assert finish.wait(3)
        return "original"

    running = tickets.offer(target, effect, expires_in=120, progress="running")
    replies = []
    worker = Thread(target=lambda: replies.append(tickets.perform(running)))
    worker.start()
    try:
        assert started.wait(3)
        clock[0] = 241
        assert tickets.perform(running, target=target) == "running"
        second = tickets.offer(target, lambda: "evicted")
        for _ in range(63):
            tickets.offer(target, lambda: "later")
        with pytest.raises(store.StateConflict, match="unavailable"):
            tickets.perform(second)
        assert tickets.perform(running) == "running"
    finally:
        finish.set()
        worker.join(3)
    assert replies == ["original"] and tickets.perform(running) == "original"
