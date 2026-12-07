import json
import os
import subprocess
import sys
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from harness import launch, managed, store
from harness import terminal_open as opener
from harness.cli import main
from harness.discovery import deployment_for, discover

PANE = opener._pane("84|$0|%0|123|/dev/ttys010|0\n")


class Tmux:
    def __init__(self):
        self.created = []
        self.sessions = {}
        self.unknown = False

    def create(self, repo, alias, ticket):
        self.created.append(ticket)
        if self.unknown:
            raise store.UnresolvedEffect("Unknown creation")
        self.sessions[ticket["session"]] = PANE
        return PANE

    def find(self, session):
        return self.sessions.get(session)


@pytest.fixture
def installed(tmp_path, monkeypatch, capsys):
    project = tmp_path / "project"
    subprocess.run(["git", "init", "-q", project], check=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(project)
    assert main(["init", "--json"]) == 0
    capsys.readouterr()
    repo = discover(project)
    deployment = deployment_for(repo)
    tmux = Tmux()
    monkeypatch.setattr(opener, "_Tmux", lambda deploy: tmux)
    monkeypatch.setattr(opener, "_wait_boot", lambda *args: None)
    monkeypatch.setattr(launch, "launch", lambda *args, **kwargs: {"cli_available": True})
    return repo, deployment, tmux


def reserve(deployment, repo, *, endpoint=None, parent="native-writer", spec=None):
    with store.connect(deployment.directory, deployment.id) as db:
        result = store.reserve_launch(
            db,
            "engine",
            expected_epoch=0,
            config_digest="config",
            role_revision="role",
            worktree=str(repo.worktree),
            spec=spec,
        )
        store.launch_attempt(db, result)
        if endpoint is not None:
            store.commit_binding(
                db,
                result,
                parent=parent,
                endpoint=endpoint,
                policy={"profile": ":read-only"},
                children=[],
            )
        return result


def current(deployment):
    directory = deployment.directory / "terminal-open/engine"
    return directory, json.loads((directory / "current.json").read_text())


def test_cli_open_and_duplicate_unverified_start(installed, capsys):
    _, deployment, tmux = installed
    assert main(["open", "engine", "--detach", "--workspace-write", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["terminal"]["disposition"] == "launch"
    directory, ticket = current(deployment)
    assert ticket["options"] == {"workspace_write": True}
    assert (directory / "current.json").stat().st_mode & 0o077 == 0
    assert main(["open", "engine", "--detach", "--json"]) == 5
    assert len(tmux.created) == 1


def test_unknown_create_is_not_retried_or_cleared(installed):
    repo, deployment, tmux = installed
    tmux.unknown = True
    with pytest.raises(store.UnresolvedEffect, match="Unknown creation"):
        opener.open_terminal(repo, "engine", detach=True)
    _, original = current(deployment)
    assert "pane" not in original
    with pytest.raises(store.UnresolvedEffect, match="creation is unresolved"):
        opener.open_terminal(repo, "engine", detach=True)
    assert current(deployment)[1] == original and len(tmux.created) == 1


def test_missing_tmux_explains_explicit_current_terminal_without_recording(tmp_path, monkeypatch):
    monkeypatch.setattr(opener.shutil, "which", lambda name: None)
    with pytest.raises(launch.LaunchUnavailable, match="--foreground"):
        opener._Tmux(tmp_path)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(("lc_all", "no_color"), [(None, None), (None, ""), ("ja_JP.UTF-8", "1")])
def test_tmux_interactive_locale_and_color_follow_the_caller(
    tmp_path, monkeypatch, lc_all, no_color
):
    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    monkeypatch.setenv("LC_CTYPE", "en_US.UTF-8")
    for name, value in (("LC_ALL", lc_all), ("NO_COLOR", no_color)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    monkeypatch.setattr(opener.shutil, "which", lambda binary: "/test/tmux")
    start, attached = [], []

    def run(argv, *, env, **kwargs):
        if "list-panes" in argv:
            assert env["LC_ALL"] == "C"
            return subprocess.CompletedProcess(argv, 1, "", "can't find session: =session\n")
        start.append((argv, env))
        pane = "84|$0|%0|123|/dev/ttys010|0\n"
        return subprocess.CompletedProcess(argv, 0, pane, "")

    def call(argv, *, env):
        attached.append((argv, env))
        return 0

    monkeypatch.setattr(opener.subprocess, "run", run)
    monkeypatch.setattr(opener.subprocess, "call", call)
    tmux = opener._Tmux(SimpleNamespace(id="deployment"))
    assert tmux.find("session") is None
    repo = SimpleNamespace(worktree=tmp_path)
    assert tmux.create(repo, "engine", {"session": "session", "token": "token"}) == PANE
    tmux.attach(PANE, "session")

    ((create_args, create_env),) = start
    ((attach_args, attach_env),) = attached
    for env in (create_env, attach_env):
        assert env.get("LC_ALL") == lc_all
        assert env["LANG"] == "de_DE.UTF-8"
        assert env["LC_CTYPE"] == "en_US.UTF-8"
        assert env.get("NO_COLOR") == no_color
    assert "attach-session -t =session" in attach_args
    worker_env = ["/usr/bin/env"]
    if lc_all is None:
        worker_env.extend(("-u", "LC_ALL"))
    if no_color is None:
        worker_env.extend(("-u", "NO_COLOR"))
    if lc_all is not None:
        worker_env.append(f"LC_ALL={lc_all}")
    worker_env.extend(("LC_CTYPE=en_US.UTF-8", "LANG=de_DE.UTF-8"))
    if no_color is not None:
        worker_env.append(f"NO_COLOR={no_color}")
    first = create_args.index("/usr/bin/env")
    assert create_args[first : create_args.index(sys.executable, first)] == worker_env


def test_two_openers_do_not_create_competing_panes(installed, monkeypatch):
    repo, _, tmux = installed
    started, release = Event(), Event()
    create = tmux.create

    def first(*args):
        started.set()
        assert release.wait(4)
        return create(*args)

    monkeypatch.setattr(tmux, "create", first)
    result = []
    worker = Thread(target=lambda: result.append(opener.open_terminal(repo, "engine", detach=True)))
    worker.start()
    try:
        assert started.wait(4)
        with pytest.raises(store.StateConflict, match="Another opener"):
            opener.open_terminal(repo, "engine", detach=True)
    finally:
        release.set()
        worker.join(4)
    assert not worker.is_alive() and len(result) == len(tmux.created) == 1


def test_live_reattach_joins_writer_worker_and_same_pane(installed):
    repo, deployment, tmux = installed
    opener.open_terminal(repo, "engine", detach=True)
    directory, ticket = current(deployment)
    endpoint = "managed-mail:/tmp/exact-fixture"
    reservation = reserve(deployment, repo, endpoint=endpoint)
    token = ticket["token"]
    writer = {
        "lineage": reservation["lineage"],
        "epoch": 1,
        "thread": "native-writer",
        "endpoint": endpoint,
    }
    opener._write(
        directory / f"{token}.worker",
        {"token": token, "pid": PANE["pid"], "tty": PANE["tty"], "writer": writer},
    )
    with (
        opener._operation(directory / f"{token}.lock"),
        managed.seat_lock(deployment.directory, reservation["lineage"]),
    ):
        result = opener.open_terminal(repo, "engine", detach=True)
        assert result["terminal"]["disposition"] == "reattach"
        tmux.sessions[ticket["session"]] = {**PANE, "server_pid": "85"}
        with pytest.raises(store.UnresolvedEffect, match="unverified"):
            opener.open_terminal(repo, "engine", detach=True)
    assert len(tmux.created) == 1


def test_lost_tmux_reply_reconciles_only_exact_live_owner(installed):
    repo, deployment, tmux = installed
    tmux.unknown = True
    with pytest.raises(store.UnresolvedEffect):
        opener.open_terminal(repo, "engine", detach=True)
    directory, ticket = current(deployment)
    tmux.sessions[ticket["session"]] = PANE
    token = ticket["token"]
    with pytest.raises(store.UnresolvedEffect, match="unverified"):
        opener.open_terminal(repo, "engine", detach=True)
    endpoint = "managed-mail:/tmp/exact-fixture"
    reservation = reserve(deployment, repo, endpoint=endpoint)
    writer = {
        "lineage": reservation["lineage"],
        "epoch": 1,
        "thread": "native-writer",
        "endpoint": endpoint,
    }
    opener._write(
        directory / f"{token}.worker",
        {"token": token, "pid": PANE["pid"], "tty": PANE["tty"], "writer": writer},
    )
    with (
        opener._operation(directory / f"{token}.lock"),
        managed.seat_lock(deployment.directory, reservation["lineage"]),
    ):
        assert (
            opener.open_terminal(repo, "engine", detach=True)["terminal"]["disposition"]
            == "reattach"
        )
    assert current(deployment)[1]["pane"] == PANE
    assert len(tmux.created) == 1


def test_released_managed_pane_resumes_same_generation(installed):
    repo, deployment, tmux = installed
    opener.open_terminal(repo, "engine", detach=True)
    _, initial = current(deployment)
    reservation = reserve(deployment, repo, endpoint=managed.DISCONNECTED)
    tmux.sessions.clear()
    result = opener.open_terminal(repo, "engine", detach=True)
    assert result["terminal"]["disposition"] == "resume"
    _, resumed = current(deployment)
    assert resumed["token"] != initial["token"]
    assert resumed["generation"] == [reservation["lineage"], 1, "native-writer"]
    assert len(tmux.created) == 2
    with store.connect(deployment.directory, deployment.id, readonly=True) as db:
        assert db.execute("SELECT count(*) FROM launch_intents").fetchone()[0] == 1


@pytest.mark.parametrize("endpoint", [None, "managed-mail:/tmp/externally-open"])
def test_legacy_or_unidentified_external_terminal_is_held(installed, endpoint):
    repo, deployment, tmux = installed
    reserve(deployment, repo, endpoint=endpoint)
    with pytest.raises(store.UnresolvedEffect, match="requires inspection"):
        opener.open_terminal(repo, "engine", detach=True)
    assert tmux.created == []


def test_foreground_is_explicit_and_needs_no_tmux(installed, monkeypatch):
    repo, _, tmux = installed
    monkeypatch.setattr(os, "isatty", lambda fd: True)
    monkeypatch.setattr(opener, "_Tmux", lambda *args: pytest.fail("foreground invoked tmux"))
    monkeypatch.setattr(opener, "_run_worker", lambda *args: {"foreground": True})
    assert opener.open_terminal(repo, "engine", foreground=True) == {"foreground": True}
    assert tmux.created == []


def test_launch_worker_rechecks_generation_before_an_effect(installed, monkeypatch):
    repo, deployment, _ = installed
    opener.open_terminal(repo, "engine", detach=True)
    directory, ticket = current(deployment)
    reserve(deployment, repo)
    monkeypatch.setattr(launch, "launch", lambda *a, **kw: pytest.fail("stale launch executed"))
    with pytest.raises(store.StateConflict, match="recorded seat changed"):
        opener._run_worker(repo, deployment, "engine", directory, ticket["token"])


def test_worker_receipt_is_one_use(installed, monkeypatch):
    repo, deployment, _ = installed
    opener.open_terminal(repo, "engine", detach=True)
    directory, ticket = current(deployment)
    monkeypatch.setattr(os, "ttyname", lambda fd: PANE["tty"])
    writer = {"lineage": "lineage", "epoch": 1, "thread": "thread", "endpoint": "endpoint"}

    def start(*args, on_writer, **kwargs):
        on_writer(writer)
        return {"terminal_exit": 0}

    monkeypatch.setattr(launch, "launch", start)
    assert opener._run_worker(repo, deployment, "engine", directory, ticket["token"]) == {
        "terminal_exit": 0
    }
    assert opener._worker_proof(directory, ticket)[0]["writer"] == writer
    with pytest.raises(store.StateConflict, match="already been used"):
        opener._run_worker(repo, deployment, "engine", directory, ticket["token"])


@pytest.mark.parametrize("value", ["", "84\t$0\t%0\t123\t/dev/ttys010\t0\nsecond", "bad"])
def test_pane_inventory_requires_one_complete_identity(value):
    with pytest.raises(store.UnresolvedEffect, match="exactly one"):
        opener._pane(value)


def test_foreign_generation_cannot_be_cold_resumed(installed):
    repo, deployment, _ = installed
    reservation = reserve(deployment, repo, endpoint=managed.DISCONNECTED)
    with pytest.raises(store.StateConflict, match="saved managed generation changed"):
        launch.resume_managed(
            repo, "engine", expected_generation=[reservation["lineage"], 1, "other-thread"]
        )
