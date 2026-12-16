"""Lock missing and extra inventory rows, independent of desktop execution."""

import argparse
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness import jobs
from scripts import desktop_coverage as coverage


@pytest.fixture
def plan():
    rules = json.loads((coverage.DOCS / "desktop-contracts.json").read_bytes())
    live = coverage.surface()
    cases = coverage.cases(coverage.DOCS / "desktop-actions.tsv", rules, live)
    return live, cases, json.loads((coverage.DOCS / "desktop-lock.json").read_bytes())


def test_installed_plan(plan):
    live, cases, lock = plan
    coverage.check(coverage.pins(live, cases), lock)
    assert len(live["routes"]) == 139
    assert len(cases) == 1088
    assert len([k for k in cases if "/arg/" in k]) == 579
    for key, value in cases.items():
        assert all(
            value.get(field)
            for field in (
                "owner",
                "screen",
                "scenario",
                "prerequisites",
                "preview",
                "effect",
                "receipt",
                "recovery",
            )
        )
        if key.startswith("parity/internal/"):
            assert value["authority"] and value["negative"]
        if "/arg/" in key:
            assert value["mapping"] and "default" in value["syntax"]
            assert "parity/" + value["parent"] in cases


def test_job_tail_contract():
    parser = coverage.cli.parser()
    literal = ["placeholder", "--json", "two words", "--", ""]
    for tail in ([], ["--"], literal, ["--", *literal]):
        assert parser.parse_args(["job", "start", *tail]).argv == tail

    # After removing an optional separator the backend must reject an empty
    # vector before opening state or reserving work.
    with pytest.raises(ValueError, match="requires an argument vector"):
        jobs.start(
            lambda: pytest.fail("opened state"),
            None,
            argv=[],
            cwd=Path.cwd(),
            grant=jobs.JobGrant("fixture", "workspace-write", "on-request"),
            controller=SimpleNamespace(controller_id="fixture", confined=True, fenced=True),
        )

    item = argparse.ArgumentParser().add_argument("argv", nargs=argparse.REMAINDER)
    for required in (False, True):
        item.required = required
        assert coverage.required_for_operation("cli/job/start", item) is True
        assert coverage.required_for_operation("cli/other", item) is required
    item.required = False
    item.dest = "other"
    assert coverage.required_for_operation("cli/job/start", item) is False
    item.dest = "argv"
    item.nargs = "*"
    assert coverage.required_for_operation("cli/job/start", item) is False
    option = argparse.ArgumentParser().add_argument("--argv", nargs=argparse.REMAINDER)
    assert coverage.required_for_operation("cli/job/start", option) is False


def test_path_type_identity():
    assert coverage.normalize(Path) == "pathlib.Path"
    other = type("Path", (), {"__module__": "pathlib._local"})
    assert coverage.normalize(other) != "pathlib.Path"
    other.__module__ = "pathlib"
    with pytest.raises(ValueError, match="pathlib.Path"):
        coverage.normalize(other)


def test_drift(plan):
    live, cases, lock = plan
    for key in (
        "parity/reader/WAIT",
        "parity/app/setup/trust",
        "parity/alias/help",
        "parity/internal/stdio/workspace-apply",
        "parity/cli/global/arg/json",
    ):
        with pytest.raises(ValueError):
            coverage.check(coverage.pins(live, {k: v for k, v in cases.items() if k != key}), lock)
    for section in ("stdio", "tools", "forms", "routes"):
        with pytest.raises(ValueError):
            coverage.check(
                coverage.pins({**live, section: {**live[section], "unreviewed": {}}}, cases), lock
            )
    routes = live["routes"]
    backup = routes["cli/backup"]["fields"]["to"]
    argv = routes["cli/job/start"]["fields"]["argv"]
    for row, key, changed in (
        (routes["cli/global"]["fields"]["json"], "default", "changed"),
        (backup, "required", False),
        (backup, "flags", ["--destination"]),
        (backup, "type", "builtins.str"),
        (argv, "nargs", "*"),
        (argv, "action", "_AppendAction"),
        (argv, "choices", ["only"]),
        (routes["cli/launch"], "exclusive", []),
    ):
        original = row[key]
        row[key] = changed
        with pytest.raises(ValueError, match="routes"):
            coverage.check(coverage.pins(live, cases), lock)
        row[key] = original
