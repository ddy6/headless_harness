import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from sys import executable

import pytest
from test_maintenance import prepare_team, retire

from harness import (
    config,
    control_stdio,
    dashboard_config,
    dashboard_forms,
    discovery,
    host,
    named,
    store,
    teams,
    terminal_open,
    terminal_settings,
)
from harness.cli import main


@pytest.fixture
def env(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))

    def run(cwd, *args, code=0):
        monkeypatch.chdir(cwd)
        rc = main([*args, "--json"])
        output = capsys.readouterr().out
        assert rc == code, output
        return json.loads(output)

    return run


def checkout(path):
    subprocess.run(["git", "init", "--template=", "-q", path], check=True)
    return path


def test_setup_private_identity_outside_and_moved(env, tmp_path):
    a, b = [checkout(tmp_path / i) for i in ("a", "b")]
    setup = ["init", "--name", "Core", "--seat", "engine"]
    env(a, "init", "--name", "core", code=2)
    assert not (a / ".harness").exists()
    env(a, *setup, "--dry-run")
    assert not named.index()["entries"]
    env(a, *setup)
    assert env(a, *setup)["shortcut"]["unchanged"]
    assert (discovery._state_directory() / "launch-names.json").stat().st_mode & 0o777 == 0o600
    env(b, *setup, code=3)
    assert not (b / ".harness").exists()
    env(b, "init", "--name", "beta", "--seat", "engine")
    env(a, "team", "name", "checker", "--seat", "review")
    assert named.resolve("cORE")[0].worktree == a
    assert named.resolve("beta")[0].worktree == b
    env(tmp_path, "team", "resume", "core", "--dry-run", code=3)
    env(tmp_path, "team", "rename", "core", "Beta", code=3)
    env(tmp_path, "team", "rename", "Core", "lead")
    assert set(named.index()["entries"]) == {"lead", "checker", "beta"}
    a.rename(tmp_path / "moved")
    checkout(a)
    assert env(tmp_path, "team", "status", "lead")["shortcut"]["action"] == "held"
    env(tmp_path, "team", "unlink", "lead")
    assert (tmp_path / "moved/.harness/team.toml").is_file()


def test_sibling_link_target_and_startup_policy(env, tmp_path):
    p = checkout(tmp_path / "main")
    subprocess.run(
        [
            "git",
            "-C",
            p,
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--allow-empty",
            "-qm",
            "seed",
        ],
        check=True,
    )
    link = tmp_path / "link"
    subprocess.run(["git", "-C", p, "worktree", "add", "-q", "-b", "other", link], check=True)
    dispatcher = link / ".codex/team.py"
    dispatcher.parent.mkdir()
    dispatcher.write_text("raise SystemExit(99)\n")
    policy = dispatcher.with_name("config.toml")
    policy.write_text('developer_instructions="Separate dispatcher"\n')
    env(p, "init", "--name", "lead", "--seat", "engine")
    args = ["init", "--name", "other", "--seat", "review"]
    assert "--accept-startup" in env(link, *args, code=3)["message"]
    env(link, *args, "--accept-startup")
    assert named.resolve("other")[0].worktree == link
    assert named.resolve("lead")[0].worktree == p
    env(link, "team", "name", "third", "--seat", "engine", "--accept-startup", code=3)
    policy.write_text('developer_instructions="Changed"\n')
    assert named.status("other")["action"] == "held"
    assert dispatcher.read_text() == "raise SystemExit(99)\n"


def test_concurrent_names_and_interruption(env, tmp_path, monkeypatch):
    a, b = [checkout(tmp_path / i) for i in ("a", "b")]
    with monkeypatch.context() as m:

        def interrupted(*args):
            raise OSError("interrupted")

        m.setattr(terminal_open, "_write", interrupted)
        env(a, "init", "--name", "core", "--seat", "engine", code=5)
    assert not named.index()["entries"]
    env(b, "init")

    def save(repo):
        try:
            return named.apply(repo, named.proposal(repo, "engine", "name", "core"))
        except store.StateConflict:
            return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(save, [discovery.discover(p) for p in (a, b)]))
    assert sum(bool(r) for r in results) == 1
    winner = named.resolve("core")[0].worktree
    assert env(winner, "init", "--name", "core", "--seat", "engine")["shortcut"]["unchanged"]


def test_existing_lineage_and_retired_reuse(env, tmp_path):
    project, dep, engine, review = prepare_team(tmp_path)
    env(project, "team", "name", "core", "--seat", "review")
    assert named.resolve("core")[1]["generation"] == [review.lineage, review.epoch, review.thread]
    with store.connect(dep.directory, dep.id) as db:
        retire(db, review)
        store.reserve_launch(
            db,
            "review",
            expected_epoch=0,
            config_digest="new",
            role_revision="role",
            worktree=str(project),
        )
    assert "retired" in named.status("core")["blocker"]
    env(tmp_path, "team", "launch", "core", "--dry-run", code=3)
    env(tmp_path, "team", "unlink", "core")
    env(project, "team", "name", "core", "--seat", "review")
    assert named.resolve("core")[1]["generation"][0] != review.lineage
    env(tmp_path, "team", "resume", "core", "--dry-run", code=3)


def test_web_stdio_same_target_and_stale_confirmation(env, tmp_path):
    p = checkout(tmp_path / "project")
    dep = env(p, "init")["deployment"]
    repo = discovery.discover(p)
    key = teams.worktree_key(p)
    values = dict(
        op="name", name="reviewer", alias="review", base=dashboard_config.workspace(repo)["base"]
    )
    intent, edit = dashboard_config.preview(repo, values, target=(dep, key))
    assert "harness team launch reviewer" in dashboard_forms.confirmation(
        repo, values, edit, "ticket"
    )
    session = control_stdio.Session()

    def ask(i, op, **kwargs):
        return session.handle(dict(id=str(i), schema=1, op=op, **kwargs))

    assert ask(1, "hello")["ok"]
    target = dict(deployment=dep, worktree_key=key, seat="review")
    result = ask(2, "preview-name", action="name", name="reviewer", **target)["result"]
    assert result["proposal"] == edit
    assert not ask(3, "apply-name", ticket=result["ticket"], **{**target, "seat": "engine"})["ok"]
    assert ask(4, "apply-name", ticket=result["ticket"], **target)["ok"]
    with pytest.raises(store.StateConflict):
        dashboard_config.apply(dep, key, intent)
    assert "reviewer" in dashboard_forms.manage(repo)
    assert teams.inventory()["teams"][0]["launch_names"][0]["name"] == "reviewer"
    assert ask(5, "apply-name", ticket=result["ticket"], **target)["result"]["revision"] == 1
    intent, _ = dashboard_config.preview(
        repo, {**values, "op": "rename", "new": "audit"}, target=(dep, key)
    )
    assert "launch audit" in dashboard_config.apply(dep, key, intent)
    assert named.resolve("audit")[0] == repo


def test_first_use_uses_guarded_ticket_and_rechecks_before_worker(
    env, tmp_path, monkeypatch, trust_checkout
):
    from test_terminal_open import Tmux

    p = checkout(tmp_path / "project")
    trust_checkout(p)
    env(p, "init", "--name", "core", "--seat", "engine")
    tmux = Tmux()
    monkeypatch.setattr(terminal_open, "_Tmux", lambda dep: tmux)
    monkeypatch.setattr(terminal_open, "_wait_boot", lambda *a: None)

    def preview(repo, alias, options, **kw):
        return dict(
            worktree=str(p),
            config_digest="digest",
            deployment=discovery.deployment_for(repo).id,
            resolved={"model": "m", "effort": "high", "role": "engineer"},
        )

    monkeypatch.setattr(terminal_open, "_preview_launch", preview)
    repo, proof, pin = named.inspect("core")
    assert pin["generation"] is None and not tmux.created

    def lost_catalog(*args, **kwargs):
        raise config.ConfigError("model withdrawn from target catalog")

    with monkeypatch.context() as m:
        m.setattr(config, "compile_portable", lost_catalog)
        with pytest.raises(store.StateConflict, match="Review the original worktree"):
            terminal_open.open_terminal(repo, "engine", named=(proof, pin), detach=True)
        assert not tmux.created
    env(tmp_path, "team", "rename", "core", "other")
    env(tmp_path, "team", "rename", "other", "core")
    with pytest.raises(store.StateConflict):
        terminal_open.open_terminal(repo, "engine", named=(proof, pin), detach=True)
    assert not tmux.created
    assert (
        env(tmp_path, "team", "launch", "core", "--detach")["terminal"]["disposition"] == "launch"
    )
    assert len(tmux.created) == 1
    ticket = tmux.created[0]
    dep = discovery.deployment_for(repo)
    env(tmp_path, "team", "unlink", "core")
    with pytest.raises(store.StateConflict, match="Unknown"):
        terminal_open._run_worker(
            repo, dep, "engine", terminal_open._paths(dep, "engine"), ticket["token"]
        )
    assert not terminal_open._ledger(dep, "engine")


@pytest.mark.parametrize("bad", ["", "x y", "-x", "../../bad", "試", "a" * 65])
def test_name_validation(bad):
    with pytest.raises(ValueError):
        named.normalize(bad)


def test_effective_catalog_retry_preserves_effort_and_children(monkeypatch, tmp_path):
    p = checkout(tmp_path / "project")
    files = config.preset_files("small-team")
    spec = config.compile_config(files)
    choices = {r["model"]: [r["effort"]] for r in spec["roots"].values()}
    for r in spec["roots"].values():
        for child in r["slots"].values():
            choices.setdefault(child["model"], []).append(child["effort"])
    monkeypatch.setattr(
        host, "effective_models", lambda report, *, worktree: {**choices, "additional": ["high"]}
    )

    def compile(effort):
        return config.compile_installed(
            files,
            {"models": choices},
            project=p,
            overrides={"engine": {"model": "additional", "effort": effort}},
        )[0]

    assert compile("high")["roots"]["engine"]["slots"] == spec["roots"]["engine"]["slots"]
    with pytest.raises(config.ConfigError):
        compile("low")


def test_effective_probe_uses_target_without_changing_caller(tmp_path, monkeypatch):
    target = checkout(tmp_path / "project")
    caller = checkout(tmp_path / "unrelated")
    cli = tmp_path / "codex"
    cli.write_text(
        f"#!{executable}\n"
        "import json, os, sys\n"
        "assert sys.argv[1:] == ['debug', 'models']\n"
        "print(json.dumps({'models':[{'slug': os.path.basename(os.getcwd()), "
        "'supported_reasoning_levels':[{'effort':'high'}]}]}))\n"
    )
    cli.chmod(0o700)
    report = dict(cli_path=str(cli), cli_version="test", native_launch_available=True)
    report["codex_build"] = host.codex_build(report)
    monkeypatch.chdir(caller)
    assert host.effective_models(report, worktree=target) == {"project": ["high"]}
    assert Path.cwd() == caller
    cli.write_text("changed")
    assert host.effective_models(report, worktree=target) is None


def test_linked_catalog_is_scoped_per_root_and_child(tmp_path, monkeypatch):
    project = checkout(tmp_path / "project")
    link = tmp_path / "linked"
    git = ["git", "-C", project, "-c", "user.name=Test", "-c", "user.email=x@example.org"]
    subprocess.run(
        [*git, "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "seed"], check=True
    )
    subprocess.run([*git, "worktree", "add", "-q", "-b", "linked", link], check=True)
    caller = checkout(tmp_path / "other")
    monkeypatch.chdir(caller)
    files = config.preset_files("small-team")
    files["team.toml"] = files["team.toml"].replace('worktree = "."', 'worktree = "../linked"', 1)
    bundled = config._FIXTURE_MODELS
    available = {project: {"primary": ["high"]}, link: {"extra": ["xhigh"]}}
    calls = []

    def models(report, *, worktree):
        calls.append(worktree)
        return {**bundled, **available[worktree]}

    monkeypatch.setattr(host, "effective_models", models)
    overrides = {"engine": {"model": "extra"}, "review": {"model": "primary"}}

    def compile():
        return config.compile_installed(
            files, {"models": bundled}, project=project, overrides=overrides
        )

    spec, evidence = compile()
    assert sorted(calls) == sorted([project, link])
    assert config.compile_config(files, catalog=evidence, overrides=overrides) == spec
    assert Path.cwd() == caller
    available[project]["extra"] = available[link].pop("extra")
    with pytest.raises(config.ConfigError, match="extra.*absent"):
        compile()
    available[link]["extra"] = ["xhigh"]
    available[link]["gpt-6-luna"] = []
    with pytest.raises(config.ConfigError, match="roles.luna"):
        compile()
    calls.clear()
    files["team.toml"] = files["team.toml"].replace("../linked", "../other")
    with pytest.raises(config.ConfigError, match="registered worktree"):
        compile()
    assert not calls


def test_default_verification_requires_user_version_and_layer(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('service_tier="default"\n')
    body = path.read_bytes()
    value = {"service_tier": "default"}
    origin = {"name": {"type": "user", "file": str(path)}, "version": "v1"}
    data = dict(
        layers=[{**origin, "config": value}], config=value, origins={"service_tier": origin}
    )
    assert terminal_settings.verified_standard(path, data, None)[1]["unchanged"]
    assert not terminal_settings.verified_standard(path, data, "expired")
    assert not terminal_settings.verified_standard(path, {**data, "layers": []}, None)
    assert not terminal_settings.verified_standard(
        path, {**data, "config": {"service_tier": "fast"}}, None
    )
    assert path.read_bytes() == body


@pytest.mark.parametrize(
    "result", ["confirmed", "lost", "reversed", "stale", "closed", "foreign", "missing"]
)
def test_redundant_default_can_arrive_between_ack_and_event(tmp_path, monkeypatch, result):
    from threading import Event, Thread
    from types import SimpleNamespace

    from harness import managed_transport as transport

    path = tmp_path / "config.toml"
    path.write_text('service_tier="default"\n')
    body = path.read_bytes()
    origin = {"name": {"type": "user", "file": str(path)}, "version": "v1"}
    value = {"service_tier": "default"}
    data = dict(
        layers=[{**origin, "config": value}], config=value, origins={"service_tier": origin}
    )
    replies = []
    front = SimpleNamespace(send=replies.append)
    n = transport.ManagedTransport("/fixture/codex", tmp_path, env={"CODEX_HOME": str(tmp_path)})
    n._front = front
    n._thread = n._resume_id = "root"
    n._started = n._grants = n._terminal_tier = n._tier_ack = True
    n._scope = n._selected_tier = {"serviceTier": "priority"}
    n._requested_tier = {"serviceTier": "default"}
    n.preference_ready = lambda: False
    n._submit = lambda req: pytest.fail("unexpected native write")
    n._read_default_layers = lambda: None if result == "missing" else data
    monkeypatch.setattr(transport, "_PROOF_TIMEOUT", 0.2)
    edit = {"keyPath": "service_tier", "value": "default", "mergeStrategy": "replace"}

    def save(edits):
        n._handle_front(
            front,
            {
                "id": 1,
                "method": "config/batchWrite",
                "params": {"edits": edits, "expectedVersion": "v0" if result == "stale" else "v1"},
            },
        )

    save([edit, {"keyPath": "model", "value": "other", "mergeStrategy": "replace"}])
    assert replies.pop()["error"]["code"] == -32000 and n._actions.empty()
    save([edit])
    fn, args = n._actions.get_nowait()
    started = Event()

    def observe():
        started.set()
        fn(*args)

    job = Thread(target=observe)
    with n._state:
        job.start()
        assert started.wait(1)
        if result != "lost":
            n._tier_observation = True
            n._scope = {"serviceTier": "default"}
            n._confirm_tier()
            if result == "reversed":
                n._tier_attempt += 1
            if result == "closed":
                n._grants = False
            if result == "foreign":
                n._front = None
            n._state.notify_all()
    job.join(2)
    assert not job.is_alive() and len(replies) == 1
    assert ("result" in replies[0]) == (result == "confirmed")
    assert bool(n._verified_default) == (result == "confirmed")
    assert path.read_bytes() == body


def test_simultaneous_first_open_pending_attachment_and_lineage(
    env, tmp_path, monkeypatch, trust_checkout
):
    from threading import Event

    from test_terminal_open import PANE, Tmux, reserve

    p = checkout(tmp_path / "project")
    trust_checkout(p)
    env(p, "init", "--name", "core", "--seat", "engine")
    tmux = Tmux()
    monkeypatch.setattr(terminal_open, "_Tmux", lambda dep: tmux)
    monkeypatch.setattr(terminal_open, "_wait_boot", lambda *a: None)
    dep = discovery.deployment_for(discovery.discover(p))

    def preview(repo, alias, options, **kw):
        return dict(
            worktree=str(p),
            config_digest="digest",
            deployment=dep.id,
            resolved={"model": "m", "effort": "high", "role": "engineer"},
        )

    monkeypatch.setattr(terminal_open, "_preview_launch", preview)
    repo, proof, pin = named.inspect("core")
    entered, release = Event(), Event()
    create = tmux.create

    def slow(*args):
        entered.set()
        assert release.wait(5)
        return create(*args)

    tmux.create = slow
    tmux.attached = lambda p: False

    def start():
        return terminal_open.open_terminal(repo, "engine", detach=True, named=(proof, pin))

    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(start)
        try:
            assert entered.wait(5)
            with pytest.raises(store.StateConflict, match="Another opener"):
                start()
        finally:
            release.set()
        assert first.result()["terminal"]["disposition"] == "launch"
    (ticket,) = tmux.created
    directory = terminal_open._paths(dep, "engine")
    token = ticket["token"]
    terminal_open._write(
        directory / f"{token}.worker", dict(token=token, pid=PANE["pid"], tty=PANE["tty"])
    )
    with terminal_open._operation(directory / f"{token}.lock"):
        with pytest.raises(store.StateConflict, match="Admission pending"):
            named.inspect("core")
        assert (
            terminal_open.pending(repo, "engine", dry_run=True, shortcut=proof)["result"]["action"]
            == "pending"
        )
        tmux.attached = lambda p: True
        with pytest.raises(store.StateConflict):
            terminal_open.pending(repo, "engine", dry_run=True, shortcut=proof)
    with pytest.raises(store.StateConflict):
        terminal_open.pending(repo, "engine", dry_run=True, shortcut=proof)
    actual = reserve(dep, repo, endpoint="managed-mail:/tmp/test")
    named.adopted(repo, proof, dict(lineage=actual["lineage"], epoch=1, thread="native-writer"))
    assert named.index()["entries"]["core"]["lineage"] == actual["lineage"]
    assert len(tmux.created) == 1
