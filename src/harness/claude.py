"""Discover the native Claude Code operator CLI without opening a conversation."""

import os
import platform
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .operator_probe import digest, probe

_REFERENCE_VERSION = "2.1.332"
_REFERENCE_SHA256 = "5b8214f8f082f3187420b27b4063b9b4f4d9412cd66ea436d6d1966ad582700f"
_PROBE_RECEIPT = "2f81653b06c9c6c8592cc086a8fd9225ed74a1104f1e941dd1a3caee6e3236cc"


def operations(available=False, reference=False):
    rows = [
        {
            "operation": "launch",
            "status": "supported" if available else "unavailable",
            "reason": "Native operator CLI interface verified."
            if available
            else "Check the native Claude Code executable.",
            "evidence": "local-interface",
        }
    ]
    for name, transport, observation in (
        (
            "interactive-onboarding",
            "pty",
            "Two disposable PTYs stopped at the connectivity check before a model turn or SessionStart UUID.",
        ),
        (
            "completed-session-resume",
            "print",
            "The completed session resumed with its original UUID, project and history. An unused UUID was refused before a model request.",
        ),
        ("peer-isolation", "print", "A distinct peer resumed its own history in its own project."),
        (
            "completed-turn-fork",
            "print",
            "A fork after one completed turn acquired a new UUID. Both histories continued independently.",
        ),
        (
            "streamed-reply",
            "print",
            "The resumed print process emitted a matching fresh text delta, message stop and final result.",
        ),
        (
            "supplied-counters",
            "print",
            "Six print results reported the synthetic fixture's 17 input and 5 output tokens. Omitted counters were untested.",
        ),
    ):
        row = {
            "operation": name,
            "transport": transport,
            "status": "observed" if reference else "unverified",
            "reason": observation if reference else "No matching exact-build probe.",
            "evidence": "exact-build-fixture" if reference else "operator-adapter",
        }
        if reference:
            row["receipt_sha256"] = _PROBE_RECEIPT
        rows.append(row)

    # All managed decisions concern the interactive generation. Print observations
    # are never inputs to actor, endpoint or usage accounting checks.
    for name, status, reason, next_probe in (
        (
            "session-capture",
            "unverified",
            "No attested interactive session UUID.",
            "Correlate the first visible PTY reply with its SessionStart UUID and project.",
        ),
        (
            "managed-writer",
            "unavailable",
            "Exclusive control of the original PTY is unverified.",
            "Attempt a second writer on the live ID, observe both clients, then verify original-terminal continuity and peer isolation.",
        ),
        (
            "exact-resume",
            "unavailable",
            "No verified interactive session and cold-resume readback.",
            "Reconnect the exited interactive generation by its bound UUID and reject wrong IDs, projects and stale generations.",
        ),
        (
            "reattach",
            "unavailable",
            "No verified live terminal binding.",
            "Detach and attach to the same live endpoint while a distinct peer remains connected.",
        ),
        (
            "role-delivery",
            "unverified",
            "Instructions are requested without native readback.",
            "Verify the applied role on the bound interactive session.",
        ),
        (
            "effective-model",
            "unverified",
            "No effective model or effort readback.",
            "Read the effective model and effort from the bound session after launch and reconnect.",
        ),
        (
            "managed-access",
            "unavailable",
            "The operator owns native trust and permission prompts.",
            "Exercise an allowed and a denied disposable action and verify effective permissions.",
        ),
        (
            "children",
            "unavailable",
            "No attested interactive child actor.",
            "Corroborate parent and child identities and require an addressed result from the authorized child.",
        ),
        (
            "mail",
            "unavailable",
            "No authenticated interactive sender or delivery endpoint.",
            "Verify bidirectional delivery, active steering, offline fallback and deduplication after a lost receipt.",
        ),
        (
            "turn-events",
            "unverified",
            "Live events have no interactive writer or turn attribution.",
            "Match a fresh PTY turn to typed session events and distinguish replay after reconnect.",
        ),
        (
            "jobs",
            "unavailable",
            "No durable native job result bound to its owner.",
            "Check completion and interruption on the original handle after reconnect and reject a foreign handle.",
        ),
        (
            "wait",
            "unavailable",
            "No verified reviewer return path.",
            "Exercise one bound reviewer return followed by the owner's inspection of the original job.",
        ),
        (
            "graphs",
            "unavailable",
            "Managed graph delivery requires a bound actor.",
            "Exercise assigned work, bounded correction and reconnect on the same generation.",
        ),
        (
            "fork",
            "unavailable",
            "The interactive cutoff and destination identity are unverified.",
            "Check an interactive fork at a completed prefix with a later turn held, then continue both distinct sessions.",
        ),
        (
            "usage",
            "unavailable",
            "No opt-in counts attributed to bound interactive turns.",
            "Correlate supplied and omitted counters with root and child turns and deduplicate replay.",
        ),
        (
            "native-name",
            "unverified",
            "No native interactive name readback.",
            "Verify a name change on the bound session while the peer retains its original name.",
        ),
    ):
        rows.append(
            {
                "operation": name,
                "transport": "interactive",
                "status": status,
                "reason": reason,
                "next_probe": next_probe,
                "evidence": "operator-adapter",
            }
        )
    return rows


def host_report():
    search = os.pathsep.join(path for path in os.get_exec_path() if os.path.isabs(path))
    launcher = shutil.which("claude", path=search) if search else None
    build = {"adapter": "claude-operator-v1", "platform": platform.platform(), "launcher": launcher}
    version = problem = None
    try:
        if launcher is None:
            raise ValueError("Claude Code is missing from the terminal PATH.")
        entry = Path(launcher).resolve(strict=True)
        if not entry.is_file():
            raise ValueError("Claude Code must resolve to a regular executable file.")
        with entry.open("rb") as stream:
            magic = stream.read(4)
        if magic not in (
            b"\x7fELF",
            bytes.fromhex("cffaedfe"),
            bytes.fromhex("cafebabe"),
            bytes.fromhex("cafebabf"),
        ):
            raise ValueError(
                "Use the native Claude Code executable. Script launchers have no pinned runtime."
            )
        before = digest(entry)
        with tempfile.TemporaryDirectory(prefix="harness-claude-") as home:
            env = {
                "CLAUDE_CONFIG_DIR": str(Path(home) / "config"),
                "DISABLE_AUTOUPDATER": "1",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            }
            reported = probe([entry, "--version"], home, env=env)
            match = re.fullmatch(r"(\d+\.\d+\.\d+(?:[-+][\w.-]+)?) \(Claude Code\)", reported)
            if not match:
                raise ValueError("Unrecognized Claude Code version output.")
            help_text = probe([entry, "--help"], home, env=env)
            if "Usage: claude" not in help_text or not all(
                re.search(r"(?<!\S)" + flag + r"(?=[\s=,]|$)", help_text)
                for flag in ("--model", "--append-system-prompt")
            ):
                raise ValueError("Claude Code lacks the required interactive launch options.")
        if Path(launcher).resolve() != entry or digest(entry) != before:
            raise ValueError("Claude Code changed during discovery.")
        version = match[1]
        build.update(entry=str(entry), entry_sha256=before, version=version)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        problem = str(exc) if type(exc) is ValueError else "Claude Code host probe unavailable."
    return {
        "provider": "claude",
        "cli_path": launcher,
        "cli_version": version,
        "build": build,
        "native_launch_available": problem is None,
        "launch_problem": problem,
        "operations": operations(
            problem is None,
            reference=problem is None
            and version == _REFERENCE_VERSION
            and build["entry_sha256"] == _REFERENCE_SHA256
            and platform.system() == "Darwin"
            and platform.machine() == "arm64",
        ),
    }


def launch_argv(build, model, instructions):
    if "\0" in instructions:
        raise ValueError("Claude instructions cannot contain a NUL character.")
    argv = [build.get("entry", "claude")]
    if model is not None:
        argv.append("--model=" + model)
    return [*argv, "--append-system-prompt=" + instructions]
