"""Open a verified tmux seat in the local macOS Terminal application."""

import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import host, launch, managed, store, terminal_open
from .discovery import DiscoveryConflict
from .install import InstallConflict

_OPEN = Path("/usr/bin/open")
_TERMINAL = Path("/System/Applications/Utilities/Terminal.app")
TICKET_SECONDS = 120
_UNRESOLVED = (
    "The terminal outcome is unresolved. Inspect the original terminal and durable opener evidence."
)
_DISPLAY_SETTINGS = (
    ("role", "Role"),
    ("model", "Model"),
    ("effort", "Effort"),
    ("access", "Workspace access"),
    ("graph_enrollment", "Graph enrollment"),
    ("graph_revision", "Graph revision"),
)
_ACCESS_DETAILS = (
    ("wait_summary", "WAIT"),
    ("seat_https_hosts", "Seat HTTPS hosts"),
    ("root_permission", "Root permission"),
    ("saved_launch_default", "Saved launch default"),
)


class TerminalControlError(ValueError):
    def __init__(self, category, message, *, reference=None):
        super().__init__(message)
        self.category = category
        self.reference = reference


class _WindowUnresolved(store.UnresolvedEffect):
    def __init__(self, message, reference):
        super().__init__(message)
        self.reference = reference


@dataclass(frozen=True)
class TerminalReview:
    target: tuple[str, str]
    base: str
    pin: dict
    proposal: dict


@dataclass(frozen=True)
class TerminalReceipt:
    state: str
    category: str | None
    message: str
    proposal: dict
    receipt_reference: str | None = None

    def result(self):
        return {
            "state": self.state,
            "category": self.category,
            "message": self.message,
            "proposal": self.proposal,
            "receipt_reference": self.receipt_reference,
        }


def _require_terminal():
    if sys.platform != "darwin" or not _OPEN.is_file() or not _TERMINAL.is_dir():
        raise launch.LaunchUnavailable("Dashboard terminal actions require macOS Terminal.")


def capabilities():
    try:
        _require_terminal()
    except launch.LaunchUnavailable as error:
        return [], str(error)
    if not shutil.which("tmux"):
        return [], "Terminal actions require an installed tmux executable."
    if problem := managed.availability(host.host_report()):
        actions = ["reattach"]
        if launch.can_try_retained(problem):
            actions.append("resume")
        for name, adapter in launch.OPERATOR_ADAPTERS.items():
            if shutil.which(name) and adapter.host_report()["native_launch_available"]:
                return ["launch", *actions], (
                    f"{name.capitalize()} supports operator-controlled launch. Exact resume is unavailable."
                )
        return actions, f"Installed Codex: {problem}. Cold resume checks the seat’s retained host."
    return ["launch", "reattach", "resume"], None


def failure(error, *, after_claim=False):
    if isinstance(error, TerminalControlError):
        return error
    if isinstance(error, DiscoveryConflict):
        return TerminalControlError(
            "unavailable", "The registered terminal target cannot be verified."
        )
    if isinstance(error, (store.StateConflict, InstallConflict)):
        category = "conflict"
    elif isinstance(error, launch.LaunchUnavailable):
        category = "unavailable"
    elif isinstance(error, store.UnresolvedEffect):
        category = "unresolved"
    elif after_claim:
        return TerminalControlError("unresolved", _UNRESOLVED)
    elif isinstance(error, ValueError):
        return TerminalControlError(
            "validation", "The requested seat or launch settings are invalid."
        )
    else:
        return TerminalControlError(
            "unavailable", "The registered seat or its launcher could not be verified."
        )
    message = " ".join(str(error).split())
    if len(message) > 320 or not message.isprintable():
        message = (
            _UNRESOLVED if category == "unresolved" else "The terminal action requires inspection."
        )
    reference = error.reference if isinstance(error, _WindowUnresolved) else None
    return TerminalControlError(category, message, reference=reference)


def describe(repo, alias, *, access=None):
    """Describe the permitted action on the server-resolved Git seat."""
    if access not in (None, "read-only", "workspace-write", "operator-controlled"):
        raise ValueError("Choose read-only or workspace write for this fresh launch.")
    options = {} if access is None else {"workspace_write": access == "workspace-write"}
    if access == "operator-controlled":
        options = {"operator_access": True}
    try:
        _require_terminal()
        pin = terminal_open.describe_terminal(repo, alias, options=options)
    except (ValueError, RuntimeError, OSError, sqlite3.Error, KeyError) as error:
        problem = failure(error)
        return {
            "action": None,
            "pin": None,
            "reason": str(problem),
            "category": problem.category,
            "details": {},
        }
    details = {"Worktree": pin["target"][0]}
    if generation := pin["generation"]:
        epoch = generation[1] + (pin["action"] == "launch")
        details["Generation"] = f"{generation[0]} · epoch {epoch}"
    else:
        details["Generation"] = "New"
    if settings := pin["settings"]:
        details.update(settings)
    return {"action": pin["action"], "pin": pin, "reason": None, "details": details}


def _generation(state, identity=None):
    lineage, epoch, thread = identity if identity is not None else (None, None, None)
    return {"state": state, "lineage": lineage, "epoch": epoch, "thread": thread}


def review(repo, target, alias, *, base, team, access=None):
    choice = describe(repo, alias, access=access)
    if not choice["action"]:
        raise TerminalControlError(choice["category"], choice["reason"])
    pin = choice["pin"]
    if pin["deployment"] != target[0]:
        raise store.StateConflict("The confirmed deployment changed. Refresh Teams.")
    existing = pin["generation"]
    previous = None
    if choice["action"] != "launch":
        generation = _generation("current", existing)
    elif existing:
        previous = _generation("current", existing)
        generation = _generation("new_epoch", (existing[0], existing[1] + 1, None))
    else:
        generation = _generation("new")
    settings = pin["settings"]
    projection = {
        "deployment": target[0],
        "team": team,
        "seat": alias,
        "worktree_key": target[1],
        "configuration_worktree": pin["config_worktree"][0],
        "target_worktree": pin["target"][0],
        "action": choice["action"],
        "generation": generation,
        "previous_generation": previous,
    }
    from . import named

    for shortcut in named.links(target[0]):
        if shortcut["alias"] == alias and shortcut["worktree_key"] == target[1]:
            _, proof = named.resolve(shortcut["name"])
            named.guard(repo, alias, proof, pin)
            projection["launch_name"] = shortcut["name"]
            pin = {**pin, "shortcut": proof}
    if pin.get("candidate_build"):
        projection["candidate_build"] = pin["candidate_build"]
    if pin.get("retained_reason"):
        projection["retained_reason"] = pin["retained_reason"]
    if pin.get("fallback_build"):
        projection["fallback_build"] = pin["fallback_build"]
    if pin.get("running_build"):
        projection["running_build"] = pin["running_build"]
        projection.update(host.installed_comparison(pin["running_build"]))
    if "Provider" in settings:
        projection["provider"] = settings["Provider"]
    for key, label in _ACCESS_DETAILS:
        if label in settings:
            projection[key] = settings[label]
    for key, label in _DISPLAY_SETTINGS:
        value = settings.get(label)
        projection[key] = None if value in ("Unavailable", "No applied plan") else value
    return TerminalReview(target, base, pin, projection)


def browser_preview(review):
    proposal = review.proposal

    def generation(value):
        return (
            "New"
            if value["state"] == "new"
            else (
                f"{value['lineage']} · epoch {value['epoch']}"
                + (f" · {value['thread']}" if value["thread"] else "")
            )
        )

    details = {
        "Deployment": proposal["deployment"],
        "Team": proposal["team"],
        "Configuration worktree": proposal["configuration_worktree"],
        "Worktree": proposal["target_worktree"],
        "Generation": generation(proposal["generation"]),
    }
    if "launch_name" in proposal:
        details["Launch name"] = proposal["launch_name"]
    if build := proposal.get("candidate_build"):
        details["Codex executable"] = f"{build.get('version')} · {build.get('entry')}"
    if reason := proposal.get("retained_reason"):
        details["Retained Codex selected"] = reason
    if fallback := proposal.get("fallback_build"):
        details["Retained option after storage verification"] = str(fallback.get("version"))
    if running := proposal.get("running_build"):
        details["Connected Codex"] = str(running.get("version") or "Unknown")
    if installed := proposal.get("installed_build"):
        details["Installed Codex"] = installed.get("version")
        if proposal["upgrade_deferred"]:
            details["Host update"] = "Deferred until cold reconnect"
    if "provider" in proposal:
        details["Provider"] = proposal["provider"]
    for key, label in _ACCESS_DETAILS:
        if key in proposal:
            details[label] = proposal[key]
    if proposal["previous_generation"]:
        details["Previous generation"] = generation(proposal["previous_generation"])
    for key, label in _DISPLAY_SETTINGS:
        details[label] = proposal[key] or (
            "No applied plan"
            if key == "graph_revision" and proposal["graph_enrollment"]
            else "Unavailable"
        )
    return {"action": proposal["action"], "alias": proposal["seat"], "details": details}


def offer(tickets, review):
    from .dashboard_config import confirm_terminal

    return tickets.offer(
        review.target,
        lambda: confirm_terminal(review),
        expires_in=TICKET_SECONDS,
        progress=TerminalReceipt(
            "in_progress", None, "The terminal action is in progress.", review.proposal
        ),
        unresolved=TerminalReceipt("unresolved", "unresolved", _UNRESOLVED, review.proposal),
    )


def receipt(review, *, problem=None, result=None):
    if problem is not None:
        state = "unresolved" if problem.category == "unresolved" else "refused"
        return TerminalReceipt(
            state, problem.category, str(problem), review.proposal, problem.reference
        )
    terminal = result.get("terminal", {})
    reference = result.get("receipt_reference")
    if (
        terminal.get("window") != "requested"
        or terminal.get("disposition") != review.proposal["action"]
        or result.get("alias") != review.proposal["seat"]
    ):
        return TerminalReceipt("unresolved", "unresolved", _UNRESOLVED, review.proposal, reference)
    return TerminalReceipt(
        "window_requested",
        None,
        f"Requested a Terminal window for {review.proposal['seat']}.",
        review.proposal,
        reference,
    )


def perform(repo, alias, pin):
    """Execute a server-held choice after the opener checks its identity again."""
    _require_terminal()
    if not isinstance(pin, dict):
        raise store.StateConflict("Review the terminal action before confirming it.")
    reference = None

    def show_window(repo, alias, directory, request):
        nonlocal reference
        # A digest identifies this durable window receipt without returning its capability token.
        reference = "window:" + store.fingerprint(request)
        try:
            _show(repo, alias, directory, request)
        except Exception as error:
            message = str(error) if isinstance(error, store.UnresolvedEffect) else _UNRESOLVED
            raise _WindowUnresolved(message, reference) from None

    result = terminal_open.open_terminal(repo, alias, detach=True, expected=pin, show=show_window)
    return {**result, "receipt_reference": reference}


def _show(repo, alias, directory, request):
    path = terminal_open._window_path(directory, request)
    env = ["/usr/bin/env", "-u", "TMUX", "-u", "TMUX_PANE"]
    for key in ("HOME", "PATH", "XDG_STATE_HOME", "TMUX_TMPDIR", "HARNESS_CODEX_EXECUTABLE"):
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
