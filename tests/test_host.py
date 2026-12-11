import json
from copy import deepcopy
from pathlib import Path
from subprocess import TimeoutExpired
from sys import executable

import pytest

from harness import host
from harness.config import compile_config, preset_files

_HELP = "Usage: codex [OPTIONS] [PROMPT]\n  --cd <DIR>\n  --model <MODEL>\n  --config <key=value>\n"


def fake_codex(tmp_path, responses):
    path = tmp_path / "fake codex"
    log = tmp_path / "probe.log"
    path.write_text(
        f"#!{executable}\n"
        "import json, sys\n"
        f"with open({str(log)!r}, 'a', encoding='utf-8') as log:\n"
        "    print(json.dumps(sys.argv[1:]), file=log)\n"
        f"response = {responses!r}.get(tuple(sys.argv[1:]))\n"
        "if response is None:\n"
        "    sys.exit(2)\n"
        "print(response)\n",
        encoding="utf-8",
    )
    path.chmod(0o700)
    return path, log


def test_host_reads_only_local_interface_and_sanitizes_bundled_catalog(tmp_path, monkeypatch):
    payload = {
        "models": [
            {
                "slug": "gpt-test",
                "supported_reasoning_levels": [
                    {"effort": "high", "description": "hidden-effort-description"},
                    {"effort": "medium"},
                    {"effort": "high"},
                ],
                "base_instructions": "hidden-model-instructions",
            }
        ]
    }
    cli, log = fake_codex(
        tmp_path,
        {
            ("--version",): "codex-cli 0.173.0",
            ("--help",): _HELP,
            ("debug", "models", "--bundled"): json.dumps(payload),
        },
    )
    monkeypatch.setattr(host.shutil, "which", lambda name: str(cli))
    monkeypatch.setattr(host.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(host.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(host.platform, "mac_ver", lambda: ("26.2", ("", "", ""), "arm64"))

    report = host.host_report()
    assert report["cli_path"] == str(cli)
    assert report["cli_version"] == "0.173.0"
    assert report["native_launch_available"] and report["reference"]["matches_host"]
    assert (
        report["actor_attestation"]
        == report["writer_attestation"]
        == report["loaded_policy"]
        == "unverified"
    )
    assert report["wake_mode"] == "manual-return" and report["job_mode"] == "session-local"
    assert report["reference"]["clean_startup_luna"] == "observed"
    assert report["models"] == {"gpt-test": ["high", "medium"]}
    assert (
        report["models_source"] == "binary-bundled" and report["model_entitlement"] == "unverified"
    )
    assert "hidden-" not in json.dumps(report)
    assert [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] == [
        ["--version"],
        ["--help"],
        ["debug", "models", "--bundled"],
    ]


def test_absent_codex_is_unavailable_without_a_probe(monkeypatch):
    monkeypatch.setattr(host.shutil, "which", lambda name: None)
    monkeypatch.setattr(host.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected probe"))
    report = host.host_report()
    assert report["cli_path"] is None and report["cli_version"] is None
    assert not report["native_launch_available"]
    assert report["launch_problem"] == "codex-not-found"
    assert report["models"] is None and report["models_source"] == "unknown"


@pytest.mark.parametrize(
    ("version", "help_text", "expected"),
    [
        ("unknown-cli", _HELP, "version-probe-unavailable"),
        ("codex-cli 0.173.0", "exec --model --cd --config", "interactive-options-unavailable"),
    ],
)
def test_fake_cli_with_wrong_interface_fails_closed(
    tmp_path, monkeypatch, version, help_text, expected
):
    cli, _ = fake_codex(tmp_path, {("--version",): version, ("--help",): help_text})
    monkeypatch.setattr(host.shutil, "which", lambda name: str(cli))
    report = host.host_report()
    assert not report["native_launch_available"]
    assert report["launch_problem"] == expected
    assert report["models"] is None


def test_probe_timeout_is_unavailable_and_bounded(tmp_path, monkeypatch):
    cli, _ = fake_codex(tmp_path, {})
    monkeypatch.setattr(host.shutil, "which", lambda name: str(cli))

    def timeout(argv, **options):
        assert argv == [str(cli), "--version"]
        assert options["timeout"] <= 5
        raise TimeoutExpired(argv, options["timeout"])

    monkeypatch.setattr(host.subprocess, "run", timeout)
    assert host.host_report()["launch_problem"] == "version-probe-unavailable"


@pytest.mark.parametrize("bundled", [None, "invalid JSON", '{"models":[{"slug":"gpt-test"}]}'])
def test_missing_or_invalid_catalog_is_unknown_without_holding_the_cli(
    tmp_path, monkeypatch, bundled
):
    cli, _ = fake_codex(
        tmp_path,
        {
            ("--version",): "codex-cli 0.173.1",
            ("--help",): _HELP,
            ("debug", "models", "--bundled"): bundled,
        },
    )
    monkeypatch.setattr(host.shutil, "which", lambda name: str(cli))
    report = host.host_report()
    assert report["native_launch_available"] and not report["reference"]["matches_host"]
    assert report["models"] is None and report["models_source"] == "unknown"


@pytest.fixture
def launch_inputs(tmp_path):
    compiled = compile_config(preset_files("small-team"))
    roles = {
        name: tmp_path / "private assets" / f"{revision}.md"
        for name, revision in compiled["role_revisions"].items()
    }
    return compiled["roots"], roles


def packet(argv):
    return json.loads(argv[-1].split("Startup packet follows.\n", 1)[1])


def test_launch_argv_inherits_policy_and_does_not_read_or_embed_instructions(
    tmp_path, launch_inputs
):
    roots, role_paths = launch_inputs
    instructions = role_paths["engineer"]
    instructions.parent.mkdir()
    instructions.write_text("private instruction text", encoding="utf-8")
    worktree = tmp_path / "repo ; $(shell)"
    argv = host.launch_argv("/fixture/codex", worktree, roots["engine"], role_paths, alias="engine")
    assert argv[:-1] == [
        "/fixture/codex",
        "--cd",
        str(worktree),
        "--model",
        "gpt-6.2-sol",
        "--config",
        'model_reasoning_effort="xhigh"',
        "--",
    ]
    assert "private instruction text" not in argv[-1]
    assert "fork_turns none" in argv[-1]
    bootstrap = packet(argv)
    assert bootstrap["planned_child_capacity"] == 2
    assert [slot["slot"] for slot in bootstrap["startup_slots"]] == ["reviewer"]
    reviewer = bootstrap["startup_slots"][0]
    assert (reviewer["model"], reviewer["effort"], reviewer["count"]) == ("gpt-6-luna", "medium", 1)
    assert reviewer["instruction_path"] == str(role_paths["luna"])
    assert str(role_paths["deep-review"]) not in argv[-1]
    preview = host.preview_argv(argv)
    assert preview[:-1] == argv[:-1]
    assert preview[-1] == "<advisory startup packet>"
    assert str(instructions.parent) not in json.dumps(preview)


def test_startup_profile_labels_are_bound_to_revision_and_asset_namespace(tmp_path, launch_inputs):
    roots, role_paths = launch_inputs
    spec = roots["review"]

    def labels(spec, paths):
        argv = host.launch_argv("/fixture/codex", tmp_path, spec, paths, alias="review")
        return {entry["slot"]: entry["profile_label"] for entry in packet(argv)["startup_slots"]}

    original = labels(spec, role_paths)
    assert set(original) == {"reviewer", "relay"}
    assert len(set(original.values())) == 2
    assert labels(spec, role_paths) == original
    updated = deepcopy(spec)
    updated["slots"]["reviewer"]["role_revision"] = "b" * 64
    assert labels(updated, role_paths)["reviewer"] != original["reviewer"]
    assert (
        labels(spec, {**role_paths, "luna": tmp_path / "different" / "luna.md"})["reviewer"]
        != original["reviewer"]
    )


def test_launch_rejects_unbounded_roster_or_nonabsolute_role_asset(tmp_path, launch_inputs):
    roots, role_paths = launch_inputs
    spec = roots["engine"]
    with pytest.raises(ValueError, match="capacity"):
        host.launch_argv(
            "/fixture/codex", tmp_path, {**spec, "native_slot_cap": 1}, role_paths, alias="engine"
        )
    with pytest.raises(ValueError, match="absolute path"):
        host.launch_argv(
            "/fixture/codex",
            tmp_path,
            spec,
            {**role_paths, "luna": Path("relative.md")},
            alias="engine",
        )


@pytest.mark.parametrize(
    "version,available",
    [("0.173.0", True), ("0.174.0", True), ("0.175.0", True), ("9.0.0", True), ("invalid", False)],
)
def test_managed_host_versions(monkeypatch, version, available):
    from harness import managed

    report = {"native_launch_available": True, "cli_version": version, "cli_path": "/fixture/codex"}
    monkeypatch.setattr(managed.sys, "platform", "darwin")
    assert (managed.availability(report) is None) is available
    monkeypatch.setattr(managed.sys, "platform", "linux")
    assert managed.availability(report)
