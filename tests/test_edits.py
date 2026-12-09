import json
import subprocess
import tomllib

import pytest
from test_maintenance import retire

from harness import config, edits, install, mail, slots, store
from harness.cli import main
from harness.discovery import deployment_for, discover


@pytest.fixture
def operator(tmp_path, monkeypatch, capsys):
    project = tmp_path / "work"
    subprocess.run(["git", "init", "-q", project], check=True)
    monkeypatch.chdir(project)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private"))

    def command(*args, expected=0):
        assert main(["--json", *args]) == expected
        return json.loads(capsys.readouterr().out)

    command("init")
    return project, command


def test_edit_roles_slots_handlers_and_seat_defaults_with_comments(operator, monkeypatch):
    project, cmd = operator
    manifest = project / ".harness/team.toml"
    text = manifest.read_text().replace(
        'model = "gpt-6.1-terra"', 'model = "gpt-6.1-terra" # preserve comment'
    )
    manifest.write_text(text)
    cmd("role", "create", "liaison", "--from", "communicator", "--dry-run")
    assert manifest.read_text() == text
    cmd("role", "create", "liaison", "--from", "communicator")
    cmd("role", "set", "liaison", "--model", "gpt-6.2-sol", "--effort", "medium")
    cmd("role", "slot", "add", "engineer", "dispatch", "--role", "liaison", "--on", "startup")
    cmd("role", "mail", "set", "engineer", "--primary", "dispatch", "--fallback", "reviewer")
    p = cmd("role", "slot", "list", "engineer")
    assert p["result"]["dispatch"]["role"] == "liaison"
    cmd("root", "add", "models", "--role", "engineer")
    cmd("root", "set", "models", "--effort", "high", "--worktree", ".")
    roster = cmd("root", "list")
    assert roster["roots"]["models"]["effort"] == "high"
    cmd("root", "unset", "models", "effort")
    cmd("role", "slot", "remove", "engineer", "dispatch", expected=2)
    cmd("role", "mail", "set", "engineer", "--primary", "reviewer")
    cmd("role", "slot", "set", "engineer", "dispatch", "--on", "demand")
    cmd("role", "slot", "remove", "engineer", "dispatch")
    assert "# preserve comment" in manifest.read_text()
    editor = project / "fixture-editor"
    editor.write_text("#!/bin/sh\nprintf '\\nOperator instructions.\\n' >> \"$1\"\n")
    editor.chmod(0o700)
    monkeypatch.setenv("EDITOR", str(editor))
    cmd("role", "edit", "liaison")
    assert (project / ".harness/roles/liaison.md").read_text().endswith("Operator instructions.\n")
    frozen = manifest.read_bytes()
    assert all(row["action"] == "unchanged" for row in cmd("init")["files"])
    assert manifest.read_bytes() == frozen
    assert cmd("root", "list")["roots"]["models"]["effort"] == "xhigh"


def test_mixed_preset_edits_and_saved_template_use_normal_cli(operator, tmp_path, monkeypatch):
    project, cmd = operator
    cmd("init", "--template", "mixed-team")
    directory = project / ".harness"
    original = (directory / "team.toml").read_bytes()
    preview = cmd("root", "set", "analysis", "--model", "vendor/model", "--dry-run")
    assert preview["affected_seats"] == ["analysis"]
    assert (directory / "team.toml").read_bytes() == original
    cmd("root", "set", "analysis", "--model", "vendor/model")
    cmd("root", "add", "reader", "--role", "qwen-operator", "--provider", "qwen")
    cmd("root", "unset", "reader", "provider", expected=2)
    cmd("root", "add", "bad", "--role", "engineer", "--provider", "qwen", expected=2)
    reference = cmd("role", "save", "qwen-operator", "--as", "reader-role")["result"]
    cmd("role", "import", reference, "--apply")
    template = cmd("template", "save", "mixed-copy")["result"]
    source = config.compile_config(config.read_config(directory))

    copy = tmp_path / "second-worktree"
    subprocess.run(["git", "init", "-q", copy], check=True)
    monkeypatch.chdir(copy)
    cmd("init", "--template", template)
    target = config.compile_config(config.read_config(copy / ".harness"))
    assert target["roots"] == source["roots"]
    assert target["role_revisions"] == source["role_revisions"]
    assert target["roles"]["reader-role"]["provider"] == "qwen"
    assert target["roots"]["analysis"]["model"] == "vendor/model"


def test_provider_changes_on_recorded_seat_require_explicit_new_lineage(operator):
    project, cmd = operator
    cmd("init", "--template", "mixed-team")
    deployment = deployment_for(discover(project))
    directory = project / ".harness"
    spec = config.compile_config(config.read_config(directory))["roots"]["engine"]
    with store.connect(deployment.directory, deployment.id) as db:
        reservation = store.reserve_launch(
            db,
            "engine",
            expected_epoch=0,
            config_digest="fixture-config",
            role_revision=spec["role_revision"],
            worktree=str(project),
            spec=spec,
        )
        store.launch_attempt(db, reservation)
        store.commit_binding(
            db,
            reservation,
            parent="original-thread",
            endpoint="fixture",
            policy={"fixture": True},
            children=[],
        )

    manifest = directory / "team.toml"
    before = manifest.read_bytes()
    for phase in ("active", "retired"):
        if phase == "retired":
            with store.connect(deployment.directory, deployment.id) as db:
                retire(
                    db, mail.Root(reservation["lineage"], reservation["epoch"], "original-thread")
                )
        response = cmd(
            "root", "set", "engine", "--provider", "qwen", "--role", "qwen-operator", expected=3
        )
        assert "--new-lineage" in response["message"] and manifest.read_bytes() == before

    cmd("root", "add", "engine", "--provider", "qwen", "--role", "qwen-operator", "--new-lineage")
    assert config.seat_provider(config.read_config(directory), "engine") == (
        "qwen",
        "roots.engine.provider",
    )
    with store.connect(deployment.directory, deployment.id, readonly=True) as db:
        rows = db.execute("SELECT id,epoch,retired FROM lineages WHERE alias='engine'").fetchall()
        assert [tuple(row) for row in rows] == [(reservation["lineage"], 1, 1)]


def test_conflicted_new_asset_never_creates_a_pending_edit(operator):
    project, cmd = operator
    asset = project / ".harness/roles/new.md"
    asset.write_text("Operator file.")
    cmd("role", "create", "new", "--from", "engineer", expected=3)
    assert asset.read_text() == "Operator file."
    assert not (project / ".harness" / edits.PENDING).exists()


def test_incomplete_edit_resumes_to_same_revisions_via_init(operator, monkeypatch):
    project, cmd = operator
    original = edits.replace_file

    def interrupt(path, text):
        if path.name == "lock.json":
            raise OSError("fixture interruption before lock")
        original(path, text)

    with monkeypatch.context() as patch:
        patch.setattr(edits, "replace_file", interrupt)
        cmd("role", "create", "new", "--from", "engineer", expected=5)
    assert (project / ".harness" / edits.PENDING).exists()
    cmd("init")
    assert not (project / ".harness" / edits.PENDING).exists()
    assert "new" in install.read_lock(project / ".harness")["role_revisions"]


def test_complex_layout_offers_explicit_merge_and_preserves_source():
    source = '[role]\nvalue = [\n  "one", # comment\n]\n'
    before = tomllib.loads(source)
    with pytest.raises(install.InstallConflict) as exc:
        edits.edit_manifest_text(source, before, {"role": {"value": ["two"]}})
    assert '+value = ["two"]' in exc.value.files[0]["incoming_diff"]


def test_slot_uncertainty_and_native_closure(active):
    db, _, root, _ = active
    req = slots.request(db, root, "specialist")
    with pytest.raises(store.StateConflict):
        slots.request(db, root, "specialist")
    with pytest.raises(store.UnresolvedEffect):
        slots.close(db, root, req["intent"], child=None, receipt="uncertain", verified_absent=False)
    child = {**req, "child": "bound-specialist", "duties": ["frozen-review"]}
    with pytest.raises(store.StateConflict):
        slots.adopt(db, root, req["intent"], {**child, "parent": "stranger"}, receipt="bad")
    slots.adopt(db, root, req["intent"], child, receipt="ready")
    with pytest.raises(store.StateConflict):
        slots.request(db, root, "specialist")
    slots.close(
        db, root, req["intent"], child=child["child"], receipt="native-closed", verified_absent=True
    )
    again = slots.request(db, root, "specialist")
    assert again["intent"] != req["intent"] and again["ordinal"] == req["ordinal"]
    with pytest.raises(store.StateConflict):
        slots.adopt(db, root, again["intent"], child, receipt="same-identity")


def test_named_grant_is_directional_and_revocation_holds_published_mail(active):
    db, directory, engine, review = active
    mail.approve_roles(db, {})
    mail.grant_lineages(db, "engine", "review", allowed=True)
    m = mail.publish(db, directory, engine, to="review", kind="question", body={})
    with pytest.raises(store.StateConflict):
        mail.publish(db, directory, review, to="engine", kind="work", body={})
    mail.grant_lineages(db, "engine", "review", allowed=False)
    assert mail.claim(db, review, m["id"]) is None
    assert mail.inbox(db, "review")[0]["status"] == "held"
