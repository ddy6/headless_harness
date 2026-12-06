import http.client
import json
import socket
import subprocess
import tempfile
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from urllib.request import urlopen

from harness import discovery, presence, store, teams, teams_dashboard
from harness.cli import main


def project(path, monkeypatch, capsys):
    subprocess.run(["git", "init", "-q", path], check=True)
    monkeypatch.chdir(path)
    assert main(["init", "--json"]) == 0
    record = json.loads(capsys.readouterr().out)
    return discovery.deployment_for(discovery.discover(path)), record


def test_global_inventory_healthy_partial_and_linked(tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.chdir(tmp_path)
    assert main(["teams", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["teams"]["teams"] == [] and not state.exists()
    one, two = [tmp_path / owner / "same" for owner in ("one", "two")]
    dep, _ = project(one, monkeypatch, capsys)
    other, _ = project(two, monkeypatch, capsys)
    subprocess.run(
        [
            "git",
            "-C",
            one,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "--allow-empty",
            "-qm",
            "base",
        ],
        check=True,
    )
    subprocess.run(
        ["git", "-C", one, "worktree", "add", "-q", "--detach", tmp_path / "linked"], check=True
    )
    with store.connect(dep.directory, dep.id) as db:
        seat = store.reserve_launch(
            db,
            "local-fork",
            expected_epoch=0,
            config_digest="test",
            role_revision="test",
            worktree=str(one.resolve()),
            spec={"fork": {"private": "NEVER_RENDER"}},
        )
        store.launch_attempt(db, seat)
        store.commit_binding(
            db,
            seat,
            parent="native-private",
            endpoint="managed-mail:disconnected",
            policy={"test": True},
            children=[],
        )
    monkeypatch.chdir(tmp_path)

    def snapshot():
        return {r["deployment"]: r for r in teams.inventory()["teams"]}

    data = snapshot()
    assert set(data) == {dep.id, other.id}
    assert [r["repository"] for r in data.values()] == ["same", "same"]
    assert data[dep.id]["counts"]["forks"] == 1 and data[dep.id]["counts"]["configured"] == 2
    assert data[dep.id]["counts"]["disconnected"] == 1 and data[dep.id]["counts"]["roots"] == 3
    assert "NEVER_RENDER" not in json.dumps(data) and "native-private" not in json.dumps(data)
    two.rename(two.with_name("moved"))
    assert snapshot()[other.id]["coverage"] == "unavailable"
    assert snapshot()[dep.id]["coverage"] == "available"
    two.with_name("moved").rename(two)
    (other.directory / "state.sqlite3").write_bytes(b"broken")
    assert snapshot()[other.id]["counts"] is None and snapshot()[dep.id]["counts"]["roots"] == 3


def test_owner_private_presence_requires_exact_generation():
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="harness-mail-") as folder:
        path = Path(folder) / "presence"
        endpoint = "managed-mail:" + str(path.with_name("inbox"))
        box = SimpleNamespace(
            root=SimpleNamespace(lineage="l", epoch=1, thread="t"),
            deployment=SimpleNamespace(id="d"),
            alias="a",
            worktree="/repo",
            transport=SimpleNamespace(connection_healthy=lambda: True),
        )
        expected = presence.proof("d", "a", "l", 1, "t", "/repo")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.bind(str(path))
            sock.listen(2)
            worker = Thread(
                target=lambda: [presence.answer(sock, box) for _ in range(2)], daemon=True
            )
            worker.start()
            assert presence.connected(endpoint, expected)
            assert not presence.connected(endpoint, presence.proof("d", "a", "l", 2, "t", "/repo"))
            worker.join(2)
            assert not worker.is_alive()
        assert not presence.connected(endpoint, expected)
        assert not presence.connected("managed-mail:disconnected", expected)


def test_local_dashboard_refresh_and_usage(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    dep, _ = project(tmp_path / "p", monkeypatch, capsys)
    monkeypatch.chdir(tmp_path)
    before = {p: p.stat().st_mtime_ns for p in (tmp_path / "state").rglob("*")}
    server, url = teams_dashboard.server()
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with urlopen(url, timeout=3) as page:
            html = page.read().decode()
            assert "Root details" in html and f"usage/{dep.id}" in html
            assert page.headers["Cache-Control"] == "no-store"
            assert page.headers["Referrer-Policy"] == "same-origin"
        with urlopen(url + "usage/" + dep.id, timeout=3) as page:
            html = page.read().decode()
            assert "Back to Teams" in html and "disabled" in html
        client = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        path = url.split(str(server.server_port), 1)[1]
        for method, target, host, status in [
            ("GET", "/", "127.0.0.1", 404),
            ("GET", path, "foreign.invalid", 404),
            ("POST", path, f"127.0.0.1:{server.server_port}", 404),
        ]:
            client.request(method, target, headers={"Host": host})
            response = client.getresponse()
            assert response.status == status
            response.read()
        client.close()
        assert before == {p: p.stat().st_mtime_ns for p in (tmp_path / "state").rglob("*")}
        dep2, _ = project(tmp_path / "second", monkeypatch, capsys)
        with urlopen(url, timeout=3) as page:
            assert dep2.id in page.read().decode()
    finally:
        server.shutdown()
        worker.join(2)
        server.server_close()


def test_unknown_worktree_is_partial(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    path = tmp_path / "team"
    project(path, monkeypatch, capsys)
    manifest = path / ".harness" / "team.toml"
    manifest.write_text(
        manifest.read_text().replace('worktree = "."', 'worktree = "../missing"', 1)
    )
    (team,) = teams.inventory()["teams"]
    assert team["coverage"] == "partial"
    assert team["counts"]["unknown"] == 1
    assert team["counts"]["configured"] == 2
