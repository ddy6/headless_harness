import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Thread

import pytest

from harness import dashboard_terminal, install, launch, managed, store
from harness import terminal_open as opener
from harness.cli import main
from harness.discovery import deployment_for, discover

PANE = opener._pane("84|$0|%0|123|/dev/ttys010|0\n")


class Tmux:
    def __init__(self):
        self.sessions = {}
        self.creates = []
        self.clients = 0
        self.attaches = []

    def create(self, repo, alias, ticket):
        self.creates.append(ticket)
        self.sessions[ticket["session"]] = PANE
        return PANE

    def find(self, session):
        return self.sessions.get(session)

    def attached(self, pane):
        assert pane == PANE
        return self.clients > 0

    def attach(self, pane, session, *, unattached=False):
        assert pane == PANE and unattached and not self.clients
        self.attaches.append(session)


@pytest.fixture
def fixture(tmp_path, monkeypatch, capsys):
    path = tmp_path / "project"
    subprocess.run(["git", "init", "-q", path], check=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(path)
    assert main(["init", "--json"]) == 0
    capsys.readouterr()
    repo = discover(path)
    deployment = deployment_for(repo)
    tmux = Tmux()
    presented = []
    monkeypatch.setattr(
        launch.host,
        "host_report",
        lambda: {
            "cli_path": "/fixture/codex",
            "cli_version": "fixture",
            "native_launch_available": True,
        },
    )
    monkeypatch.setattr(managed, "availability", lambda report: None)
    monkeypatch.setattr(dashboard_terminal, "_require_terminal", lambda: None)
    monkeypatch.setattr(dashboard_terminal, "_show", lambda *args: presented.append(args))
    monkeypatch.setattr(opener, "_Tmux", lambda deploy: tmux)
    monkeypatch.setattr(opener, "_wait_boot", lambda *args: None)
    monkeypatch.setattr(os, "isatty", lambda fd: True)
    return repo, deployment, tmux, presented


def reserve(repo, deployment, endpoint=None, *, worktree=None):
    with store.connect(deployment.directory, deployment.id) as db:
        reservation = store.reserve_launch(
            db,
            "engine",
            expected_epoch=0,
            config_digest="fixture",
            role_revision="fixture",
            worktree=str(worktree or repo.worktree),
        )
        store.launch_attempt(db, reservation)
        if endpoint:
            store.commit_binding(
                db,
                reservation,
                parent="fixture-native",
                endpoint=endpoint,
                policy={"profile": ":read-only"},
                children=[],
            )
    return reservation


def state(deployment):
    directory = deployment.directory / "terminal-open" / "engine"
    return directory, opener._read(directory / "current.json")


def proof(directory, ticket, writer=None):
    token = ticket["token"]
    opener._write(
        directory / f"{token}.worker",
        {
            "token": token,
            "pid": PANE["pid"],
            "tty": PANE["tty"],
            "writer": writer,
        },
    )
    return opener._operation(directory / f"{token}.lock")


def test_read_only_description_and_stale_configuration(fixture):
    repo, deployment, tmux, windows = fixture
    choice = dashboard_terminal.describe(repo, "engine")
    assert choice["action"] == "launch"
    assert choice["details"] == {
        "Worktree": str(repo.worktree),
        "Generation": "New",
        "Model": "gpt-6.2-sol",
        "Effort": "xhigh",
        "Workspace access": "read-only",
    }
    assert not (deployment.directory / "terminal-open").exists()
    manifest = repo.worktree / ".harness/team.toml"
    manifest.write_text(manifest.read_text().replace('effort = "xhigh"', 'effort = "high"', 1))
    with pytest.raises(store.StateConflict, match="confirmed terminal action changed"):
        dashboard_terminal.perform(repo, "engine", choice["pin"])
    assert tmux.creates == windows == []
    assert state(deployment)[1] is None


def test_foreign_deployment_pin_and_unknown_seat(fixture, tmp_path, monkeypatch):
    repo, deployment, tmux, windows = fixture
    pin = dashboard_terminal.describe(repo, "engine")["pin"]
    assert dashboard_terminal.describe(repo, "unknown")["action"] is None
    foreign = tmp_path / "foreign"
    subprocess.run(["git", "init", "-q", foreign], check=True)
    monkeypatch.chdir(foreign)
    assert main(["init", "--json"]) == 0
    with pytest.raises(store.StateConflict, match="deployment or seat changed"):
        dashboard_terminal.perform(discover(foreign), "engine", pin)
    assert tmux.creates == windows == []
    assert not (deployment.directory / "terminal-open").exists()


def test_slow_cli_open_serializes_dashboard_confirmation(fixture, monkeypatch):
    repo, _, tmux, windows = fixture
    pin = dashboard_terminal.describe(repo, "engine")["pin"]
    started, release = Event(), Event()
    create = tmux.create
    result = []

    def slow(*args):
        started.set()
        assert release.wait(5)
        return create(*args)

    monkeypatch.setattr(tmux, "create", slow)
    cli = Thread(target=lambda: result.append(opener.open_terminal(repo, "engine", detach=True)))
    cli.start()
    try:
        assert started.wait(5)
        with pytest.raises(store.StateConflict, match="Another opener"):
            dashboard_terminal.perform(repo, "engine", pin)
    finally:
        release.set()
        cli.join(5)
    assert len(result) == len(tmux.creates) == 1 and windows == []


def test_new_pane_can_attach_before_adoption_and_window_request_is_consumed(fixture):
    repo, deployment, tmux, windows = fixture
    pin = dashboard_terminal.describe(repo, "engine")["pin"]
    result = dashboard_terminal.perform(repo, "engine", pin)
    assert result["terminal"] == {"mode": "tmux", "disposition": "launch", "window": "requested"}
    directory, ticket = state(deployment)
    assert ticket["expected_config"] == pin["configuration"]
    assert len(tmux.creates) == len(windows) == 1
    request = windows[0][3]
    with proof(directory, ticket):
        opener._attach_window(repo, deployment, "engine", directory, request)
        with pytest.raises(store.StateConflict, match="already used"):
            opener._attach_window(repo, deployment, "engine", directory, request)
    assert tmux.attaches == [ticket["session"]]
    assert opener._read(directory / "window.json")["phase"] == "finished"


def test_open_loss_preserves_one_pane_and_window(fixture, monkeypatch):
    repo, deployment, tmux, windows = fixture
    pin = dashboard_terminal.describe(repo, "engine")["pin"]

    def unknown(*args):
        windows.append(args)
        raise store.UnresolvedEffect("Window acknowledgement missing")

    monkeypatch.setattr(dashboard_terminal, "_show", unknown)
    with pytest.raises(store.UnresolvedEffect, match="acknowledgement missing"):
        dashboard_terminal.perform(repo, "engine", pin)
    directory, prior = state(deployment)
    with pytest.raises(store.UnresolvedEffect, match="unverified"):
        dashboard_terminal.perform(repo, "engine", pin)
    assert state(deployment)[1] == prior and len(tmux.creates) == len(windows) == 1
    assert opener._read(directory / "window.json")["phase"] == "queued"


def test_attached_owner_and_stale_pane_do_not_open_another_client(fixture):
    repo, deployment, tmux, windows = fixture
    opener.open_terminal(repo, "engine", detach=True)
    endpoint = managed.ENDPOINT_PREFIX + "/tmp/fixture"
    reservation = reserve(repo, deployment, endpoint)
    directory, ticket = state(deployment)
    writer = {
        "lineage": reservation["lineage"],
        "epoch": 1,
        "thread": "fixture-native",
        "endpoint": endpoint,
    }
    with (
        proof(directory, ticket, writer),
        managed.seat_lock(deployment.directory, reservation["lineage"]),
    ):
        choice = dashboard_terminal.describe(repo, "engine")
        assert choice["action"] == "reattach"
        tmux.clients = 1
        assert "already attached" in dashboard_terminal.describe(repo, "engine")["reason"]
        with pytest.raises(store.StateConflict, match="already attached"):
            dashboard_terminal.perform(repo, "engine", choice["pin"])
        tmux.clients = 0
        result = dashboard_terminal.perform(repo, "engine", choice["pin"])
        assert result["terminal"]["disposition"] == "reattach"
        tmux.sessions[ticket["session"]] = {**PANE, "pid": "777"}
        with pytest.raises(store.UnresolvedEffect, match="original tmux pane"):
            opener._attach_window(repo, deployment, "engine", directory, windows[0][3])
    assert len(tmux.creates) == len(windows) == 1 and tmux.attaches == []


def test_resume_only_exact_disconnected_generation(fixture, monkeypatch):
    repo, deployment, tmux, _ = fixture
    reservation = reserve(repo, deployment, managed.DISCONNECTED)
    choice = dashboard_terminal.describe(repo, "engine")
    assert (
        choice["action"] == "resume" and reservation["lineage"] in choice["details"]["Generation"]
    )
    result = dashboard_terminal.perform(repo, "engine", choice["pin"])
    assert result["terminal"]["disposition"] == "resume"
    directory, ticket = state(deployment)
    monkeypatch.setattr(os, "ttyname", lambda fd: PANE["tty"])
    monkeypatch.setattr(launch, "resume_managed", lambda *args, **kwargs: kwargs)
    forwarded = opener._run_worker(repo, deployment, "engine", directory, ticket["token"])
    assert forwarded["expected_generation"] == [reservation["lineage"], 1, "fixture-native"]
    assert forwarded["expected_target"] == choice["pin"]["target"]
    assert len(tmux.creates) == 1


def test_unowned_foreground_and_outside_worktree_are_held(fixture, tmp_path):
    repo, deployment, tmux, windows = fixture
    other = tmp_path / "other"
    subprocess.run(["git", "init", "-q", other], check=True)
    reservation = reserve(repo, deployment, managed.DISCONNECTED, worktree=other)
    assert "worktree no longer matches" in dashboard_terminal.describe(repo, "engine")["reason"]
    with managed.seat_lock(deployment.directory, reservation["lineage"]):
        assert "writer already owns" in dashboard_terminal.describe(repo, "engine")["reason"]
    assert tmux.creates == windows == []


def test_worker_uses_exact_live_compile_before_reserving(fixture, monkeypatch):
    repo, deployment, _, _ = fixture
    choice = dashboard_terminal.describe(repo, "engine")
    dashboard_terminal.perform(repo, "engine", choice["pin"])
    directory, ticket = state(deployment)
    monkeypatch.setattr(os, "ttyname", lambda fd: PANE["tty"])
    manifest = repo.worktree / ".harness/team.toml"
    manifest.write_text(manifest.read_text().replace('effort = "xhigh"', 'effort = "high"', 1))
    with pytest.raises(store.StateConflict, match="confirmed launch settings or seat changed"):
        opener._run_worker(repo, deployment, "engine", directory, ticket["token"])
    with store.connect(deployment.directory, deployment.id, readonly=True) as db:
        assert store.seats(db) == []


def test_worker_rechecks_snapshot_after_a_concurrent_managed_edit(fixture, monkeypatch):
    repo, deployment, _, _ = fixture
    choice = dashboard_terminal.describe(repo, "engine")
    dashboard_terminal.perform(repo, "engine", choice["pin"])
    directory, ticket = state(deployment)
    monkeypatch.setattr(os, "ttyname", lambda fd: PANE["tty"])
    original_report = launch.host.host_report
    read, release = Event(), Event()

    def pause_after_initial_read():
        read.set()
        assert release.wait(5)
        return original_report()

    monkeypatch.setattr(launch.host, "host_report", pause_after_initial_read)
    monkeypatch.setattr(managed, "run", lambda *a, **kw: pytest.fail("stale native turn"))
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(
            opener._run_worker, repo, deployment, "engine", directory, ticket["token"]
        )
        try:
            assert read.wait(5)
            config_dir = repo.worktree / ".harness"
            with install.locked_directory(config_dir, create=False):
                path = config_dir / "team.toml"
                install.replace_file(
                    path, path.read_text().replace('effort = "xhigh"', 'effort = "high"', 1)
                )
        finally:
            release.set()
        with pytest.raises(store.StateConflict, match="confirmed launch settings or seat changed"):
            running.result(timeout=5)
    with store.connect(deployment.directory, deployment.id, readonly=True) as db:
        assert store.seats(db) == []
