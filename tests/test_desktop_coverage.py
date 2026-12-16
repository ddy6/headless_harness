"""Lock missing and extra inventory rows, independent of desktop execution."""

import json

import pytest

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
    live["routes"]["cli/global"]["fields"]["json"]["default"] = "changed"
    with pytest.raises(ValueError):
        coverage.check(coverage.pins(live, cases), lock)
