"""Measure cold, read-only Harness CLI invocations without publishing local state."""

import argparse
import json
import math
import platform
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

SAMPLES = 30
SAMPLE_TIMEOUT_SECONDS = 10
COMMANDS = {"status": 250, "launch": 500}
RUNTIME_METRICS = {
    "startup_ready_latency_ms": "ms",
    "short_turn_overhead_ms": "ms",
    "oldest_pending_mail_during_turn_ms": "ms",
    "mail_pickup_latency_ms": "ms",
    "native_delivery_latency_ms": "ms",
    "model_scheduling_latency_ms": "ms",
    "wake_lateness_ms": "ms",
    "duplicate_effects": "count",
    "operator_interventions": "count",
}
VERSION = re.compile(r"\d{1,4}(?:\.\d{1,4}){1,3}(?:-(?:alpha|beta|rc)\.?\d{1,4})?", re.ASCII)
KERNEL_RELEASE = re.compile(r"\d{1,4}(?:\.\d{1,4}){1,3}", re.ASCII)


def _invoke(repo, arguments, expected):
    started = time.perf_counter_ns()
    try:
        result = subprocess.run(
            [sys.executable, "-B", "-I", "-m", "harness.cli", *arguments, "--json"],
            cwd=repo,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=SAMPLE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "timeout", None, None
    except OSError:
        return "exec-unavailable", None, None
    elapsed_ms = (time.perf_counter_ns() - started) / 1_000_000
    if result.returncode:
        return "command-failed", None, None
    try:
        response = json.loads(result.stdout)
    except (UnicodeError, ValueError):
        return "invalid-output", None, None
    if (
        not isinstance(response, dict)
        or type(response.get("schema")) is not int
        or response["schema"] != 1
        or response.get("command") != expected
        or response.get("ok") is not True
    ):
        return "invalid-output", None, None
    return "ok", response, elapsed_ms


def _host(repo):
    state, report, _ = _invoke(repo, ["doctor", "--host"], "doctor")
    details = report.get("host") if report else None
    if not isinstance(details, dict):
        details = {}
        if state == "ok":
            state = "invalid-output"
    system = {"Darwin": "macos", "Linux": "linux", "Windows": "windows"}.get(
        platform.system(), "other"
    )
    machine = {"aarch64": "arm64", "arm64": "arm64", "x86_64": "x86_64", "amd64": "x86_64"}.get(
        platform.machine().lower(), "other"
    )
    release = platform.mac_ver()[0] if system == "macos" else platform.release()
    release_match = KERNEL_RELEASE.match(release)
    codex_version = details.get("cli_version")
    return {
        "system": system,
        "architecture": machine,
        "os_release": release_match[0] if release_match else None,
        "python_version": ".".join(str(component) for component in sys.version_info[:3]),
        "codex_cli_version": (
            codex_version
            if isinstance(codex_version, str) and VERSION.fullmatch(codex_version)
            else None
        ),
        "codex_local_launch_available": (
            details["native_launch_available"]
            if type(details.get("native_launch_available")) is bool
            else None
        ),
        "doctor": state,
    }


def _percentiles(samples):
    ordered = sorted(samples)
    if not ordered:
        return {key: None for key in ("min", "p50", "p95", "max")}
    return {
        "min": ordered[0],
        "p50": ordered[math.ceil(0.50 * len(ordered)) - 1],
        "p95": ordered[math.ceil(0.95 * len(ordered)) - 1],
        "max": ordered[-1],
    }


def _timings(repo, seat, command, count):
    arguments = ["status"] if command == "status" else ["launch", seat, "--dry-run"]
    samples = []
    errors = Counter()
    for _ in range(count):
        outcome, report, elapsed_ms = _invoke(repo, arguments, command)
        if outcome == "ok":
            if not report.get("deployment"):
                outcome = "unregistered-fixture"
            elif command == "status" and report.get("configuration_error"):
                outcome = "configuration-error"
            elif command == "launch" and report.get("dry_run") is not True:
                outcome = "invalid-output"
        if outcome == "ok":
            samples.append(elapsed_ms)
        else:
            errors[outcome] += 1
            # A failing startup should not spend the remainder of the budget repeating it.
            break
    summary = _percentiles(samples)
    if not count:
        gate = "not-run"
    elif len(samples) < SAMPLES:
        gate = "incomplete"
    else:
        gate = "met" if summary["p95"] < COMMANDS[command] else "missed"
    return {
        "requested_samples": count,
        "successful_samples": len(samples),
        "errors": dict(errors),
        "unit": "ms",
        "statistics": {
            key: round(value, 3) if value is not None else None for key, value in summary.items()
        },
        "target_p95_below_ms": COMMANDS[command],
        "gate": gate,
    }


def _runtime(path):
    source, observations = "not-submitted", {}
    if path is not None:
        try:
            receipt = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(receipt, dict) or receipt.keys() != {"source", "metrics"}:
                raise ValueError
            source, observations = receipt["source"], receipt["metrics"]
            if source not in ("operator-observed", "synthetic") or not isinstance(
                observations, dict
            ):
                raise ValueError
            if observations.keys() - RUNTIME_METRICS.keys():
                raise ValueError
            for name, values in observations.items():
                allowed = (int,) if RUNTIME_METRICS[name] == "count" else (int, float)
                if not isinstance(values, list) or any(
                    type(value) not in allowed or not math.isfinite(value) or value < 0
                    for value in values
                ):
                    raise ValueError
        except (OSError, UnicodeError, ValueError, OverflowError):
            raise ValueError("Invalid runtime observations") from None
    rows = {}
    for name, unit in RUNTIME_METRICS.items():
        values = observations.get(name, [])
        rows[name] = {
            "unit": unit,
            "samples": len(values),
            "state": "submitted" if values else "not-observed",
            "statistics": (
                {"total": sum(values) if values else None}
                if unit == "count"
                else _percentiles(values)
            ),
        }
    return {"source": source, "metrics": rows}


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "Optional runtime JSON has source (operator-observed or synthetic) and metrics "
            "(named arrays of nonnegative milliseconds or integer counters). These are "
            "submitted observations. Cold samples launch fresh Python processes and retain OS caches."
        ),
    )
    parser.add_argument(
        "--repo", type=Path, default=Path.cwd(), help="initialized fixture worktree"
    )
    parser.add_argument("--seat", default="engine", help="seat alias for launch dry-run")
    parser.add_argument("--command", choices=("both", *COMMANDS), default="both")
    parser.add_argument("--samples", choices=range(1, SAMPLES + 1), type=int, default=SAMPLES)
    parser.add_argument("--runtime-observations", type=Path)
    args = parser.parse_args(argv)

    try:
        runtime = _runtime(args.runtime_observations)
    except ValueError as error:
        print(json.dumps({"schema": 1, "error": str(error)}))
        return 2
    host = _host(args.repo)
    execution = {"macos-arm64": ("macos", "arm64"), "linux": ("linux", host["architecture"])}
    report = {
        "schema": 1,
        "host": host,
        "platform_rows": {
            name: "this-run" if system == (host["system"], host["architecture"]) else "not-run"
            for name, system in execution.items()
        },
        "runtime_observations": runtime,
        "cli_timings": {
            name: _timings(
                args.repo, args.seat, name, args.samples if args.command in ("both", name) else 0
            )
            for name in COMMANDS
        },
    }
    print(json.dumps(report, sort_keys=True, indent=2))
    return int(
        any(row["errors"] or row["gate"] == "missed" for row in report["cli_timings"].values())
    )


if __name__ == "__main__":
    raise SystemExit(main())
