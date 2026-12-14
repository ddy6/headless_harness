import json

import pytest
from test_named import checkout
from test_named import env as env

from harness import config, host, root_settings


@pytest.fixture
def team(env, tmp_path, monkeypatch):
    root = checkout(tmp_path / "project")
    env(root, "init")
    choices = {
        name: dict(efforts=list(efforts), tiers=["inherit", "default", "priority"])
        for name, efforts in config._FIXTURE_MODELS.items()
    }
    monkeypatch.setattr(host, "host_report", lambda: dict(cli_version="local", cli_path="/fixture"))
    monkeypatch.setattr(host, "choices", lambda report, worktree: choices)
    return root, root / ".harness/team.toml", choices


def test_scoped_upgrade(env, team):
    root, path, _ = team
    path.write_text(path.read_text().replace("gpt-6.3-astra", "gpt-6.2-astra"))
    before = config.compile_config(config.read_config(path.parent))
    old = path.read_bytes()
    assert not env(root, "root", "settings", "engine", "--upgrade")["settings"]["changed"]
    args = ["root", "settings", "review", "--upgrade"]
    pin = env(root, *args)["settings"]
    assert pin["proposed"]["effort"] == "high" and path.read_bytes() == old
    saved = env(root, *args, "--apply", pin["preview"])["settings"]
    assert saved["effective"]["model"] == "gpt-6.3-astra"
    assert not env(root, *args)["settings"]["changed"]
    after = config.compile_config(config.read_config(path.parent))
    assert (
        before["roles"] == after["roles"] and before["roots"]["engine"] == after["roots"]["engine"]
    )
    assert before["roots"]["review"]["slots"] == after["roots"]["review"]["slots"]


@pytest.mark.parametrize("field", ["sibling", "explicit", "lock", "catalog"])
def test_stale_confirmation(team, env, field):
    root, path, choices = team
    args = ["root", "settings", "engine", "--model", "gpt-6.3-astra", "--tier", "priority"]
    token = env(root, *args)["settings"]["preview"]
    if field == "catalog":
        choices.pop("gpt-6.2-astra")
    elif field == "lock":
        lock = path.with_name("lock.json")
        lock.write_text(json.dumps({**json.loads(lock.read_text()), "customized": True}))
    else:
        alias = "review" if field == "sibling" else "engine"
        path.write_text(
            path.read_text().replace(f"[roots.{alias}]", f'[roots.{alias}]\neffort = "high"')
        )
    exact = path.read_bytes()
    env(root, *args, "--apply", token, code=3)
    assert path.read_bytes() == exact


def test_inherit_and_tier(team, env):
    root, path, choices = team
    prefix = ["root", "settings", "engine"]
    for action in [["--model", "gpt-6.3-astra", "--tier", "priority"], ["--reset"]]:
        preview = env(root, *prefix, *action)["settings"]
        result = env(root, *prefix, *action, "--apply", preview["preview"])["settings"]
        assert (
            result["effective"] == preview["proposed"] == env(root, *prefix)["settings"]["before"]
        )
    assert "service_tier" not in path.read_text()
    choices["gpt-6.3-astra"]["efforts"] = ["high"]
    env(root, *prefix, "--model", "gpt-6.3-astra", code=2)
    assert "service_tier" not in path.read_text()


def test_catalog(monkeypatch, tmp_path):
    row = dict(
        slug="new-engine",
        supported_reasoning_levels=[dict(effort="none")],
        service_tiers=[dict(id="priority")],
    )
    monkeypatch.setattr(
        host, "_effective_raw", lambda report, worktree: json.dumps(dict(models=[row]))
    )
    choices = host.choices({}, worktree=tmp_path)
    root_settings.supported(
        dict(model="new-engine", effort="none", service_tier="priority"), choices
    )
    with pytest.raises(ValueError):
        root_settings.supported(dict(model="new-engine", effort="high"), choices)


def test_menu_session_no_edit(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt: "1")
    monkeypatch.setattr(root_settings, "describe", lambda row: "")
    assert root_settings._menu({}) == ({}, None)


@pytest.mark.parametrize(
    "bad_tail",
    [{"data": [], "nextCursor": "a"}, {"data": [{"model": "m"}]}, {"nextCursor": None}, None],
)
def test_full_receiving_catalog(bad_tail):
    from types import SimpleNamespace

    from harness import terminal_settings

    selected = dict(model="m", supportedReasoningEfforts=[dict(reasoningEffort="none")])
    pages = iter([dict(data=[selected], nextCursor="a"), bad_tail])
    with pytest.raises(terminal_settings.Unavailable):
        terminal_settings.verify_available(
            SimpleNamespace(_request=lambda *a: next(pages)), ("m", "none"), None
        )


@pytest.mark.parametrize("location", ["team", "role", "seat"])
def test_upgrade_layers_xhigh(team, env, location):
    root, path, _ = team
    text = path.read_text().replace('model = "gpt-6.3-astra"', "")
    section = {"team": "defaults", "role": "roles.integrator", "seat": "roots.review"}[location]
    text = text.replace(f"[{section}]", f'[{section}]\nmodel = "gpt-6.2-astra"')
    text = text.replace("[roots.review]", '[roots.review]\neffort = "xhigh"')
    path.write_text(text)
    args = ["root", "settings", "review", "--upgrade"]
    preview = env(root, *args)["settings"]
    result = env(root, *args, "--apply", preview["preview"])["settings"]
    assert result["effective"]["model"] == "gpt-6.3-astra"
    assert result["effective"]["effort"] == "xhigh"
    assert result["before"]["source"]["model"] == section + ".model"


def test_independent_old_host(team, env, monkeypatch):
    root, path, choices = team
    choices.pop("gpt-6.3-astra")
    catalog = {k: v["efforts"] for k, v in choices.items()}
    monkeypatch.setattr(host, "effective_models", lambda report, worktree: catalog)
    report = {"models": catalog}
    files = config.read_config(path.parent)
    compiled, _ = config.compile_installed(files, report, project=root, seat="engine")
    assert compiled["roots"]["engine"]["model"] == "gpt-6.2-sol"
    with pytest.raises(config.ConfigError):
        config.compile_installed(files, report, project=root, seat="review")
    assert env(root, "root", "settings", "review")["settings"]["unavailable"]


def test_bundled_roster_skips_sibling_discovery(team, monkeypatch):
    from harness import discovery

    root, path, choices = team
    choices.pop("gpt-6.3-astra")
    report = {"models": {k: v["efforts"] for k, v in choices.items()}}
    files = config.read_config(path.parent)
    monkeypatch.setattr(discovery, "discover", lambda path: pytest.fail("redundant discovery"))
    monkeypatch.setattr(host, "effective_models", lambda *a, **kw: pytest.fail("unneeded probe"))
    layout, catalog = config.compile_installed(files, report, project=root, seat="engine")
    assert layout["roots"]["review"]["model"] == "gpt-6.3-astra"
    assert set(catalog["models"]) == {"gpt-6.2-sol", "gpt-6-luna", "gpt-6.2-astra"}
    files["team.toml"] = files["team.toml"].replace(
        "[roots.review]", '[roots.review]\nworktree_typo = "."'
    )
    with pytest.raises(config.ConfigError, match="worktree_typo"):
        config.compile_installed(files, report, project=root, seat="engine")


@pytest.mark.parametrize("missing", ["gpt-6.2-sol", "gpt-6-luna", "gpt-6.2-astra"])
def test_selected_catalog_miss_still_checks_target(team, monkeypatch, missing):
    root, path, choices = team
    files = config.read_config(path.parent)
    available = {k: v["efforts"] for k, v in choices.items()}
    bundled = dict(available)
    bundled.pop("gpt-6.3-astra")
    bundled.pop(missing)
    probes = []

    def models(report, *, worktree):
        probes.append(worktree)
        return available

    def compile_engine():
        return config.compile_installed(files, {"models": bundled}, project=root, seat="engine")

    monkeypatch.setattr(host, "effective_models", models)
    _, catalog = compile_engine()
    assert missing in catalog["models"]
    available[missing] = ["unsupported"]
    with pytest.raises(config.ConfigError, match="effort"):
        compile_engine()
    files["team.toml"] = files["team.toml"].replace('worktree = "."', 'worktree = "../other"', 1)
    with pytest.raises(config.ConfigError, match="registered worktree"):
        compile_engine()
    assert probes == [root, root]


@pytest.fixture
def reduced(team, env, monkeypatch):
    root, path, choices = team
    env(root, "root", "add", "second", "--role", "integrator")
    choices["gpt-6.3-astra"]["efforts"].append("persistent")
    for name in ("review", "second"):
        _save(env, root, name, "--model", "gpt-6.3-astra", "--effort", "persistent")
    choices.pop("gpt-6.3-astra")
    models = {k: c["efforts"] for k, c in choices.items()}
    monkeypatch.setattr(host, "host_report", lambda: dict(cli_version="old", models=models))
    monkeypatch.setattr(host, "effective_models", lambda report, worktree: models)
    return team


def _save(env, root, name, *changes):
    prefix = ("root", "settings", name)
    preview = env(root, *prefix, *changes)["settings"]
    saved = env(root, *prefix, *changes, "--apply", preview["preview"])["settings"]
    current = env(root, *prefix)["settings"]
    assert saved["applied"] and not current["unavailable"]
    assert saved["effective"] == current["before"] == preview["proposed"]
    return current["before"]


def test_repair_two_unavailable_roots_independently(reduced, env):
    from harness import install

    root, path, _ = reduced
    opts = ("--model", "gpt-6.2-sol", "--effort", "high")
    stale = env(root, "root", "settings", "review", *opts)["settings"]["preview"]
    for seat in ("engine", "review", "second"):
        before = config.compile_config(config.read_config(path.parent), validate_codex=False)
        _save(env, root, seat, *opts)
        lock = install.read_lock(path.parent)
        files = config.read_config(path.parent)
        assert files == {k: v["text"] for k, v in lock["files"].items()}
        after = config.compile_config(files, catalog=lock["catalog"])
        assert after["digest"] == lock["config_digest"] and after["roles"] == before["roles"]
        assert [n for n, r in before["roots"].items() if after["roots"][n] != r] == [seat]
        config.compile_installed(files, host.host_report(), project=root, seat=seat)
        if seat == "engine":
            env(root, "root", "settings", "review", *opts, "--apply", stale, code=3)
            assert _save(env, root, seat, "--reset")["source"]["effort"] == "roles.engineer.effort"
        if seat != "second":
            assert env(root, "root", "settings", "second")["settings"]["unavailable"]
            with pytest.raises(config.ConfigError):
                config.compile_installed(files, host.host_report(), project=root, seat="second")
    env(root, "root", "settings", "review", "--reset", code=2)


@pytest.mark.parametrize("missing", ["gpt-6-luna", "gpt-6.2-astra", "gpt-6.2-sol"])
def test_missing_selected_roster_choice(reduced, env, missing):
    root, path, choices = reduced
    before = path.read_bytes()
    choices.pop(missing)
    env(root, "root", "settings", "engine", "--effort", "high", code=2)
    assert path.read_bytes() == before


@pytest.mark.parametrize("stage", ["team.toml", "lock.json", "after-lock"])
def test_scoped_journal_recovery(reduced, env, monkeypatch, stage):
    from harness import edits, install

    root, path, choices = reduced
    pending = path.with_name(edits.PENDING)
    args = ("root", "settings", "review", "--model", "gpt-6.2-sol", "--effort", "high")
    preview = env(root, *args)["settings"]
    original = edits.replace_file

    def interrupt(file, data):
        if file.name == stage:
            raise OSError("interrupted")
        original(file, data)
        if stage == "after-lock" and file.name == "lock.json":
            raise OSError("lost completion")

    with monkeypatch.context() as patch:
        patch.setattr(edits, "replace_file", interrupt)
        env(root, *args, "--apply", preview["preview"], code=5)
    journal = pending.read_bytes()
    lock = path.with_name("lock.json")
    before = path.read_bytes(), lock.read_bytes()

    def held():
        assert (path.read_bytes(), lock.read_bytes()) == before and pending.exists()

    removed = choices.pop("gpt-6-luna")
    env(root, "init", code=2)
    held()
    choices["gpt-6-luna"] = removed
    with monkeypatch.context() as patch:
        patch.setattr(host, "host_report", lambda: dict(cli_version="changed"))
        env(root, "init", code=3)
        held()
    bad = json.loads(journal)
    bad["documents"]["after"]["team.toml"] += "\n# unrelated change\n"
    pending.write_text(json.dumps(bad))
    env(root, "init", code=3)
    held()
    pending.write_bytes(journal)
    env(root, "init")
    assert not pending.exists()
    assert install.read_lock(path.parent)["files"]["team.toml"]["text"] == path.read_text()
    assert env(root, *args[:3])["settings"]["before"] == preview["proposed"]
    assert env(root, "root", "settings", "second")["settings"]["unavailable"]


@pytest.mark.parametrize("stage", ["team.toml", "lock.json", "after-lock"])
def test_legacy_reader_cannot_finish_scoped_edit(team, env, monkeypatch, stage):
    from harness import edits, install

    root, path, _ = team
    pending = path.with_name(edits.PENDING)
    original = edits.replace_file
    args = ("root", "settings", "engine", "--effort", "high")
    preview = env(root, *args)["settings"]

    def interrupt(file, data):
        if file.name == stage:
            raise OSError("interrupted")
        original(file, data)
        if stage == "after-lock" and file.name == "lock.json":
            raise OSError("lost completion")

    def snapshot():
        return {p: p.read_bytes() for p in path.parent.rglob("*") if p.is_file()}

    with monkeypatch.context() as patch:
        patch.setattr(edits, "replace_file", interrupt)
        env(root, *args, "--apply", preview["preview"], code=5)
    saved = snapshot()
    wire = json.loads(saved[pending])
    # Both real maps are usable by the old compiler. Its init and ordinary
    # edit paths read only the top-level pair, ignoring unfamiliar fields.
    for key in ("before", "after"):
        config.compile_portable(wire["documents"][key], project=root)
        with pytest.raises(config.ConfigError, match="configuration files must be a table"):
            config.compile_portable(wire[key], project=root)
    with monkeypatch.context() as patch:
        patch.setattr(host, "host_report", lambda: dict(cli_version="other"))
        env(root, "init", code=3)
        env(root, "root", "set", "review", "--effort", "xhigh", code=3)
        assert snapshot() == saved
    env(root, "init")
    settled = snapshot()
    assert pending not in settled
    assert install.read_lock(path.parent)["files"]["team.toml"]["text"] == path.read_text()
    assert path.read_text() == wire["documents"]["after"]["team.toml"]
    env(root, "init")
    assert snapshot() == settled


def test_pending_format_is_unambiguous():
    from harness import edits, install

    plain = dict(
        before={"name": "old"}, after={"name": "new"}, template="test", old_lock="{}", pins={}
    )
    assert edits._read_pending(json.dumps(plain)) == plain
    scoped = dict(plain, root_settings={"seat": "engine"})
    text = edits._pending_text(scoped)
    wire = json.loads(text)
    for bad in (
        dict(wire, format="future"),
        dict(wire, before=plain["before"]),
        dict(wire, after=plain["after"]),
        dict(wire, documents={"before": {}}),
        {k: v for k, v in wire.items() if k != "root_settings"},
        scoped,
    ):
        with pytest.raises(install.InstallConflict):
            edits._read_pending(json.dumps(bad))
    with pytest.raises(install.InstallConflict):
        edits._read_pending('{"before": {},' + text[1:])
