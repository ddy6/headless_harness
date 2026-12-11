import json
import re
import subprocess
import tomllib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.cookiejar import CookieJar
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import HTTPCookieProcessor, Request, build_opener

import pytest

from harness import (
    dashboard_terminal,
    edits,
    graph,
    launch,
    library,
    managed,
    store,
    teams,
    teams_dashboard,
)
from harness import terminal_open as opener
from harness.cli import main
from harness.config import read_config
from harness.discovery import deployment_for, discover


class Browser:
    def __init__(self, url):
        self.url = url
        self.origin = f"http://{urlsplit(url).netloc}"
        self.session = build_opener(HTTPCookieProcessor(CookieJar()))

    def request(self, path, data=None, *, origin=None, anonymous=False, expected=200):
        args = {}
        headers = {}
        if data is not None:
            args["data"] = urlencode(data).encode()
            headers.update(
                {
                    "Origin": self.origin if origin is None else origin,
                    "Content-Type": "application/x-www-form-urlencoded",
                }
            )
        opener = build_opener() if anonymous else self.session
        try:
            response = opener.open(
                Request(urljoin(self.url, path), headers=headers, **args), timeout=5
            )
        except HTTPError as error:
            response = error
        with response:
            page = response.read().decode()
            assert response.status == expected, page
            return page

    def base(self, path):
        return re.search(r'name="base" value="([^"]+)"', self.request(path))[1]

    def offer(self, path, op, **values):
        page = self.request(path + "preview", {"op": op, "base": self.base(path), **values})
        return re.search(r'name="ticket" value="([^"]+)"', page)[1], page

    def confirm(self, path, ticket, **kwargs):
        return self.request(path + "confirm", {"ticket": ticket}, **kwargs)


@contextmanager
def browser(*, controls=True):
    server, url = teams_dashboard.server(controls=controls)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield Browser(url)
    finally:
        server.shutdown()
        worker.join(3)
        server.server_close()


@pytest.fixture
def projects(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    result = []
    for name in ("one", "two"):
        path = tmp_path / name
        subprocess.run(["git", "init", "-q", path], check=True)
        monkeypatch.chdir(path)
        assert main(["init", "--json"]) == 0
        deployment = json.loads(capsys.readouterr().out)["deployment"]
        key = teams.worktree_key(path)
        result.append((path, f"team/{deployment}/{key}/"))
    monkeypatch.chdir(tmp_path)
    return result


def test_edit_assignment_save_and_reuse(projects, tmp_path, monkeypatch, capsys):
    (project, path), (other, second) = projects
    with browser() as b:
        assert path in b.request("") and second in b.request("")
        assert "View saved revisions" in b.request(path)
        ticket, page = b.offer(path, "create-role", name="analyst", from_role="engineer")
        assert "roles/analyst.md" in page and not (project / ".harness/roles/analyst.md").exists()
        assert "saved" in b.confirm(path, ticket)
        assert "Role instructions" in b.request(path + "role/analyst")
        text = "Compare test coverage. <local> & evidence.\n"
        ticket, page = b.offer(
            path, "edit-role", role="analyst", model="gpt-6.2-sol", effort="high", instructions=text
        )
        assert "&lt;local&gt;" in page and "<local>" not in page
        b.confirm(path, ticket)
        assert (project / ".harness/roles/analyst.md").read_text() == text
        for op, fields in [
            ("add-seat", {"alias": "research", "role": "analyst"}),
            ("assign-role", {"alias": "engine", "role": "analyst"}),
            ("team-name", {"name": "Research team"}),
        ]:
            t, _ = b.offer(path, op, **fields)
            b.confirm(path, t)
        t, preview = b.offer(path, "save-role", role="analyst", name="analysis-lead")
        assert "analysis-lead@1" in preview and "analysis-lead@1" in b.confirm(path, t)
        assert "analysis-lead@1" in b.confirm(path, t)
        assert library.latest(discover(project), "roles", "analysis-lead") == 1
        t, _ = b.offer(second, "import-role", reference="analysis-lead@1")
        b.confirm(second, t)
        assert (other / ".harness/roles/analysis-lead.md").read_text() == text
        t, _ = b.offer(path, "save-preset", name="research-team")
        assert "research-team@1" in b.confirm(path, t)
        saved = b.request(second + "library")
        assert "research-team@1" in saved and "analysis-lead@1" in saved
    install = tmp_path / "reuse"
    subprocess.run(["git", "init", "-q", install], check=True)
    monkeypatch.chdir(install)
    assert main(["init", "--template", "research-team@1", "--json"]) == 0
    capsys.readouterr()
    conf = tomllib.loads((install / ".harness/team.toml").read_text())
    assert conf["team"] == "Research team"
    assert conf["roots"]["research"]["role"] == conf["roots"]["engine"]["role"] == "analyst"
    assert "worktree" not in conf["roots"]["engine"]
    assert (install / ".harness/roles/analyst.md").read_text() == text


def test_stale_guard_library_cas_and_replay(projects):
    (project, path), (_, second) = projects
    with browser() as b:
        first, _ = b.offer(path, "save-preset", name="same")
        competing, _ = b.offer(second, "save-preset", name="same")
        assert "same@1" in b.confirm(path, first)
        b.confirm(second, competing, expected=409)
        assert library.latest(discover(project), "templates", "same") == 1
        ticket, _ = b.offer(path, "team-name", name="old review")
        before = read_config(project / ".harness")
        (project / ".harness/team.toml").write_text(
            before["team.toml"] + "\n# concurrent CLI edit\n"
        )
        assert "changed" in b.confirm(path, ticket, expected=409)
        assert tomllib.loads((project / ".harness/team.toml").read_text())["team"] == "local-dev"
        t, _ = b.offer(path, "save-preset", name="race")
        with ThreadPoolExecutor(2) as pool:

            def submit(_):
                try:
                    return b.confirm(path, t)
                except AssertionError as err:
                    assert "in progress" in str(err)
                    return ""

            pages = list(pool.map(submit, range(2)))
        assert any("race@1" in page for page in pages)
        assert "race@1" in b.confirm(path, t)
        assert library.latest(discover(project), "templates", "race") == 1


def test_requests_are_local_scoped_and_one_use(projects):
    (_, path), (_, second) = projects
    with browser() as b:
        base = b.base(path)
        values = {"op": "team-name", "base": base, "name": "Scoped"}
        b.request(path + "preview", values, origin="http://elsewhere.invalid", expected=403)
        b.request(path + "preview", values, origin="", expected=403)
        b.request(path + "preview", values, anonymous=True, expected=403)
        b.request(path + "preview", {**values, "worktree": "/other"}, expected=400)
        b.request(path + "preview", {**values, "op": "custom-command"}, expected=400)
        b.request(path.replace("team/", "other/") + "preview", values, expected=404)
        t, _ = b.offer(path, "team-name", name="Scoped")
        b.confirm(second, t, expected=409)
        b.request(path + "confirm", expected=404)
        b.confirm(path, t)
        assert "Scoped" in b.request(path)
    with browser(controls=False) as b:
        assert "Manage team" not in b.request("")
        b.request(path, expected=404)
        b.confirm(path, t, expected=404)


def test_pending_edit_and_nonportable_save(projects):
    (project, path), _ = projects
    with browser() as b:
        t, _ = b.offer(path, "team-name", name="Pending")
        pending = project / ".harness" / edits.PENDING
        pending.write_text("pending")
        b.confirm(path, t, expected=409)
        assert pending.read_text() == "pending"
        pending.unlink()
        (project / ".harness/roles/engineer.md").write_text("Use /Users/example/private/worktree")
        base = b.base(path)
        b.request(
            path + "preview",
            {"op": "save-role", "base": base, "name": "unportable", "role": "engineer"},
            expected=409,
        )
        assert library.latest(discover(project), "roles", "unportable") == 0


def test_linked_worktree_selected_exactly(projects, tmp_path, monkeypatch, capsys):
    (project, path), _ = projects
    subprocess.run(["git", "-C", project, "add", ".harness"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            project,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    linked = tmp_path / "linked"
    subprocess.run(["git", "-C", project, "worktree", "add", "-q", "--detach", linked], check=True)
    selected = "/".join([*path.split("/")[:2], teams.worktree_key(linked), ""])
    with browser() as b:
        page = b.request("")
        assert path in page and selected in page
        t, _ = b.offer(selected, "team-name", name="Linked only")
        b.confirm(selected, t)
        assert "Linked only" in b.request(selected) and "Linked only" not in b.request(path)


def test_terminal_workspace_selector_only_for_fresh_seats(projects, monkeypatch):
    (project, path), _ = projects
    repo = discover(project)
    deployment = deployment_for(repo)
    plan = {
        "schema": 1,
        "enrollment": {"mode": "auto"},
        "slices": [
            {
                "id": "run",
                "nodes": [
                    {
                        "id": "first",
                        "kind": "work",
                        "seat": "engine",
                        "task": "Private fixture task.",
                    }
                ],
            }
        ],
    }
    revision = graph.apply(deployment.directory, plan, expected_revision=None)["revision"]
    monkeypatch.setattr(dashboard_terminal, "_require_terminal", lambda: None)
    monkeypatch.setattr(opener, "_Tmux", lambda deploy: None)
    monkeypatch.setattr(managed, "availability", lambda report: None)
    monkeypatch.setattr(
        launch.host,
        "host_report",
        lambda: {
            "cli_path": "/fixture/codex",
            "cli_version": "fixture",
            "native_launch_available": True,
        },
    )
    executed = []
    monkeypatch.setattr(
        dashboard_terminal,
        "perform",
        lambda repo, alias, pin: (
            executed.append(pin)
            or {"alias": alias, "terminal": {"disposition": pin["action"], "window": "requested"}}
        ),
    )
    with browser() as b:
        page = b.request(path)
        assert page.count('name="access"') == 2
        assert '<option value="read-only" selected>Read-only' in page
        default, details = b.offer(path, "terminal", alias="review", access="read-only")
        assert "read-only" in details
        first, details = b.offer(path, "terminal", alias="engine", access="workspace-write")
        assert all(
            value in details
            for value in (
                "workspace-write",
                "participant",
                revision,
                "engineer",
                "gpt-6.2-sol",
                "xhigh",
            )
        )
        assert "Private fixture task." not in details
        b.request(path + "confirm", {"ticket": first, "access": "read-only"}, expected=400)
        assert executed == []
        receipt = b.confirm(path, first)
        assert 'data-terminal-state="window_requested"' in receipt
        assert b.confirm(path, first) == receipt
        b.confirm(path, default)
        assert [pin["options"] for pin in executed] == [
            {"workspace_write": True},
            {"workspace_write": False},
        ]
        values = {"op": "terminal", "base": b.base(path), "alias": "engine"}
        b.request(path + "preview", {**values, "access": "full-access"}, expected=400)
        b.request(path + "preview", {**values, "graph_mode": "off"}, expected=400)
        with store.connect(deployment.directory, deployment.id) as db:
            reserved = store.reserve_launch(
                db,
                "engine",
                expected_epoch=0,
                config_digest="fixture",
                role_revision="fixture",
                worktree=str(project),
            )
            store.launch_attempt(db, reserved)
            store.commit_binding(
                db,
                reserved,
                parent="fixture-thread",
                endpoint=managed.DISCONNECTED,
                policy={"profile": ":read-only"},
                children=[],
            )
        assert b.request(path).count('name="access"') == 1
        assert "fresh launch" in b.request(
            path + "preview", {**values, "access": "workspace-write"}, expected=409
        )
        _, existing = b.offer(path, "terminal", alias="engine")
        assert "Resume engine" in existing


def test_installed_host_selection_with_legacy_saved_opener(tmp_path, monkeypatch):
    from harness import host

    for directory in ("versions", "installs"):
        (tmp_path / directory).mkdir()
    retained = tmp_path / "hosts/codex-0.174.0/bin/codex"
    normal = tmp_path / "ordinary/bin/codex"
    for path in (normal, retained):
        path.parent.mkdir(parents=True)
        path.touch(mode=0o700)
    (tmp_path / "dashboard-codex").symlink_to(retained)
    monkeypatch.delenv("HARNESS_CODEX_EXECUTABLE", raising=False)
    monkeypatch.setenv("PATH", f"{retained.parent}:{normal.parent}")
    assert host._installed_cli() == str(normal)
    monkeypatch.setenv("HARNESS_CODEX_EXECUTABLE", str(retained))
    assert host._installed_cli() == str(retained)
    monkeypatch.setenv("HARNESS_CODEX_EXECUTABLE", "missing")
    assert host._installed_cli() is None
