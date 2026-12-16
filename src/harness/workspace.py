"""Checkout-scoped first use over Teams control. No command strings or direct policy edits."""

import json
import os
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from . import config, dashboard_config, discovery, install, library, store, terminal_settings
from .control_stdio import SetupRefused
from .dashboard_terminal import TerminalControlError

REFERENCE_LIMIT = 128


def _choices(repo):
    return library.template_choices(repo, limit=256, width=REFERENCE_LIMIT)


@dataclass(frozen=True)
class Review:
    repo: discovery.Repository
    path: Path
    identity: str
    expires: float
    ticket: str
    latest: dict | None
    snapshot: tuple
    action: str
    value: str


def _hold():
    raise store.StateConflict("Review this checkout again.")


def _target(path):
    root = Path(path)
    if not root.is_absolute() or root.resolve(strict=True) != root:
        _hold()
    repo = discovery.discover(root)
    if root != repo.worktree:
        _hold()
    state = discovery._state_directory(repo)
    info = root.stat()
    identity = store.fingerprint(
        store.encoded(
            [
                str(root),
                info.st_dev,
                info.st_ino,
                str(repo.common_dir),
                repo.device,
                repo.inode,
                str(state),
            ]
        )
    )
    return repo, identity, state / "workspace-receipts" / store.fingerprint(str(root))


def _latest(path, identity):
    for directory in (path.parent.parent, path.parent):
        if not discovery._private_node(directory, directory=True):
            return None
    if not discovery._private_node(path, directory=False):
        return None
    if path.stat().st_size > 1024:
        _hold()
    row = json.loads(path.read_bytes())
    if (
        row.get("identity") != identity
        or row.get("state") not in ("pending", "applied")
        or not re.fullmatch("[a-f0-9]{32}", row["ticket"])
        or row["action"] not in ("initialize", "save")
    ):
        _hold()
    return {key: row[key] for key in ("identity", "ticket", "action", "state")}


def _initialize(repo, value, review=None):
    from .cli import initialize

    return initialize(
        repo,
        SimpleNamespace(
            template=value, dry_run=review is None, name=None, seat=None, accept_startup=False
        ),
        review=review,
    )


def _plan(repo, action, value):
    if action == "initialize":
        if install.read_lock(repo.worktree / ".harness"):
            _hold()
        files = library.template_files(repo, value) if "@" in value else config.preset_files(value)
        info = _initialize(repo, value)
        if any(row["action"] not in ("unchanged", "create") for row in info["files"]):
            _hold()
        roles = config.compile_config(files, validate_codex=False)["role_revisions"]
        changes = [row["path"] for row in info["files"] if row["action"] == "create"]
        review = (info["digest"], info["files"])
        reference = value
    elif action == "save":
        files, base = dashboard_config._current(repo)
        portable, roles = library.prepare_template(files, value, project=repo.worktree)
        head = library.latest(repo, "templates", value)
        reference = f"{value}@{head + 1}"
        if len(reference) > REFERENCE_LIMIT:
            raise TerminalControlError(
                "validation", "Use a shorter name. The next reference exceeds 128 characters."
            )
        if not head and _choices(repo)[2]:
            raise TerminalControlError(
                "conflict", "The template list is full. Review an existing name."
            )
        changes = sorted(portable)
        review = (base, head)
    else:
        _hold()
    if (
        len(changes) > 128
        or len(roles) > 128
        or any(not re.fullmatch(r"[a-zA-Z0-9_./-]{1,128}", name) for name in [*changes, *roles])
    ):
        _hold()
    return review, dict(
        action=action, value=value, reference=reference, assets=changes, roles=sorted(roles)
    )


def _inspect(repo, identity, latest):
    saved, limited, full = _choices(repo)
    return dict(
        identity=identity,
        trusted=terminal_settings.trusted_checkout(repo.worktree),
        initialized=bool(install.read_lock(repo.worktree / ".harness")),
        templates=[*config.PRESETS, *saved],
        templates_limited=limited,
        templates_full=full,
        latest=latest,
    )


def _record(path, row):
    install.replace_file(path, store.encoded(row))
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _execute(repo, action, value, review):
    if action == "initialize":
        result = _initialize(repo, value, review)
        if not result["deployment"] or result["digest"] != review[0]:
            _hold()
    else:
        with install.locked_directory(repo.worktree / ".harness", create=False, wait=False):
            files, base = dashboard_config._current(repo)
            if base != review[0]:
                _hold()
            reference = library.save_template(repo, files, value, expected_latest=review[1])
            if reference != f"{value}@{review[1] + 1}":
                _hold()


def _apply(repo, path, identity, ticket, prepared):
    if not prepared:
        _hold()
    old_latest = prepared.latest
    if (
        prepared.path,
        prepared.identity,
        prepared.ticket,
    ) != (path, identity, ticket):
        _hold()
    started = False
    try:
        if prepared.repo != repo or time.monotonic() >= prepared.expires:
            _hold()
        for directory in (path.parent.parent, path.parent):
            discovery._make_private_directory(directory)
        with install.locked_directory(path.parent, create=False, wait=False):
            action, value = prepared.action, prepared.value
            review, plan = _plan(repo, action, value)
            if (
                prepared.snapshot
                != (review, plan, terminal_settings.trusted_checkout(repo.worktree))
                or time.monotonic() >= prepared.expires
                or old_latest != _latest(path, identity)
                or _target(repo.worktree) != (repo, identity, path)
            ):
                _hold()
            # Keep the previous exact result reachable after a later confirmation.
            if old_latest:
                archived = path.with_suffix("." + old_latest["ticket"])
                prior = _latest(archived, identity)
                if prior is None:
                    _record(archived, old_latest)
                elif prior != old_latest:
                    _hold()
            row = dict(identity=identity, action=action, ticket=ticket, state="pending")
            # Even a failed pending-marker write may have replaced the file.
            started = True
            _record(path, row)
            _execute(repo, action, value, review)
            if _target(repo.worktree) != (repo, identity, path):
                _hold()
            row["state"] = "applied"
            _record(path, row)
            return row
    except Exception as error:
        if started:
            raise TerminalControlError(
                "unresolved", "Read the original receipt. Do not retry."
            ) from None
        message = (
            "Setup is locked. Refresh after the writer finishes."
            if isinstance(error, BlockingIOError)
            else "Setup did not start. Refresh the checkout and review again."
        )
        raise SetupRefused(identity, ticket, message) from None


def control(session, request):
    """One expiring review per connection. Closing it cancels an unused review."""
    try:
        if any(
            not isinstance(v, str)
            or not v.isprintable()
            or not v
            or len(v) > (4096 if k == "path" else REFERENCE_LIMIT)
            for k, v in request.items()
            if k != "schema"
        ):
            _hold()
        op = request["op"]
        previous, session.workspace_review = session.workspace_review, None
        repo, identity, path = _target(request["path"])
        latest = _latest(path, identity)
        if op == "workspace-inspect":
            return _inspect(repo, identity, latest)
        if request["identity"] != identity:
            _hold()
        if op == "workspace-receipt":
            token = request["ticket"]
            if not re.fullmatch("[a-f0-9]{32}", token):
                _hold()
            if latest and latest["ticket"] == token:
                return latest
            previous_result = _latest(path.with_suffix("." + token), identity)
            if not previous_result or previous_result["ticket"] != token:
                _hold()
            return previous_result
        if latest and latest["state"] == "pending":
            raise TerminalControlError("unresolved", "Pending setup. Check the original receipt.")
        if op == "workspace-preview":
            review, plan = _plan(repo, request["action"], request["value"])
            trust = terminal_settings.trusted_checkout(repo.worktree)
            view = dict(plan, identity=identity, ticket=secrets.token_hex(16), trusted=trust)
            session.workspace_review = Review(
                repo,
                path,
                identity,
                time.monotonic() + 120,
                view["ticket"],
                latest,
                (review, plan, trust),
                request["action"],
                request["value"],
            )
            return view
        return _apply(repo, path, identity, request["ticket"], previous)
    except TerminalControlError:
        raise
    except BlockingIOError:
        raise TerminalControlError(
            "conflict", "Setup is locked. Refresh after the writer finishes."
        ) from None
    except PermissionError:
        raise TerminalControlError(
            "unavailable", "Access denied. Check folder permissions."
        ) from None
    except (store.StateConflict, install.InstallConflict, library.LibraryConflict):
        raise TerminalControlError(
            "conflict", "Review the checkout, template and latest receipt again."
        ) from None
    except Exception:
        raise TerminalControlError(
            "validation",
            "Choose an accessible Git root and compatible template. Keep private state outside Git.",
        ) from None
