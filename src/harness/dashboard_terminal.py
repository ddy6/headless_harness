"""Open a verified tmux seat in the local macOS Terminal application."""

import os
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path

from . import launch, store, terminal_open

_OPEN = Path("/usr/bin/open")
_TERMINAL = Path("/System/Applications/Utilities/Terminal.app")


def _require_terminal():
    if sys.platform != "darwin" or not _OPEN.is_file() or not _TERMINAL.is_dir():
        raise launch.LaunchUnavailable("Dashboard terminal actions require macOS Terminal.")


def describe(repo, alias, *, access=None):
    """Describe the permitted action on the server-resolved Git seat."""
    if access not in (None, "read-only", "workspace-write"):
        raise ValueError("Choose read-only or workspace write for this fresh launch.")
    options = {} if access is None else {"workspace_write": access == "workspace-write"}
    try:
        _require_terminal()
        pin = terminal_open.describe_terminal(repo, alias, options=options)
    except (ValueError, RuntimeError, OSError, sqlite3.Error, KeyError) as error:
        if isinstance(
            error, (launch.LaunchUnavailable, store.StateConflict, store.UnresolvedEffect)
        ):
            reason = str(error)
        else:
            reason = "The registered seat or its launcher could not be verified."
        return {"action": None, "pin": None, "reason": reason, "details": {}}
    details = {"Worktree": pin["target"][0]}
    if generation := pin["generation"]:
        epoch = generation[1] + (pin["action"] == "launch")
        details["Generation"] = f"{generation[0]} · epoch {epoch}"
    else:
        details["Generation"] = "New"
    if settings := pin["settings"]:
        details.update(settings)
    return {"action": pin["action"], "pin": pin, "reason": None, "details": details}


def perform(repo, alias, pin):
    """Execute a server-held choice after the opener checks its identity again."""
    _require_terminal()
    if not isinstance(pin, dict):
        raise store.StateConflict("Review the terminal action before confirming it.")
    return terminal_open.open_terminal(repo, alias, detach=True, expected=pin, show=_show)


def _show(repo, alias, directory, request):
    path = terminal_open._window_path(directory, request)
    env = ["/usr/bin/env", "-u", "TMUX", "-u", "TMUX_PANE"]
    for key in ("HOME", "PATH", "XDG_STATE_HOME", "TMUX_TMPDIR"):
        if key in os.environ:
            env.append(f"{key}={os.environ[key]}")
        else:
            env[1:1] = ["-u", key]
    command = [
        *env,
        sys.executable,
        "-I",
        "-m",
        "harness.terminal_open",
        "--attach-window",
        alias,
        request,
    ]
    script = (
        f"#!/bin/sh\ncd {shlex.quote(str(repo.worktree))} || exit 1\nexec {shlex.join(command)}\n"
    )
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o700)
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as stream:
            stream.write(script)
        result = subprocess.run(
            [_OPEN, "-a", _TERMINAL, path], capture_output=True, timeout=5, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise store.UnresolvedEffect(
            "The Terminal window is unconfirmed. Inspect the original seat with harness open."
        ) from error
    if result.returncode:
        raise store.UnresolvedEffect(
            "Terminal did not confirm opening the window. Inspect the original seat with harness open."
        )
