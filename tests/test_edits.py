import json
import subprocess
import tomllib

import pytest

from harness import edits, install, mail, slots, store
from harness.cli import main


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
