import json
import stat
import tomllib
from concurrent.futures import ThreadPoolExecutor

import pytest

from harness import library, portable_toml
from harness.config import compile_config, preset_files
from harness.discovery import Repository


@pytest.fixture
def repos(tmp_path, monkeypatch):
    state = tmp_path / "private-state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    source, destination = (tmp_path / name for name in ("source", "destination"))
    for path in (source, destination):
        path.mkdir()
    return (
        state,
        Repository(source, source / "common", "sha1", None),
        Repository(destination, destination / "common", "sha256", None),
    )


def test_toml_roundtrip_quotes_keys_and_preserves_array_order():
    data = {
        "schema": 1,
        "active": False,
        "roles": {
            "mail.desk": {
                "peer_mail_handlers": ["relay", "reviewer"],
                "notes": '光 says "yes"\n\x7f',
                "empty": {},
            }
        },
    }
    reversed_data = dict(reversed(list(data.items())))
    rendered = portable_toml.dumps(data)
    assert portable_toml.dumps(reversed_data) == rendered
    assert tomllib.loads(rendered) == data
    with pytest.raises(ValueError, match="Unsupported portable TOML value type"):
        portable_toml.dumps({"unsupported": object()})


def test_saved_role_import_preserves_pinned_children_order_comments_and_local_layout(repos):
    state, source, destination = repos
    original = preset_files("small-team")
    first = library.save_role(source, original, "integrator", "analysis-lead")
    revised = {**original, "roles/integrator.md": "A later instruction revision.\n"}
    second = library.save_role(source, revised, "integrator", "analysis-lead")
    assert (first, second) == ("analysis-lead@1", "analysis-lead@2")
    pin = state / "headless-harness/library/roles/analysis-lead/1.json"
    before_bytes = pin.read_bytes()
    assert stat.S_IMODE(pin.stat().st_mode) == 0o600
    assert stat.S_IMODE(pin.parent.stat().st_mode) == 0o700
    assert not (state / "headless-harness/registry.sqlite3").exists()

    local = {**original, "team.toml": "# Local policy comment\n" + original["team.toml"]}
    imported = library.import_role(destination, local, first)
    assert "# Local policy comment\n" in imported["team.toml"]
    assert imported["roles/analysis-lead.md"] == original["roles/integrator.md"]
    assert imported["roles/integrator.md"] == original["roles/integrator.md"]
    source_compiled = compile_config(original)
    target_compiled = compile_config(imported)
    role = target_compiled["roles"]["analysis-lead"]
    assert role["peer_mail_handlers"] == ["relay", "reviewer"]
    assert target_compiled["roots"] == source_compiled["roots"]
    assert target_compiled["routes"] == source_compiled["routes"]
    for child in ("luna", "communicator"):
        assert target_compiled["role_revisions"][child] == source_compiled["role_revisions"][child]
    assert (
        json.loads(before_bytes)["role_revisions"]["analysis-lead"]
        == target_compiled["role_revisions"]["analysis-lead"]
    )
    assert library.import_role(destination, imported, first) == imported
    with pytest.raises(library.LibraryConflict, match="differs from the imported pin"):
        library.import_role(destination, imported, second)
    assert pin.read_bytes() == before_bytes


def test_role_export_freezes_role_level_defaults_without_inheriting_root_override(repos):
    _, source, destination = repos
    files = preset_files("small-team")
    original = tomllib.loads(files["team.toml"])
    original["defaults"]["model"] = original["roles"]["engineer"].pop("model")
    original["roots"]["engine"]["model"] = "gpt-6.2-astra"
    files["team.toml"] = portable_toml.dumps(original)
    ref = library.save_role(source, files, "engineer", "build-role")
    imported = library.import_role(destination, preset_files("small-team"), ref)
    role = compile_config(imported)["roles"]["build-role"]
    assert role["model"] == "gpt-6.2-sol" and role["effort"] == "xhigh"
    assert role["slots"]["specialist"]["activation"] == "demand"


def test_template_keeps_logical_layout_but_omits_local_worktrees_and_unrelated_assets(repos):
    _, source, destination = repos
    files = preset_files("small-team")
    original = tomllib.loads(files["team.toml"])
    original["roots"]["engine"]["worktree"] = "/Users/source/local-checkout"
    original["roots"]["engine"]["effort"] = "high"
    files["team.toml"] = portable_toml.dumps(original)
    files["lock.json"] = "unrelated private install state"
    files["private-notes.md"] = "unrelated job receipt"

    ref = library.save_template(source, files, "research-pair")
    assert ref == "research-pair@1"
    exported = library.template_files(destination, ref)
    actual = tomllib.loads(exported["team.toml"])
    assert set(exported) == set(preset_files("small-team"))
    assert "local-checkout" not in exported["team.toml"]
    assert all("worktree" not in root for root in actual["roots"].values())
    assert actual["routes"] == original["routes"]
    compiled = compile_config(exported)
    assert compiled["roots"]["engine"]["worktree"] == "."
    assert compiled["roots"]["engine"]["effort"] == "high"
    assert compiled["role_revisions"] == compile_config(files)["role_revisions"]


def test_import_does_not_override_a_local_asset_or_implicit_reviewer(repos):
    _, source, destination = repos
    files = preset_files("small-team")
    ref = library.save_role(source, files, "engineer", "analysis-lead")
    conflict = {**files, "roles/analysis-lead.md": "Existing local notes.\n"}
    with pytest.raises(library.LibraryConflict, match="differs from the imported asset"):
        library.import_role(destination, conflict, ref)
    assert conflict["roles/analysis-lead.md"] == "Existing local notes.\n"

    manifest = tomllib.loads(files["team.toml"])
    manifest["roles"]["local-reviewer"] = manifest["roles"]["luna"].copy()
    manifest["defaults"]["reviewer"] = "local-reviewer"
    conflict = {**files, "team.toml": portable_toml.dumps(manifest)}
    with pytest.raises(library.LibraryConflict, match="requires implicit reviewer"):
        library.import_role(destination, conflict, ref)


def test_template_and_roles_use_the_same_exact_pins_with_an_injected_catalog(repos):
    _, source, destination = repos
    files = preset_files("small-team")
    manifest = tomllib.loads(files["team.toml"])
    manifest["roles"]["communicator"]["model"] = "custom-relay"
    files["team.toml"] = portable_toml.dumps(manifest)
    models = {
        "gpt-6.2-sol": ["xhigh"],
        "gpt-6.2-astra": ["high"],
        "gpt-6.3-astra": ["high"],
        "gpt-6-luna": ["medium"],
        "custom-relay": ["medium"],
    }
    one = {"source": "source-a", "models": models}
    two = {"source": "source-b", "models": models}
    template_ref = library.save_template(source, files, "team", catalog=one)
    template = library.template_files(destination, template_ref, catalog=two)
    role_ref = library.save_role(source, files, "integrator", "role", catalog=one)
    imported = library.import_role(destination, files, role_ref, catalog=two)
    target_pins = compile_config(imported, catalog=two)["role_revisions"]
    assert (
        target_pins["communicator"]
        == compile_config(template, catalog=two)["role_revisions"]["communicator"]
    )


def test_modified_revision_and_symlinked_pin_are_rejected(repos):
    state, source, destination = repos
    files = preset_files("small-team")
    ref = library.save_template(source, files, "team")
    pin = state / "headless-harness/library/templates/team/1.json"
    original = pin.read_bytes()
    document = json.loads(original)
    document["files"]["roles/luna.md"] = "Tampered content.\n"
    pin.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(library.LibraryConflict, match="mismatched identity or digest"):
        library.template_files(destination, ref)
    pin.write_bytes(original)
    elsewhere = state / "outside-library.json"
    pin.rename(elsewhere)
    pin.symlink_to(elsewhere)
    with pytest.raises(library.LibraryConflict, match="Unsafe private state path"):
        library.template_files(destination, ref)
    assert elsewhere.read_bytes() == original


def test_version_writers_do_not_overwrite_existing_pins(repos):
    state, source, destination = repos
    files = preset_files("small-team")
    with ThreadPoolExecutor(max_workers=3) as workers:
        refs = list(
            workers.map(
                lambda repo: library.save_template(repo, files, "team"),
                (source, destination, source),
            )
        )
    assert set(refs) == {"team@1", "team@2", "team@3"}
    assert all(
        library.template_files(destination, ref) == library.template_files(source, refs[0])
        for ref in refs
    )
    revision_files = list((state / "headless-harness/library/templates/team").iterdir())
    assert {path.name for path in revision_files} == {"1.json", "2.json", "3.json"}


@pytest.mark.parametrize("reference", ["team", "team@0", "../team@1", "team@01", "/team@1"])
def test_read_requires_explicit_safe_pin_and_never_creates_storage(repos, reference):
    state, _, destination = repos
    with pytest.raises(library.LibraryConflict, match="explicit library revision"):
        library.template_files(destination, reference)
    assert not state.exists()


@pytest.mark.parametrize(
    "nonportable",
    [
        "-----BEGIN OPENSSH PRIVATE KEY-----",
        "OPENAI_API_KEY=sk-proj-synthetic-example-not-a-real-key",
        'password = "synthetic-password-value"',
        "Authorization: Bearer mock-obvious-key-value",
        "Load /Users/source/private/runtime.json",
        "Use C:\\Users\\local\\private.json",
        "Native root 3c09c31b-880c-4b8a-a7ec-477483f91da2",
        "Read /private/var/folders/opaque/local.db",
    ],
)
def test_refuses_recognizable_nonportable_prose_with_filename_only(repos, nonportable):
    state, source, _ = repos
    files = preset_files("small-team")
    files["roles/engineer.md"] += nonportable + "\n"
    for write in (
        lambda: library.save_template(source, files, "team"),
        lambda: library.save_role(source, files, "engineer", "renamed"),
    ):
        with pytest.raises(library.LibraryConflict, match="Nonportable instruction text") as error:
            write()
        assert "roles/engineer.md" in str(error.value)
        assert nonportable not in str(error.value)
        assert not state.exists()


def test_preserves_portable_environment_placeholders_and_rejects_relocated_lock_text(repos):
    _, source, destination = repos
    files = preset_files("small-team")
    files["roles/engineer.md"] += '\nexport OPENAI_API_KEY="$OPENAI_API_KEY"\n'
    ref = library.save_role(source, files, "engineer", "environment-aware")
    merged = library.import_role(destination, preset_files("small-team"), ref)
    assert merged["roles/environment-aware.md"] == files["roles/engineer.md"]

    manifest = tomllib.loads(files["team.toml"])
    manifest["roles"]["engineer"]["instructions"] = "lock.json"
    files["team.toml"] = portable_toml.dumps(manifest)
    files["lock.json"] = "private lock body"
    with pytest.raises(library.LibraryConflict, match="cannot be exported as instructions"):
        library.save_role(source, files, "engineer", "renamed")
