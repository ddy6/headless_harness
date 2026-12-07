import copy
import os
import subprocess

import pytest

from harness.managed_policy import RootPermissions

RESERVATION = {"lineage": "fixture-lineage", "epoch": 2}
WORKSPACE = {"managed_workspace_write": True}
EXTRA_WRITES = {
    ".git/COMMIT_EDITMSG",
    ".git/HEAD.lock",
    ".git/index",
    ".git/index.lock",
    ".git/logs/HEAD",
    ".git/logs/refs/heads",
    ".git/objects",
    ".git/refs/heads",
    ".harness-scratch/tmp",
}


def git(worktree, *args):
    subprocess.run(["git", "-C", worktree, *args], check=True, capture_output=True, timeout=5)


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Fixture")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "fixture@example.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Fixture")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "fixture@example.invalid")
    worktree = tmp_path.resolve() / "repo"
    worktree.mkdir()
    git(worktree, "init", "--quiet", "--template=")
    git(worktree, "commit", "--allow-empty", "--quiet", "-m", "seed")
    scratch = worktree / ".harness-scratch"
    scratch.mkdir(mode=0o700)
    (scratch / "tmp").mkdir(mode=0o700)
    return worktree


def development(worktree, *, control_dirs=()):
    return RootPermissions.for_generation(
        worktree, RESERVATION, WORKSPACE, control_dirs=control_dirs, development=True
    )


def test_development_scope_is_opt_in_and_pins_retained_config(checkout):
    read_only = RootPermissions.for_generation(checkout, RESERVATION, {})
    assert read_only.binding() == {"profile": ":read-only"}
    ordinary = RootPermissions.for_generation(checkout, RESERVATION, WORKSPACE)
    assert not ordinary.development and ordinary.scratch is None
    assert set(ordinary.binding()) == {"profile", "workspace_scope_sha256"}
    assert ordinary.start_params({})["config"]["permissions"][ordinary.name]["network"] == {
        "enabled": False
    }
    with pytest.raises(ValueError, match="workspace-write"):
        RootPermissions.for_generation(checkout, RESERVATION, {}, development=True)

    policy = development(checkout, control_dirs=(checkout / ".git", checkout / ".venv"))
    assert policy.development and policy.scratch == checkout / ".harness-scratch/tmp"
    assert policy.name.startswith("harness_development_") and policy.name != ordinary.name
    binding = policy.binding()
    assert binding["profile"] == policy.name
    assert binding["development"] is True
    assert binding["approvals_reviewer"] == "auto_review"
    assert binding["workspace_scope_sha256"] != ordinary.binding()["workspace_scope_sha256"]
    params = policy.start_params({"model_reasoning_effort": "high"})
    assert params["approvalsReviewer"] == "auto_review"
    assert params["runtimeWorkspaceRoots"] == [str(checkout)]
    config = params["config"]
    assert config["model_reasoning_effort"] == "high"
    assert config["default_permissions"] == params["permissions"] == policy.name
    assert config["approvals_reviewer"] == "auto_review"
    assert config["features"]["network_proxy"] is True
    assert config["shell_environment_policy"]["set"]["TMPDIR"] == str(policy.scratch)
    profile = config["permissions"][policy.name]
    assert profile["extends"] == ":read-only"
    paths = profile["filesystem"]
    assert {path for path, mode in paths.items() if mode == "write"} == {
        str(checkout),
        *(str(checkout / path) for path in EXTRA_WRITES),
    }
    for path in (
        ".git",
        ".git/objects/info",
        ".agents",
        ".codex",
        ".harness",
        ".venv",
        ".harness-scratch",
    ):
        assert paths[str(checkout / path)] == "read"
    for path in (".aws", ".env"):
        assert paths[str(checkout / path)] == "deny"
    network = profile["network"]
    assert network["enabled"] and network["allow_local_binding"]
    assert network["domains"] == {"127.0.0.1": "allow", "localhost": "allow"}
    assert network["unix_sockets"] == {str(policy.scratch): "allow"}
    for key in (
        "allow_upstream_proxy",
        "enable_socks5",
        "enable_socks5_udp",
        "dangerously_allow_non_loopback_proxy",
        "dangerously_allow_all_unix_sockets",
    ):
        assert network[key] is False


def test_development_preflight_rejects_ambient_profile_merging_and_unqualified_managed_network(
    checkout,
):
    policy = development(checkout)
    configured = {"permissions": {"ordinary": {}}, "features": {"network_proxy": True}}
    config = {"config": configured}
    assert policy.development_config_matches(config, {"requirements": None})
    assert policy.development_config_matches(config, {"requirements": {"network": None}})
    assert not policy.development_config_matches(config, {})
    assert not policy.development_config_matches(config, {"requirements": {}})
    assert not policy.development_config_matches({}, {"requirements": None})
    assert not policy.development_config_matches(
        {"config": {**configured, "permissions": {policy.name: {}}}},
        {"requirements": None},
    )
    assert not policy.development_config_matches(
        config, {"requirements": {"network": {"dangerouslyAllowAllUnixSockets": True}}}
    )


@pytest.mark.parametrize(
    "features", [{}, {"network_proxy": False}, {"network_proxy": "true"}, None]
)
def test_development_preflight_requires_an_enabled_native_network_proxy(checkout, features):
    assert not development(checkout).development_config_matches(
        {"config": {"features": features}}, {"requirements": None}
    )


def test_development_matches_only_the_native_projection(checkout):
    policy = development(checkout)
    response = {
        "activePermissionProfile": {"id": policy.name, "extends": ":read-only"},
        "runtimeWorkspaceRoots": [str(checkout)],
        "approvalPolicy": "on-request",
        "approvalsReviewer": "auto_review",
        "sandbox": {
            "type": "workspaceWrite",
            "writableRoots": [str(checkout / path) for path in sorted(EXTRA_WRITES)],
            "networkAccess": True,
            "excludeSlashTmp": True,
            "excludeTmpdirEnvVar": True,
        },
    }
    assert policy.matches_start(response)
    for key, illegitimate in (
        ("writableRoots", []),
        ("writableRoots", [*response["sandbox"]["writableRoots"], str(checkout.parent)]),
        ("writableRoots", [str(checkout / ".git")] * len(EXTRA_WRITES)),
        ("excludeSlashTmp", False),
        ("excludeTmpdirEnvVar", False),
        ("networkAccess", False),
    ):
        changed = copy.deepcopy(response)
        changed["sandbox"][key] = illegitimate
        assert not policy.matches_start(changed)
    for key, illegitimate in (
        ("approvalPolicy", "never"),
        ("approvalsReviewer", "user"),
        ("runtimeWorkspaceRoots", [str(checkout), str(checkout.parent)]),
        ("activePermissionProfile", {"id": ":workspace"}),
    ):
        assert not policy.matches_start({**response, key: illegitimate})


def test_development_rejects_a_linked_worktree_on_either_side(checkout):
    linked = checkout.parent / "linked"
    git(checkout, "worktree", "add", "--quiet", "-b", "linked", linked)
    scratch = linked / ".harness-scratch"
    scratch.mkdir(mode=0o700)
    (scratch / "tmp").mkdir(mode=0o700)
    for worktree in (checkout, linked):
        with pytest.raises(ValueError, match="private standalone Git checkout"):
            development(worktree)


@pytest.mark.parametrize("target", ["tmp", "anchor", "worktree", "git", "ref", "object"])
def test_development_refuses_symlinked_scopes(checkout, target):
    outside = checkout.parent / "outside"
    if target in {"tmp", "anchor", "git"}:
        relative = {
            "tmp": ".harness-scratch/tmp",
            "anchor": ".harness-scratch",
            "git": ".git",
        }[target]
        path = checkout / relative
        path.rename(outside)
        path.symlink_to(outside, target_is_directory=True)
    elif target == "worktree":
        outside.symlink_to(checkout, target_is_directory=True)
        checkout = outside
    else:
        outside.write_text("synthetic")
        (
            checkout / (".git/refs/heads/unsafe" if target == "ref" else ".git/objects/unsafe")
        ).symlink_to(outside)
    with pytest.raises(ValueError, match="private standalone Git checkout and scratch"):
        development(checkout)


def test_development_does_not_provision_or_grant_insecure_scratch(checkout):
    scratch = checkout / ".harness-scratch/tmp"
    scratch.chmod(0o755)
    with pytest.raises(ValueError, match="scratch"):
        development(checkout)
    scratch.rmdir()
    with pytest.raises(ValueError, match="scratch"):
        development(checkout)
    assert not scratch.exists()


@pytest.mark.parametrize("relative", ["objects", "refs/heads", "logs/refs/heads"])
def test_development_rejects_shared_git_files(checkout, relative):
    outside = checkout.parent / "other-repo-data"
    outside.write_text("synthetic")
    os.link(outside, checkout / ".git" / relative / "shared")
    with pytest.raises(ValueError, match="private standalone Git checkout"):
        development(checkout)


def test_development_rejects_alternate_git_objects_and_nonstandard_hooks(checkout):
    alternates = checkout / ".git/objects/info/alternates"
    alternates.write_text(str(checkout.parent / "another-git/objects") + "\n")
    with pytest.raises(ValueError, match="private standalone Git checkout"):
        development(checkout)
    alternates.unlink()
    git(checkout, "config", "core.hooksPath", "./hooks")
    with pytest.raises(ValueError, match="checkout-local hooks"):
        development(checkout)


@pytest.mark.parametrize("relative", [".git/objects/runtime", ".harness-scratch/tmp/native"])
def test_development_never_overlaps_other_runtime_control_directories(checkout, relative):
    with pytest.raises(ValueError, match="private standalone Git checkout"):
        development(checkout, control_dirs=(checkout / relative,))
