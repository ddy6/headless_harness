import json
from pathlib import Path

import pytest

from harness import config, portable_toml
from harness.config import ConfigError, compile_config, preset_files, read_config


@pytest.fixture
def preset():
    return preset_files("small-team")


@pytest.fixture
def directory(tmp_path, preset):
    directory = tmp_path / ".harness"
    for name, text in preset.items():
        asset = directory / name
        asset.parent.mkdir(parents=True, exist_ok=True)
        asset.write_text(text, encoding="utf-8")
    return directory


def change_manifest(preset, target, replacement):
    assert target in preset["team.toml"]
    return {**preset, "team.toml": preset["team.toml"].replace(target, replacement, 1)}


def test_preset_compiles_declared_roles_routes_and_child_capacity(preset):
    assert set(preset) == {
        "team.toml",
        *(
            f"roles/{name}.md"
            for name in ("engineer", "integrator", "luna", "communicator", "deep-review")
        ),
    }
    compiled = compile_config(preset)
    engine, review = (compiled["roots"][alias] for alias in ("engine", "review"))
    assert (engine["role"], engine["model"], engine["effort"]) == (
        "engineer",
        "gpt-6.2-sol",
        "xhigh",
    )
    assert (review["role"], review["model"], review["effort"]) == (
        "integrator",
        "gpt-6.3-astra",
        "high",
    )
    assert engine["peer_mail_handlers"] == ["reviewer"]
    assert review["peer_mail_handlers"] == ["relay", "reviewer"]
    assert engine["slots"]["specialist"]["activation"] == "demand"
    assert engine["slots"]["specialist"]["role"] == "deep-review"
    assert review["slots"]["relay"]["activation"] == "startup"
    assert review["slots"]["relay"]["role"] == "communicator"
    for root in (engine, review):
        assert list(root["slots"]).count("reviewer") == 1
        assert root["slots"]["reviewer"]["activation"] == "startup"
        assert root["slots"]["reviewer"]["count"] == 1
        assert root["slots"]["reviewer"]["role_revision"] == compiled["role_revisions"]["luna"]
        assert root["native_slot_cap"] == 2
    assert compiled["routes"] == {
        "by_role": {"engineer": ["integrator"], "integrator": ["engineer"]}
    }
    assert compiled["catalog_source"] == "bundled-fixture"
    assert compiled["defaults"]["wake"] == "auto"
    assert compiled["digest"] == "2239530a41cbf7013484d677359ad4163856abbd58e55a1370877278bc5ee1fb"
    assert (
        engine["role_revision"]
        == "9a50a034b66322c032c8c5f9281933cb9111e9148d2f80b6789888f536cc0f8b"
    )
    assert (
        review["role_revision"]
        == "72d218a27575f07c72df7ab2dbcafbf7e238884f352a922071f0ecc2f5091e7b"
    )
    assert config.seat_provider(preset, "engine") == ("codex", "legacy-default")
    assert "provider" not in engine and "provider" not in review
    assert json.loads(json.dumps(compiled)) == compiled


def test_mixed_preset_keeps_codex_role_and_resolves_qwen_native_defaults():
    files = preset_files("mixed-team")
    compiled = compile_config(files)
    assert (
        compiled["roots"]["engine"] == compile_config(preset_files("small-team"))["roots"]["engine"]
    )
    assert config.seat_provider(files, "analysis") == ("qwen", "roots.analysis.provider")
    qwen = compiled["roots"]["analysis"]
    assert (qwen["provider"], qwen["role"], qwen["model"], qwen["effort"]) == (
        "qwen",
        "qwen-operator",
        None,
        None,
    )
    assert qwen["provenance"] == {
        "model": "native-default",
        "effort": "native-default",
        "provider": "roots.analysis.provider",
    }
    assert qwen["slots"] == qwen["slot_support"] == {} and qwen["native_slot_cap"] == 0
    assert qwen["peer_mail_handlers"] == []


def test_models_and_optional_children_are_provider_local():
    files = preset_files("mixed-team")
    original = config._manifest(files["team.toml"])
    original["defaults"].update(model="codex-custom", effort="high")
    original["roles"]["engineer"].pop("model")
    original["roles"]["qwen-operator"].update(
        model="qwen/provider-model",
        slots={"optional": {"role": "deep-review", "activation": "demand"}},
    )
    original["roots"]["analysis"]["model"] = "qwen/seat-model"
    files["team.toml"] = portable_toml.dumps(original)
    with pytest.raises(ConfigError, match="codex-custom"):
        compile_config(files)
    preview = compile_config(files, validate_codex=False)
    analysis = preview["roots"]["analysis"]
    assert analysis["effort"] is None
    assert (
        analysis["model"] == "qwen/seat-model"
        and analysis["provenance"]["model"] == "roots.analysis.model"
    )
    assert analysis["slots"]["optional"]["role"] == "deep-review"
    assert analysis["slot_support"]["optional"]["status"] == "unavailable"
    assert analysis["native_slot_cap"] == 0
    launch = compile_config(
        files, overrides={"analysis": {"model": "host/selected"}}, validate_codex=False
    )
    assert launch["roots"]["analysis"]["model"] == "host/selected"
    assert launch["roots"]["analysis"]["provenance"]["model"] == "overrides.analysis.model"
    assert launch["roots"]["engine"] == preview["roots"]["engine"]


@pytest.mark.parametrize("value", ['""', '"other"', "true"])
def test_seat_provider_rejects_invalid_explicit_values(value):
    files = change_manifest(
        preset_files("mixed-team"), 'provider = "qwen"\nrole', f"provider = {value}\nrole"
    )
    with pytest.raises(ConfigError, match=r"roots\.analysis\.provider"):
        config.seat_provider(files, "analysis")
    with pytest.raises(ConfigError, match=r"roots\.analysis\.provider"):
        compile_config(files)


@pytest.mark.parametrize(
    ("target", "replacement", "message"),
    [
        ('role = "qwen-operator"', 'role = "engineer"', "selects qwen.*requires codex"),
        ('provider = "qwen"\nrole', 'provider = "codex"\nrole', "selects codex.*requires qwen"),
        (
            'provider = "qwen"\nrole',
            'provider = "qwen"\neffort = "high"\nrole',
            "no qualified Qwen mapping",
        ),
        (
            'provider = "qwen"\ninstructions',
            'provider = "qwen"\neffort = "high"\ninstructions',
            "no qualified Qwen mapping",
        ),
        (
            'provider = "qwen"\ninstructions',
            'provider = "qwen"\npeer_mail_handlers = ["reviewer"]\ninstructions',
            "managed peer mail",
        ),
        (
            "[roots.engine]",
            '[roles.qwen-operator.slots.required]\nrole = "luna"\nactivation = "startup"\n[roots.engine]',
            "requires a startup child",
        ),
    ],
)
def test_qwen_rejects_incompatible_role_or_required_settings(target, replacement, message):
    files = change_manifest(preset_files("mixed-team"), target, replacement)
    with pytest.raises(ConfigError, match=message):
        compile_config(files)


def test_qwen_needs_no_codex_roles_and_rejects_effort_override():
    files = {
        "team.toml": 'schema = 1\nteam = "qwen-only"\n[roles.operator]\nkind = "root"\n'
        'provider = "qwen"\ninstructions = "role.md"\n[roots.analysis]\nrole = "operator"\nprovider = "qwen"\n',
        "role.md": "Work on the operator's question.",
    }
    assert compile_config(files, catalog={})["roots"]["analysis"]["model"] is None
    with pytest.raises(ConfigError, match=r"overrides\.analysis\.effort.*Qwen"):
        compile_config(files, overrides={"analysis": {"effort": "medium"}})


def test_each_field_resolves_independently_and_overrides_stay_on_their_root(preset):
    files = change_manifest(
        preset, "[defaults]\n", '[defaults]\nmodel = "gpt-6.2-sol"\neffort = "medium"\n'
    )
    files = change_manifest(files, 'model = "gpt-6.2-sol"\neffort = "xhigh"', 'effort = "xhigh"')
    files = change_manifest(files, "[roots.engine]\n", '[roots.engine]\neffort = "high"\n')
    files["team.toml"] += '\n[roots.other]\nrole = "engineer"\nworktree = "../other-worktree"\n'
    base = compile_config(files)
    assert base["roots"]["engine"]["provenance"] == {
        "model": "defaults.model",
        "effort": "roots.engine.effort",
    }
    assert base["roots"]["other"]["provenance"] == {
        "model": "defaults.model",
        "effort": "roles.engineer.effort",
    }

    overrides = {"engine": {"model": "gpt-6.2-astra"}, "review": {"effort": "xhigh"}}
    result = compile_config(files, overrides=overrides)
    engine = result["roots"]["engine"]
    assert (engine["model"], engine["effort"]) == ("gpt-6.2-astra", "high")
    assert engine["provenance"] == {
        "model": "overrides.engine.model",
        "effort": "roots.engine.effort",
    }
    assert result["roots"]["review"]["provenance"]["effort"] == "overrides.review.effort"
    assert result["roots"]["other"] == base["roots"]["other"]
    assert result["roots"]["other"]["worktree"] == "../other-worktree"
    assert result["role_revisions"] == base["role_revisions"]
    assert result["digest"] != base["digest"]
    engine["slots"]["reviewer"]["count"] = 5
    assert result["roots"]["other"]["slots"]["reviewer"]["count"] == 1
    assert result["roles"]["engineer"]["slots"]["reviewer"]["count"] == 1


def test_team_effort_is_used_when_other_layers_omit_it(preset):
    files = change_manifest(preset, "[defaults]\n", '[defaults]\neffort = "medium"\n')
    files = change_manifest(files, 'effort = "xhigh"\n', "")
    engine = compile_config(files)["roots"]["engine"]
    assert engine["effort"] == "medium"
    assert engine["provenance"]["effort"] == "defaults.effort"


def test_validation_uses_the_final_model_effort_pair_and_reports_both_sources(preset):
    with pytest.raises(
        ConfigError, match=r"roles\.engineer\.effort.*overrides\.engine\.model.*bundled-fixture"
    ):
        compile_config(preset, overrides={"engine": {"model": "gpt-6-luna"}})
    result = compile_config(
        preset, overrides={"engine": {"model": "gpt-6-luna", "effort": "medium"}}
    )
    assert result["roots"]["engine"]["effort"] == "medium"
    with pytest.raises(ConfigError, match="unknown root"):
        compile_config(preset, overrides={"other": {"effort": "high"}})


def test_injected_catalog_controls_models_and_capacity(preset):
    models = {
        "gpt-6-luna": ["medium"],
        "gpt-6.1-terra": ["medium"],
        "gpt-6.2-astra": ["high"],
        "gpt-6.3-astra": ["high"],
        "custom-native-model": ["xhigh"],
    }
    overrides = {"engine": {"model": "custom-native-model"}}
    assert (
        compile_config(preset, overrides=overrides, catalog=models)["catalog_source"]
        == "injected-catalog"
    )
    structured = {"source": "target-catalog", "models": models, "max_children": 2}
    assert (
        compile_config(preset, overrides=overrides, catalog=structured)["catalog_source"]
        == "target-catalog"
    )
    with pytest.raises(
        ConfigError,
        match=r"roots\.engine requests 2 children, exceeding target-catalog max_children \(1\)",
    ):
        compile_config(preset, overrides=overrides, catalog={**structured, "max_children": 1})
    with pytest.raises(ConfigError, match=r"roles\.luna\.model.*target-catalog"):
        compile_config(
            preset,
            overrides=overrides,
            catalog={**structured, "models": {**models, "gpt-6-luna": []}},
        )


@pytest.mark.parametrize(
    ("target", "replacement", "error"),
    [
        ("schema = 1", "schema = true", "schema = 1"),
        (
            'reviewer = "luna"',
            'reviewer = "engineer"',
            "defaults.reviewer must reference a child role",
        ),
        ("slots.specialist", "slots.reviewer", "duplicates the implicit reviewer"),
        (
            'role = "deep-review"',
            'role = "integrator"',
            "specialist.role must reference a child role",
        ),
        ('activation = "demand"', 'activation = "manual"', "activation must be startup or demand"),
        ("count = 1", "count = 0", "count must be an integer"),
        ("count = 1", "count = true", "count must be an integer"),
        ('["relay", "reviewer"]', '["relay", "relay"]', "duplicate entries"),
        ('["relay", "reviewer"]', '["missing"]', "unknown slot 'missing'"),
        (
            'role = "communicator"\nactivation = "startup"\ncount = 1',
            'role = "communicator"\nactivation = "startup"\ncount = 2',
            "one child with the peer-mail duty",
        ),
        ('role = "communicator"', 'role = "deep-review"', "one child with the peer-mail duty"),
        (
            '[roots.engine]\nrole = "engineer"',
            '[roots.engine]\nrole = "luna"',
            "role must reference a root role",
        ),
        ('engineer = ["integrator"]', 'engineer = ["luna"]', "must connect root roles"),
        ("[defaults]\n", "[defaults]\nmax_children = 1\n", "exceeding defaults.max_children"),
        (
            "[roots.engine]\n",
            "[roots.engine]\nmax_children = 1\n",
            "exceeding roots.engine.max_children",
        ),
        (
            'model = "gpt-6-luna"\neffort = "medium"',
            'model = "gpt-6-luna"',
            "fixed model and effort",
        ),
    ],
)
def test_invalid_manifests_fail_with_context(preset, target, replacement, error):
    with pytest.raises(ConfigError, match=error):
        compile_config(change_manifest(preset, target, replacement))


def test_digest_is_deterministic_and_root_revisions_pin_their_child_assets(preset):
    original = compile_config(preset)
    reversed_files = dict(reversed(list(preset.items())))
    reversed_files["unmanaged.txt"] = "Ignore this unrelated asset."
    assert compile_config(reversed_files) == original
    modified = compile_config({**preset, "roles/communicator.md": "Updated assignment."})
    assert modified["digest"] != original["digest"]
    assert modified["role_revisions"]["communicator"] != original["role_revisions"]["communicator"]
    assert modified["role_revisions"]["integrator"] != original["role_revisions"]["integrator"]
    assert modified["role_revisions"]["engineer"] == original["role_revisions"]["engineer"]


def test_compile_never_reads_files_or_resources(preset, monkeypatch):
    def unexpected_access(*args, **kwargs):
        pytest.fail("compilation tried to read the filesystem")

    monkeypatch.setattr(config.resources, "files", unexpected_access)
    monkeypatch.setattr(Path, "open", unexpected_access)
    assert compile_config(preset)["schema"] == 1


def test_reads_only_referenced_assets_including_contained_symlinks(directory, preset):
    role = directory / "roles/engineer.md"
    alternate = role.with_name("alternate.md")
    role.rename(alternate)
    role.symlink_to(alternate.name)
    (directory / "lock.json").write_bytes(b"\xff")
    outside_link = directory / "roles/unused.md"
    outside_link.symlink_to(directory.parent / "missing-outside.md")
    assert read_config(directory) == preset


@pytest.mark.parametrize("asset", ["roles/engineer.md", "team.toml"])
def test_read_rejects_symlink_escape(directory, asset):
    source = directory / asset
    outside = directory.parent / "outside.txt"
    source.rename(outside)
    source.symlink_to(outside)
    with pytest.raises(ConfigError, match="escapes the bundle"):
        read_config(directory)


def test_read_rejects_configuration_directory_symlink(directory):
    alias = directory.parent / "redirected"
    alias.symlink_to(directory, target_is_directory=True)
    with pytest.raises(ConfigError, match="directory must not be a symbolic link"):
        read_config(alias)


@pytest.mark.parametrize(
    "path", ["../outside.md", "roles/../luna.md", "/private/outside.md", "C:\\outside.md"]
)
def test_read_and_compile_reject_lexical_path_escapes(directory, preset, path):
    files = change_manifest(preset, '"roles/engineer.md"', json.dumps(path))
    (directory / "team.toml").write_text(files["team.toml"], encoding="utf-8")
    with pytest.raises(ConfigError, match="portable relative path"):
        read_config(directory)
    with pytest.raises(ConfigError, match="portable relative path"):
        compile_config(files)


def test_missing_asset_and_unknown_preset_report_which_input_failed(directory, preset):
    (directory / "roles/engineer.md").unlink()
    with pytest.raises(ConfigError, match="roles/engineer.md"):
        read_config(directory)
    del preset["roles/engineer.md"]
    with pytest.raises(ConfigError, match="roles/engineer.md"):
        compile_config(preset)
    with pytest.raises(ConfigError, match="unknown template"):
        preset_files("../small-team")
