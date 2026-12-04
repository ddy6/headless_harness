import json
import subprocess
from copy import deepcopy
from pathlib import Path
from venv import EnvBuilder
from zipfile import ZipFile

import pytest

import harness
from scripts import qualify


@pytest.fixture(scope="module")
def installed_fixture(tmp_path_factory):
    """Install wheel-shaped bytes into a clean interpreter without running a package installer."""
    directory = tmp_path_factory.mktemp("qualification-interpreter")
    env = directory / "venv"
    EnvBuilder(with_pip=False).create(env)
    interpreter = env / "bin/python"
    purelib = Path(
        subprocess.check_output(
            [interpreter, "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            text=True,
        ).strip()
    )
    package = Path(harness.__file__).resolve().parent
    version = qualify.VERSION
    metadata = f"headless_harness-{version}.dist-info"
    payload = {
        path.relative_to(package.parent).as_posix(): path.read_bytes()
        for path in package.rglob("*")
        if path.is_file()
        and path.suffix in {".py", ".md", ".toml"}
        and "__pycache__" not in path.parts
    }
    payload[f"{metadata}/METADATA"] = f"Name: headless-harness\nVersion: {version}\n".encode()
    payload[f"{metadata}/WHEEL"] = b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    payload[f"{metadata}/RECORD"] = b""
    wheel = directory / f"headless_harness-{version}-py3-none-any.whl"
    with ZipFile(wheel, "w") as archive:
        for name, content in payload.items():
            archive.writestr(name, content)
            installed = purelib / name
            installed.parent.mkdir(parents=True, exist_ok=True)
            installed.write_bytes(content)
    return interpreter, wheel, purelib


def test_local_wheel_qualification_without_codex(installed_fixture, capsys):
    interpreter, wheel, _ = installed_fixture
    assert qualify.main(["--python", str(interpreter), "--wheel", str(wheel), "--no-codex"]) == 0
    raw = capsys.readouterr().out
    report = json.loads(raw)
    assert report["wheel_sha256"] == qualify.wheel_digest(wheel)
    assert report["fixture_object_format"] == "sha256" and report["installed_payload_verified"]
    assert report["pilot"] == {
        "profile": "default-offline",
        "default_preview_exit": 0,
        "seats_previewed": 4,
        "linked_and_independent_imports": 2,
        "role_revision_pinned": True,
    }
    assert not report["host"]["codex_local_cli_available"]
    assert report["unsupported_mutations_exit_4"] == 11
    assert report["runtime_modes"] == {
        "actor": "operator-only",
        "return": "manual",
        "job": "session-local",
    }
    assert (
        report["recovery"]["duplicate_reservation_refused"]
        and report["recovery"]["independent_state"]
    )
    assert report["predecessor_preview"]["held"] == 3
    assert all(row == "not-run" for row in report["unobserved"].values())
    assert str(wheel.parent) not in raw and "fixture-lineage-" not in raw


def test_rejects_mismatched_installed_package_bytes(installed_fixture, capsys):
    interpreter, wheel, purelib = installed_fixture
    file = purelib / "harness/cli.py"
    before = file.read_bytes()
    file.write_bytes(before + b"\n# modified local code\n")
    try:
        assert (
            qualify.main(["--python", str(interpreter), "--wheel", str(wheel), "--no-codex"]) == 1
        )
        report = json.loads(capsys.readouterr().out)
        assert report["phase"] == "installed-wheel-payload"
        assert "installed_payload_verified" not in report
    finally:
        file.write_bytes(before)


def test_legacy_host_models_retain_default_rejection_and_use_supported_fixture_models(
    installed_fixture,
    tmp_path,
    capsys,
):
    interpreter, wheel, _ = installed_fixture
    models = [
        {"slug": model, "supported_reasoning_levels": [{"effort": effort}]}
        for model, effort in (
            ("gpt-5.6-luna", "medium"),
            ("gpt-5.6-terra", "medium"),
            ("gpt-5.6-sol", "high"),
            ("gpt-5.5", "high"),
        )
    ]
    codex = tmp_path / "codex"
    codex.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        "--version) printf 'codex-cli 0.150.1\\n';;\n"
        "--help) printf 'Usage: codex [PROMPT] --cd --model --config\\n';;\n"
        f"debug) [ \"$*\" = 'debug models --bundled' ] || exit 91; printf '%s\\n' '{json.dumps({'models': models})}' ;;\n"
        "*) exit 92;;\nesac\n",
        encoding="utf-8",
    )
    codex.chmod(0o700)
    assert (
        qualify.main(["--python", str(interpreter), "--wheel", str(wheel), "--codex", str(codex)])
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["host"]["codex_version"] == "0.150.1"
    assert report["pilot"]["profile"] == "legacy-bundled-pilot"
    assert report["pilot"]["default_preview_exit"] == 2
    assert report["pilot"]["seats_previewed"] == 4


def test_preview_holds_duplicate_attempts_and_leases_without_editing_predecessor():
    first = {
        "alias": "fixture-east",
        "lineage": "lineage-1",
        "parent": "parent-1",
        "epoch": 5,
        "writer": "released",
        "messages": [{"id": "original-message", "state": "acked"}],
        "attempts": [{"id": "original-attempt", "state": "denied"}],
        "jobs": [
            {
                "id": "original-job",
                "lease": "original-lease",
                "epoch": 5,
                "owner": "parent-1",
                "state": "finished",
            }
        ],
    }
    second = {
        **deepcopy(first),
        "alias": "fixture-west",
        "lineage": "lineage-2",
        "parent": "parent-2",
        "writer": "unknown",
    }
    result = qualify.predecessor_preview([first, second], {"fixture-east", "fixture-west"})
    assert result["review"] == []
    assert [row["predecessor"] for row in result["held"]] == [first, second]
    assert result["held"][0]["reasons"] == ["duplicate-identity"]
    assert result["held"][1]["reasons"] == [
        "duplicate-identity",
        "writer-unverified",
        "lease-unresolved",
    ]
    result["held"][0]["predecessor"]["jobs"][0]["lease"] = "changed"
    assert first["jobs"][0]["lease"] == "original-lease"


def test_legacy_catalog_does_not_guess_missing_model_options():
    with pytest.raises(qualify.QualificationError, match="legacy-catalog-models-unavailable"):
        qualify.model_profile({"gpt-5.5": ["high"]}, 2)
