import json
import subprocess
import sys

import pytest

from scripts import measure


@pytest.fixture
def fake_cli(monkeypatch, tmp_path):
    elapsed = 0
    calls = []
    deployment = "private-lineage-69e925"
    path = str(tmp_path / "private-repo")
    defaults = {
        "doctor": {
            "host": {"cli_version": "0.173.0", "cli_path": path, "native_launch_available": True}
        },
        "status": {"deployment": deployment, "config_path": path},
        "launch": {"deployment": deployment, "dry_run": True, "worktree": path},
    }
    timings = {"doctor": [1], "status": [12] * 30, "launch": [100] * 30}

    def run(argv, **kwargs):
        nonlocal elapsed
        assert (
            argv[:5] == [sys.executable, "-B", "-I", "-m", "harness.cli"] and argv[-1] == "--json"
        )
        assert kwargs["stdin"] == subprocess.DEVNULL and kwargs["timeout"] > 0
        command = argv[5]
        calls.append(argv[5:-1])
        step = timings[command].pop(0)
        if step == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"], stderr=path)
        elapsed += step * 1_000_000
        data = {"schema": 1, "ok": True, "command": command, **defaults[command]}
        return subprocess.CompletedProcess(argv, 0, json.dumps(data).encode(), path.encode())

    monkeypatch.setattr(measure.subprocess, "run", run)
    monkeypatch.setattr(measure.time, "perf_counter_ns", lambda: elapsed)
    monkeypatch.setattr(measure.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(measure.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(measure.platform, "mac_ver", lambda: ("26.2", (), ""))
    return calls, timings, defaults, (deployment, path)


def test_default_measures_two_sets_of_thirty_cold_calls(fake_cli, capsys):
    calls, timings, _, private = fake_cli
    timings["status"] = [249] * 29 + [999]
    timings["launch"] = [499] * 28 + [500, 999]
    assert measure.main([]) == 1
    raw = capsys.readouterr().out
    report = json.loads(raw)

    assert calls == [["doctor", "--host"]] + 30 * [["status"]] + 30 * [
        ["launch", "engine", "--dry-run"]
    ]
    assert report["host"]["codex_cli_version"] == "0.173.0"
    assert report["host"]["architecture"] == "arm64" and report["host"]["os_release"] == "26.2"
    assert report["platform_rows"] == {"macos-arm64": "this-run", "linux": "not-run"}
    status, launch = (report["cli_timings"][name] for name in ("status", "launch"))
    assert status["gate"] == "met" and status["statistics"]["p95"] == 249
    assert launch["gate"] == "missed" and launch["statistics"]["p95"] == 500
    assert status["successful_samples"] == launch["successful_samples"] == 30
    assert all(secret not in raw for secret in private)
    runtime = report["runtime_observations"]
    assert runtime["source"] == "not-submitted"
    assert all(row["state"] == "not-observed" for row in runtime["metrics"].values())
    assert runtime["metrics"]["duplicate_effects"]["statistics"]["total"] is None


def test_selected_command_keeps_missing_platform_and_other_command_visible(
    fake_cli, monkeypatch, capsys
):
    calls, _, defaults, private = fake_cli
    monkeypatch.setattr(measure.platform, "system", lambda: "Linux")
    monkeypatch.setattr(measure.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(measure.platform, "release", lambda: f"6.12.0-{private[0]}")
    defaults["doctor"]["host"]["cli_version"] = f"0.173.0+{private[0]}"
    assert measure.main(["--command", "launch", "--samples", "2", "--seat", "private-alias"]) == 0
    raw = capsys.readouterr().out
    report = json.loads(raw)

    assert report["host"]["os_release"] == "6.12.0"
    assert report["host"]["codex_cli_version"] is None
    assert report["platform_rows"] == {"macos-arm64": "not-run", "linux": "this-run"}
    assert report["cli_timings"]["status"]["gate"] == "not-run"
    assert report["cli_timings"]["launch"]["gate"] == "incomplete"
    assert calls[1:] == [["launch", "private-alias", "--dry-run"]] * 2
    assert "private-alias" not in raw and private[0] not in raw


def test_timeout_halts_series_and_preserves_only_successful_samples(fake_cli, capsys):
    calls, timings, _, private = fake_cli
    timings["status"] = [18, "timeout"]
    assert measure.main(["--command", "status"]) == 1
    raw = capsys.readouterr().out
    status = json.loads(raw)["cli_timings"]["status"]
    assert calls == [["doctor", "--host"], ["status"], ["status"]]
    assert status["successful_samples"] == 1
    assert status["gate"] == "incomplete" and status["statistics"]["p95"] == 18
    assert status["errors"] == {"timeout": 1}
    assert all(secret not in raw for secret in private)


def test_runtime_input_keeps_real_zero_distinct_from_unobserved(fake_cli, tmp_path, capsys):
    path = tmp_path / "runtime.json"
    path.write_text(
        json.dumps(
            {
                "source": "synthetic",
                "metrics": {"duplicate_effects": [0], "native_delivery_latency_ms": [1.5, 2.5]},
            }
        )
    )
    assert (
        measure.main(["--command", "status", "--samples", "1", "--runtime-observations", str(path)])
        == 0
    )
    report = json.loads(capsys.readouterr().out)["runtime_observations"]
    assert report["source"] == "synthetic"
    rows = report["metrics"]
    assert rows["duplicate_effects"] == {
        "state": "submitted",
        "samples": 1,
        "statistics": {"total": 0},
        "unit": "count",
    }
    assert rows["native_delivery_latency_ms"]["statistics"]["p95"] == 2.5
    assert rows["model_scheduling_latency_ms"]["state"] == "not-observed"


@pytest.mark.parametrize(
    "metrics",
    [
        {"owner-id": "private-native-owner"},
        {"native_delivery_latency_ms": [float("nan")]},
        {"operator_interventions": [False]},
        {"duplicate_effects": [10**900]},
    ],
)
def test_invalid_runtime_input_fails_without_private_input_or_probes(
    metrics, fake_cli, tmp_path, capsys
):
    calls, _, _, _ = fake_cli
    path = tmp_path / "sensitive-filename.json"
    path.write_text(json.dumps({"source": "operator-observed", "metrics": metrics}))
    assert measure.main(["--runtime-observations", str(path)]) == 2
    assert json.loads(capsys.readouterr().out) == {
        "schema": 1,
        "error": "Invalid runtime observations",
    }
    assert calls == []
