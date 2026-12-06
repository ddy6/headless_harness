import json
import subprocess

import harness
from harness.cli import main
from harness.discovery import deployment_for, discover

TOKEN_COUNTS = {
    "inputTokens": 5,
    "cachedInputTokens": 1,
    "cacheWriteInputTokens": 0,
    "outputTokens": 2,
    "reasoningOutputTokens": 0,
    "totalTokens": 7,
}


def report(*, enabled=False, seat=None):
    return {
        "schema": 1,
        "enabled": enabled,
        "retention_days": 30,
        "max_threads": 256,
        "coverage_mode": "observed-only",
        "seat": seat,
        "totals": {"root": TOKEN_COUNTS, "child": {key: 0 for key in TOKEN_COUNTS}},
        "seats": {},
        "coverage": {"threads": 0, "baseline_intervals": 0, "counter_gaps": 0},
    }


class UsageAPI:
    def __init__(self):
        self.calls = []

    def report(self, directory, *, seat=None):
        self.calls.append(("report", directory, seat))
        return report(seat=seat)

    def configure(self, directory, *, enabled, retention_days=None, max_threads=None):
        self.calls.append(("configure", directory, enabled, retention_days, max_threads))
        if retention_days is not None and not 1 <= retention_days <= 365:
            raise ValueError("retention_days must be between 1 and 365")
        if max_threads is not None and not 1 <= max_threads <= 4096:
            raise ValueError("max_threads must be between 1 and 4096")
        return report(enabled=enabled)


def make_project(tmp_path, monkeypatch, *, register=False, capsys=None):
    project = tmp_path / "project"
    subprocess.run(["git", "init", "-q", project], check=True)
    state = tmp_path / "private-state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.chdir(project)
    if register:
        assert main(["init", "--json"]) == 0
        capsys.readouterr()
    return project, state


def test_usage_default_report_is_read_only_and_has_clear_no_coverage(tmp_path, monkeypatch, capsys):
    project, state = make_project(tmp_path, monkeypatch)
    api = UsageAPI()
    monkeypatch.setattr(harness, "usage", api, raising=False)

    assert main(["usage", "--json"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["ok"] and output["usage"]["coverage"]["threads"] == 0
    assert api.calls == [("report", None, None)]
    assert not state.exists()
    assert main(["usage"]) == 0
    text = capsys.readouterr().out
    assert "Native usage recording: disabled" in text
    assert "No usage coverage has been observed yet." in text
    assert not state.exists()
    assert project.is_dir()


def test_usage_report_passes_optional_seat_without_state_mutation(tmp_path, monkeypatch, capsys):
    project, state = make_project(tmp_path, monkeypatch, register=True, capsys=capsys)
    deployment = deployment_for(discover(project))
    api = UsageAPI()
    monkeypatch.setattr(harness, "usage", api, raising=False)

    assert main(["usage", "--seat", "engine", "--json"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["usage"]["seat"] == "engine"
    assert api.calls == [("report", deployment.directory, "engine")]
    assert state.exists()


def test_usage_enable_forwards_only_explicit_limits_and_reports_reconnect(
    tmp_path, monkeypatch, capsys
):
    project, _ = make_project(tmp_path, monkeypatch, register=True, capsys=capsys)
    deployment = deployment_for(discover(project))
    api = UsageAPI()
    monkeypatch.setattr(harness, "usage", api, raising=False)

    assert (
        main(["usage", "enable", "--retention-days", "14", "--max-threads", "512", "--json"]) == 0
    )
    output = json.loads(capsys.readouterr().out)
    assert output["usage"]["enabled"] is True
    assert "Reconnect managed sessions" in output["message"]
    assert api.calls == [("configure", deployment.directory, True, 14, 512)]

    assert main(["usage", "enable", "--json"]) == 0
    capsys.readouterr()
    assert api.calls[-1] == ("configure", deployment.directory, True, None, None)


def test_usage_disable_is_file_free_when_store_is_absent(tmp_path, monkeypatch, capsys):
    _, state = make_project(tmp_path, monkeypatch)
    api = UsageAPI()
    monkeypatch.setattr(harness, "usage", api, raising=False)

    assert main(["usage", "disable", "--json"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["usage"]["enabled"] is False
    assert "Reconnect managed sessions" in output["message"]
    assert "retained history is preserved" in output["message"]
    assert api.calls == [("configure", None, False, None, None)]
    assert not state.exists()


def test_usage_invalid_subcommand_and_limits_are_validation(tmp_path, monkeypatch, capsys):
    assert main(["usage", "unknown", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["category"] == "validation"
    project, _ = make_project(tmp_path, monkeypatch, register=True, capsys=capsys)
    api = UsageAPI()
    monkeypatch.setattr(harness, "usage", api, raising=False)
    assert main(["usage", "enable", "--retention-days", "0", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["category"] == "validation"
    assert main(["usage", "enable", "--max-threads", "4097", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["category"] == "validation"


def test_usage_real_api_report_and_disable_do_not_create_usage_store(tmp_path, monkeypatch, capsys):
    project, state = make_project(tmp_path, monkeypatch, register=True, capsys=capsys)
    deployment = deployment_for(discover(project))
    store_path = deployment.directory / "usage.sqlite3"
    assert not store_path.exists()

    assert main(["usage", "--json"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["usage"]["enabled"] is False
    assert output["usage"]["coverage"]["threads"] == 0
    assert not store_path.exists()

    assert main(["usage", "disable", "--json"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["usage"]["enabled"] is False
    assert not store_path.exists()
    assert state.exists()


def test_usage_real_api_enable_reenable_and_disable_preserve_configuration(
    tmp_path, monkeypatch, capsys
):
    project, _ = make_project(tmp_path, monkeypatch, register=True, capsys=capsys)
    deployment = deployment_for(discover(project))
    store_path = deployment.directory / "usage.sqlite3"

    assert (
        main(["usage", "enable", "--retention-days", "14", "--max-threads", "512", "--json"]) == 0
    )
    first = json.loads(capsys.readouterr().out)["usage"]
    assert first["enabled"] is True
    assert first["retention_days"] == 14 and first["max_threads"] == 512
    assert store_path.is_file() and store_path.stat().st_mode & 0o777 == 0o600

    assert main(["usage", "enable", "--json"]) == 0
    second = json.loads(capsys.readouterr().out)["usage"]
    assert second["enabled"] is True
    assert second["retention_days"] == 14 and second["max_threads"] == 512

    assert main(["usage", "disable", "--json"]) == 0
    disabled = json.loads(capsys.readouterr().out)["usage"]
    assert disabled["enabled"] is False
    assert disabled["retention_days"] == 14 and disabled["max_threads"] == 512
    assert store_path.is_file()


def test_usage_real_api_reports_explicit_no_coverage_text(tmp_path, monkeypatch, capsys):
    make_project(tmp_path, monkeypatch)
    assert main(["usage"]) == 0
    text = capsys.readouterr().out
    assert "Native usage recording: disabled" in text
    assert "No usage coverage has been observed yet." in text
    assert "Use `harness usage enable`" in text
    assert "not an account-spend total" in text


def test_usage_dashboard_is_offline_bounded_and_explicit(tmp_path, monkeypatch, capsys):
    project, state = make_project(tmp_path, monkeypatch)
    comparison = tmp_path / "comparison"
    subprocess.run(["git", "init", "-q", comparison], check=True)
    target = tmp_path / "private-dashboard.html"

    assert (
        main(
            [
                "usage",
                "dashboard",
                "--to",
                str(target),
                "--compare-worktree",
                str(comparison),
                "--json",
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)["dashboard"]
    assert result["scope"] == "team" and result["comparison_count"] == 1
    assert result["opened"] is False and len(result["no_coverage_worktrees"]) == 2
    assert target.stat().st_mode & 0o777 == 0o600
    document = target.read_text()
    assert "No coverage observed" in document
    assert "Native counters and root time observed during managed connections" in document
    assert "http://" not in document and "https://" not in document
    assert "<script" not in document.lower()
    assert not state.exists()


def test_usage_text_json_and_dashboard_show_matched_root_time(tmp_path, monkeypatch, capsys):
    from harness import usage

    project, _ = make_project(tmp_path, monkeypatch, register=True, capsys=capsys)
    directory = deployment_for(discover(project)).directory
    base = 20_000 * 86400
    monkeypatch.setattr(usage.time, "time", lambda: base)
    usage.configure(directory, enabled=True)
    recorder = usage.UsageRecorder.open(directory, seat="engine", lineage="fixture", epoch=1)
    recorder.attach("synthetic-native-root")
    recorder.connected(stamp=(0, base * 10**9))
    recorder.turn_started("fixture-turn", stamp=(2 * 10**9, (base + 2) * 10**9))
    recorder.observe(
        "synthetic-native-root",
        None,
        TOKEN_COUNTS,
        fresh=True,
        stamp=(4 * 10**9, (base + 4) * 10**9),
    )
    recorder.turn_completed("fixture-turn", stamp=(6 * 10**9, (base + 6) * 10**9))
    recorder.disconnected(stamp=(10 * 10**9, (base + 10) * 10**9))

    assert main(["usage", "--seat", "engine"]) == 0
    rendered = capsys.readouterr().out
    assert "10.00s connected, 4.00s active" in rendered
    assert "2,520.0 tokens per connected root hour" in rendered
    assert main(["usage", "--seat", "engine", "--json"]) == 0
    timing = json.loads(capsys.readouterr().out)["usage"]["seats"]["engine"]["timing"]
    assert timing["inclusive_tokens"] == 7
    assert timing["tokens_per_hour"] == 2520
    day = next(iter(timing["days"]))

    destination = tmp_path / "timing.html"
    assert main(["usage", "dashboard", "--seat", "engine", "--to", str(destination), "--json"]) == 0
    dashboard = json.loads(capsys.readouterr().out)["dashboard"]
    assert not dashboard["no_coverage_worktrees"]
    html = destination.read_text()
    assert f"<th>{day}</th>" in html
    assert "<td>10.00</td><td>4.00</td><td>2,520.0</td>" in html
    assert "synthetic-native-root" not in html and "fixture-turn" not in html


def test_usage_dashboard_opens_only_when_requested(tmp_path, monkeypatch, capsys):
    project, _ = make_project(tmp_path, monkeypatch)
    target = tmp_path / "dashboard.html"
    opened = []

    import webbrowser

    monkeypatch.setattr(webbrowser, "open", lambda uri: opened.append(uri) or True)
    assert main(["usage", "dashboard", "--to", str(target), "--json"]) == 0
    assert not opened
    capsys.readouterr()

    target = tmp_path / "dashboard-open.html"
    assert main(["usage", "dashboard", "--to", str(target), "--open", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)["dashboard"]
    assert result["opened"] is True
    assert opened == [target.as_uri()]


def test_usage_dashboard_rejects_duplicate_or_existing_output_without_overwrite(
    tmp_path, monkeypatch, capsys
):
    project, _ = make_project(tmp_path, monkeypatch)
    target = tmp_path / "dashboard.html"
    assert (
        main(
            [
                "usage",
                "dashboard",
                "--to",
                str(target),
                "--compare-worktree",
                str(project),
                "--json",
            ]
        )
        == 2
    )
    assert json.loads(capsys.readouterr().out)["category"] == "validation"
    assert not target.exists()

    target.write_text("keep this file")
    assert main(["usage", "dashboard", "--to", str(target), "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["category"] == "validation"
    assert target.read_text() == "keep this file"


def test_usage_dashboard_limits_explicit_comparison_count(tmp_path, monkeypatch, capsys):
    make_project(tmp_path, monkeypatch)
    target = tmp_path / "dashboard.html"
    args = ["usage", "dashboard", "--to", str(target)]
    for _ in range(9):
        args.extend(("--compare-worktree", str(tmp_path)))
    args.append("--json")
    assert main(args) == 2
    assert json.loads(capsys.readouterr().out)["category"] == "validation"
    assert not target.exists()


def test_usage_dashboard_does_not_show_one_deployment_twice(tmp_path, monkeypatch, capsys):
    project, _ = make_project(tmp_path, monkeypatch, register=True, capsys=capsys)
    subprocess.run(
        [
            "git",
            "-C",
            str(project),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "seed",
        ],
        check=True,
    )
    linked = tmp_path / "linked"
    subprocess.run(
        ["git", "-C", str(project), "worktree", "add", "-qb", "compare", str(linked)],
        check=True,
    )
    target = tmp_path / "dashboard.html"
    assert (
        main(
            [
                "usage",
                "dashboard",
                "--to",
                str(target),
                "--compare-worktree",
                str(linked),
                "--json",
            ]
        )
        == 2
    )
    error = json.loads(capsys.readouterr().out)
    assert "share one usage store" in error["message"]
    assert not target.exists()
