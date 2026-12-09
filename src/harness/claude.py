"""Discover the native Claude Code operator CLI without opening a conversation."""

import os
import platform
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .operator_probe import digest, probe


def operations(available=False):
    return [
        {
            "operation": "launch",
            "status": "supported" if available else "unavailable",
            "reason": "Native operator CLI interface verified."
            if available
            else "Check the native Claude Code executable.",
            "evidence": "local-interface",
        },
        *(
            {"operation": name, "status": status, "reason": reason, "evidence": "operator-adapter"}
            for name, status, reason in (
                (
                    "session-capture",
                    "unverified",
                    "No independently observed interactive session UUID.",
                ),
                (
                    "exact-resume",
                    "unavailable",
                    "Requires an attested session and a positive exact-UUID resume.",
                ),
                ("reattach", "unavailable", "No verified interactive writer binding."),
                (
                    "role-delivery",
                    "unverified",
                    "Instructions are requested without native readback.",
                ),
                ("effective-model", "unverified", "No authenticated model readback."),
                (
                    "managed-access",
                    "unavailable",
                    "Claude Code handles native trust and permissions.",
                ),
            )
        ),
    ]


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
        "operations": operations(problem is None),
    }


def launch_argv(build, model, instructions):
    if "\0" in instructions:
        raise ValueError("Claude instructions cannot contain a NUL character.")
    argv = [build.get("entry", "claude")]
    if model is not None:
        argv.append("--model=" + model)
    return [*argv, "--append-system-prompt=" + instructions]
