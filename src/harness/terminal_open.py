"""Open one operator terminal and corroborate its managed writer before reattaching."""

import fcntl
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import store
from .discovery import deployment_for, discover

_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_TOKEN = re.compile(r"[0-9a-f]{32}")
_PANE_FORMAT = "#{pid}|#{session_id}|#{pane_id}|#{pane_pid}|#{pane_tty}|#{pane_dead}"
_TIMEOUT = 5


def register(commands, output_flag):
    parser = commands.add_parser("open", help="open or reattach a managed operator terminal")
    parser.add_argument("alias")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--foreground", action="store_true", help="use this interactive terminal")
    mode.add_argument("--detach", action="store_true", help="open without attaching this shell")
    parser.add_argument("--managed", action="store_true", help="use the managed Codex launcher")
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument("--workspace-write", action="store_true")
    parser.add_argument("--delegate-mail", action="store_true")
    parser.add_argument("--automatic-return", action="store_true")
    graph = parser.add_mutually_exclusive_group()
    graph.add_argument("--graph", action="store_true", help="enroll as a graph participant")
    graph.add_argument("--graph-mode", choices=("auto", "off", "participant", "coordinator"))
    output_flag(parser)


def _options(args):
    options = {
        "model": args.model,
        "effort": args.effort,
        "workspace_write": args.workspace_write,
        "delegate_mail": args.delegate_mail,
        "automatic_return": args.automatic_return,
        "graph_work": args.graph,
    }
    if args.graph_mode is not None:
        options["graph_mode"] = args.graph_mode
    return {
        key: value for key, value in options.items() if value is not None and value is not False
    }


def dispatch(args):
    return open_terminal(
        discover(Path.cwd()),
        args.alias,
        foreground=args.foreground,
        detach=args.detach,
        options=_options(args),
    )


def _paths(deployment, alias):
    if not isinstance(alias, str) or not _ALIAS.fullmatch(alias):
        raise ValueError("Choose a valid seat alias.")
    store.private_dir(deployment.directory)
    family = deployment.directory / "terminal-open"
    family.mkdir(mode=0o700, exist_ok=True)
    store.private_dir(family)
    directory = family / alias
    directory.mkdir(mode=0o700, exist_ok=True)
    store.private_dir(directory)
    return directory


def _read(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        _private_file(os.fstat(stream.fileno()))
        data = stream.read(16_385)
    if len(data) > 16_384:
        raise store.UnresolvedEffect(
            "The terminal receipt is damaged. Inspect the original terminal."
        )
    try:
        result = json.loads(data)
    except ValueError:
        result = None
    if not isinstance(result, dict) or result.get("schema") != 1:
        raise store.UnresolvedEffect(
            "The terminal receipt is damaged. Inspect the original terminal."
        )
    return result


def _private_file(info):
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or info.st_mode & 0o077
    ):
        raise store.StateConflict("Terminal state requires owner-only regular files.")


def _write(path, value):
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as stream:
        temporary = Path(stream.name)
        try:
            stream.write(store.encoded({"schema": 1, **value}) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _operation(path):
    fd = os.open(path, os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDWR | os.O_CREAT, 0o600)
    try:
        _private_file(os.fstat(fd))
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise store.StateConflict("Another opener already owns this seat operation.") from error
        yield
    finally:
        os.close(fd)


def _locked(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    try:
        _private_file(os.fstat(fd))
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(fd)


def _ledger(deployment, alias):
    with store.connect(deployment.directory, deployment.id, readonly=True) as db:
        row = next((r for r in store.seats(db) if r["alias"] == alias), None)
        if row and row["phase"] == "reserved" and (row["spec"] or {}).get("fork"):
            from . import forks

            proof = forks.receipt(db, row["lineage"], row["epoch"])
            if proof and proof["status"] == "confirmed" and proof["phase"] == "attempted":
                value = json.loads(proof["receipt"])
                row["pending_fork_thread"] = value.get("thread")
        return row


def _generation(row):
    return [row["lineage"], row["epoch"], row["native_thread"]] if row else None


def _seat_locked(deployment, row):
    return bool(row and _locked(deployment.directory / f"managed-{row['lineage']}.lock"))


def _selection(deployment, row):
    from .managed import DISCONNECTED

    if _seat_locked(deployment, row):
        raise store.StateConflict("The original managed writer already owns this seat.")
    if row is None or row["launch_state"] == "failed":
        return "launch"
    if (
        row["phase"] == "active" and row["native_thread"] and row["endpoint"] == DISCONNECTED
    ) or row.get("pending_fork_thread"):
        return "resume"
    raise store.UnresolvedEffect(
        "The existing seat requires inspection before opening. Run harness status."
    )


class _Tmux:
    def __init__(self, deployment):
        from .launch import LaunchUnavailable

        binary = shutil.which("tmux")
        if binary is None:
            raise LaunchUnavailable(
                "tmux is unavailable. Use harness open SEAT --foreground in an interactive shell."
            )
        self.prefix = [
            binary,
            "-f",
            "/dev/null",
            "-L",
            "harness-" + store.fingerprint(deployment.id)[:24],
        ]
        self.env = {**os.environ, "LC_ALL": "C"}

    def _query(self, *args):
        try:
            return subprocess.run(
                [*self.prefix, *args],
                capture_output=True,
                text=True,
                timeout=_TIMEOUT,
                env=self.env,
            )
        except (OSError, subprocess.TimeoutExpired, UnicodeError) as error:
            raise store.UnresolvedEffect(
                "The tmux operation was not confirmed. Inspect its original terminal."
            ) from error

    def create(self, repo, alias, ticket):
        home = Path.home()
        env = [
            arg
            for name, value in {
                "PATH": os.environ.get("PATH", os.defpath),
                "HOME": str(home),
                "CODEX_HOME": os.environ.get("CODEX_HOME") or str(home / ".codex"),
                "XDG_STATE_HOME": os.environ.get("XDG_STATE_HOME", ""),
            }.items()
            for arg in ("-e", f"{name}={value}")
        ]
        result = self._query(
            "new-session",
            "-d",
            "-P",
            "-F",
            _PANE_FORMAT,
            "-s",
            ticket["session"],
            "-c",
            str(repo.worktree),
            *env,
            sys.executable,
            "-I",
            "-m",
            "harness.terminal_open",
            alias,
            ticket["token"],
            ";",
            "set-option",
            "-g",
            "mouse",
            "on",
        )
        if result.returncode:
            raise store.UnresolvedEffect(
                "tmux did not confirm creation. Inspect the recorded terminal attempt."
            )
        return _pane(result.stdout)

    def find(self, session):
        result = self._query("list-panes", "-s", "-t", "=" + session, "-F", _PANE_FORMAT)
        if result.returncode:
            if result.stderr.startswith(
                ("can't find session:", "no server running on ", "no sessions")
            ):
                return None
            raise store.UnresolvedEffect("tmux could not verify the recorded seat terminal.")
        return _pane(result.stdout)

    def attach(self, pane, session):
        # Evaluate identity in the same tmux command queue as attach. The
        # compared values came from the bounded pane parser, never a shell.
        condition = "1"
        for name, field in zip(
            ("pid", "session_id", "pane_id", "pane_pid", "pane_tty", "pane_dead"),
            ("server_pid", "session_id", "pane_id", "pid", "tty", "dead"),
            strict=True,
        ):
            condition = "#{&&:" + condition + ",#{==:#{" + name + "}," + pane[field] + "}}"
        status = subprocess.call(
            [
                *self.prefix,
                "if-shell",
                "-F",
                "-t",
                pane["pane_id"],
                condition,
                "attach-session -t =" + session,
                "attach-session -t =harness-no-matching-pane-" + session,
            ],
            env=self.env,
        )
        if status:
            raise store.UnresolvedEffect(
                "tmux did not confirm attach. The recorded terminal remains inspectable."
            )


def _pane(output):
    rows = output.splitlines()
    fields = rows[0].split("|") if len(rows) == 1 else []
    if (
        len(fields) != 6
        or not fields[0].isdecimal()
        or not fields[3].isdecimal()
        or not re.fullmatch(r"\$[0-9]+", fields[1])
        or not re.fullmatch(r"%[0-9]+", fields[2])
        or not re.fullmatch(r"/dev/[A-Za-z0-9_./-]+", fields[4])
        or fields[5] not in {"0", "1"}
    ):
        raise store.UnresolvedEffect("tmux did not identify exactly one seat pane.")
    return dict(
        zip(("server_pid", "session_id", "pane_id", "pid", "tty", "dead"), fields, strict=True)
    )


def _worker_proof(directory, ticket):
    token = ticket.get("token")
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        raise store.UnresolvedEffect("The terminal attempt identity is damaged.")
    proof = _read(directory / f"{token}.worker")
    held = _locked(directory / f"{token}.lock")
    if proof is not None and proof.get("token") != token:
        raise store.UnresolvedEffect("The terminal worker receipt has a different origin.")
    return proof, held


def _verified_pane(pane, proof, held):
    return bool(
        pane
        and proof
        and held
        and pane["dead"] == "0"
        and proof.get("pid") == pane["pid"]
        and proof.get("tty") == pane["tty"]
    )


def _matches_writer(deployment, row, proof):
    from .managed import DISCONNECTED, ENDPOINT_PREFIX

    if not row or not proof or not isinstance(writer := proof.get("writer"), dict):
        return False
    endpoint = row["endpoint"]
    return (
        row["phase"] == "active"
        and row["launch_state"] == "adopted"
        and [writer.get(key) for key in ("lineage", "epoch", "thread")] == _generation(row)
        and writer.get("endpoint") == endpoint
        and isinstance(endpoint, str)
        and endpoint.startswith(ENDPOINT_PREFIX)
        and endpoint != DISCONNECTED
        and _seat_locked(deployment, row)
    )


def _prior(deployment, alias, directory, ticket, tmux, requested):
    proof, held = _worker_proof(directory, ticket)
    row = _ledger(deployment, alias)
    if ticket["kind"] == "tmux":
        if tmux is None:
            tmux = _Tmux(deployment)
        actual = tmux.find(ticket["session"])
        if actual is not None:
            saved = ticket.get("pane")
            if (
                (saved is None or saved == actual)
                and _verified_pane(actual, proof, held)
                and _matches_writer(deployment, row, proof)
            ):
                if requested and requested != ticket["options"]:
                    raise store.StateConflict("Use the original seat settings when reattaching.")
                if saved is None:
                    _write(directory / "current.json", {**ticket, "pane": actual})
                return tmux, actual
            raise store.UnresolvedEffect(
                "The seat pane is starting or its owner is unverified. Inspect the original terminal."
            )
    if held:
        raise store.StateConflict("The original terminal process still owns this seat.")
    # A missing pane never clears an uncertain creation, or an unresolved launch.
    if ticket.get("pane") is None and not (proof and proof.get("finished")):
        raise store.UnresolvedEffect(
            "The original terminal creation is unresolved. Inspect the recorded attempt."
        )
    _selection(deployment, row)
    return tmux, None


def _wait_boot(directory, ticket, pane):
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        proof, held = _worker_proof(directory, ticket)
        if _verified_pane(pane, proof, held):
            return
        if proof and proof.get("finished"):
            break
        time.sleep(0.02)
    raise store.UnresolvedEffect(
        "tmux created a pane, but its terminal owner is unverified. Inspect the original attempt."
    )


def _ticket(deployment, repo, alias, directory, kind, options):
    from . import launch

    row = _ledger(deployment, alias)
    action = _selection(deployment, row)
    if action == "launch":
        preview = launch.launch(repo, alias, dry_run=True, managed=True, **options)
        if not preview["cli_available"]:
            raise launch.LaunchUnavailable(
                preview["launch_problem"] or "Managed Codex is unavailable."
            )
    elif options:
        raise store.StateConflict(
            "Resume uses the saved generation settings. Open this seat without launch overrides."
        )
    token = secrets.token_hex(16)
    ticket = {
        "kind": kind,
        "action": action,
        "token": token,
        "deployment": deployment.id,
        "alias": alias,
        "worktree": str(repo.worktree),
        "generation": _generation(row),
        "fork_thread": row.get("pending_fork_thread") if row else None,
        "session": "harness-" + store.fingerprint(alias)[:12] + "-" + token[:12],
        "options": options,
    }
    _write(directory / "current.json", ticket)
    return ticket


def open_terminal(repo, alias, *, foreground=False, detach=False, options=None):
    """Open an interactive operator endpoint using the current deployment ledger."""
    from .launch import LaunchUnavailable

    if foreground and detach:
        raise ValueError("Choose either current-terminal or detached mode.")
    if not detach and (not os.isatty(0) or not os.isatty(1)):
        raise LaunchUnavailable(
            "Opening an interactive terminal requires a TTY. Use --detach to leave it open."
        )
    if not (foreground or detach) and os.environ.get("TMUX"):
        raise LaunchUnavailable("Attach from outside tmux, or use --detach here.")
    deployment = deployment_for(repo)
    if deployment is None:
        raise LaunchUnavailable("Run harness init in this deployment before opening a seat.")
    tmux = None if foreground else _Tmux(deployment)
    directory = _paths(deployment, alias)
    options = dict(options or {})
    pane, ticket = None, None
    with _operation(directory / "operation.lock"):
        previous = _read(directory / "current.json")
        if previous is not None:
            _check_ticket(previous, deployment, alias)
            tmux, pane = _prior(deployment, alias, directory, previous, tmux, options)
        if pane is None:
            ticket = _ticket(
                deployment, repo, alias, directory, "foreground" if foreground else "tmux", options
            )
            if not foreground:
                pane = tmux.create(repo, alias, ticket)
                _write(directory / "current.json", {**ticket, "pane": pane})
                _wait_boot(directory, ticket, pane)
                if tmux.find(ticket["session"]) != pane:
                    raise store.UnresolvedEffect(
                        "The new seat pane changed before it could be opened."
                    )
    if foreground:
        if ticket is None:
            raise store.StateConflict(
                "This seat already has a verified tmux terminal. Open that terminal without --foreground."
            )
        return _run_worker(repo, deployment, alias, directory, ticket["token"])
    disposition = ticket["action"] if ticket else "reattach"
    if not detach:
        tmux.attach(pane, (ticket or previous)["session"])
    return {
        "alias": alias,
        "terminal": {"mode": "tmux", "disposition": disposition, "detached": detach},
        "message": f"{alias} terminal {'is available in tmux' if detach else 'detached from this client'}.",
    }


def _check_ticket(ticket, deployment, alias):
    token = ticket.get("token")
    if (
        ticket.get("deployment") != deployment.id
        or ticket.get("alias") != alias
        or not isinstance(token, str)
        or not _TOKEN.fullmatch(token)
        or ticket.get("session") != "harness-" + store.fingerprint(alias)[:12] + "-" + token[:12]
        or ticket.get("kind") not in {"tmux", "foreground"}
        or ticket.get("action") not in {"launch", "resume"}
        or not isinstance(ticket.get("options"), dict)
    ):
        raise store.UnresolvedEffect(
            "The terminal attempt does not match this deployment and seat."
        )


def _run_worker(repo, deployment, alias, directory, token):
    from . import launch

    ticket = _read(directory / "current.json")
    if (
        ticket is None
        or ticket.get("token") != token
        or ticket.get("worktree") != str(repo.worktree)
    ):
        raise store.StateConflict("This terminal has no matching private open attempt.")
    _check_ticket(ticket, deployment, alias)
    receipt = directory / f"{token}.worker"
    with _operation(directory / f"{token}.lock"):
        if _read(receipt) is not None:
            raise store.StateConflict("This terminal open attempt has already been used.")
        row = _ledger(deployment, alias)
        if (
            _generation(row) != ticket["generation"]
            or _selection(deployment, row) != ticket["action"]
            or (row.get("pending_fork_thread") if row else None) != ticket["fork_thread"]
        ):
            raise store.StateConflict("The recorded seat changed before terminal startup.")
        proof = {"token": token, "pid": str(os.getpid()), "tty": os.ttyname(0)}
        _write(receipt, proof)

        def on_writer(binding):
            proof["writer"] = binding
            _write(receipt, proof)

        try:
            if ticket["action"] == "resume":
                return launch.resume_managed(
                    repo,
                    alias,
                    expected_generation=ticket["generation"],
                    on_writer=on_writer,
                )
            return launch.launch(
                repo, alias, dry_run=False, managed=True, on_writer=on_writer, **ticket["options"]
            )
        finally:
            # Preserve a consumed attempt even when no writer was adopted.
            _write(receipt, {**proof, "finished": True})


def _worker_main():
    from .launch import LaunchUnavailable

    try:
        alias, token = sys.argv[1:]
        repo = discover(Path.cwd())
        deployment = deployment_for(repo)
        if deployment is None:
            raise store.StateConflict("The terminal deployment is unavailable.")
        _run_worker(repo, deployment, alias, _paths(deployment, alias), token)
    except (ValueError, OSError, LaunchUnavailable, store.UnresolvedEffect) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_worker_main())
