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

from . import config, host, store, terminal_settings
from .discovery import deployment_for, discover, for_seat
from .launch import OPERATOR_ADAPTERS

_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_TOKEN = re.compile(r"[0-9a-f]{32}")
_PANE_FORMAT = "#{pid}|#{session_id}|#{pane_id}|#{pane_pid}|#{pane_tty}|#{pane_dead}"
_TIMEOUT = 5
_TERMINAL_ENV = ("LC_ALL", "LC_CTYPE", "LANG", "NO_COLOR")


def register(commands, output_flag):
    parser = commands.add_parser("open", help="open or reattach a managed operator terminal")
    parser.add_argument("alias")
    parser.add_argument(
        "--dry-run", action="store_true", help="inspect the saved or configured terminal action"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--pending",
        action="store_true",
        help="return to the original detached pane before admission",
    )
    mode.add_argument("--foreground", action="store_true", help="use this interactive terminal")
    mode.add_argument("--detach", action="store_true", help="open without attaching this shell")
    parser.add_argument("--managed", action="store_true", help="use the managed Codex launcher")
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument(
        "--access", choices=("read-only", "workspace-write", "development", "git-sync")
    )
    parser.add_argument("--workspace-write", action="store_true")
    parser.add_argument(
        "--development",
        action="store_true",
        help="select local development permissions for a fresh seat",
    )
    parser.add_argument("--delegate-mail", action="store_true")
    parser.add_argument("--automatic-return", action="store_true")
    graph = parser.add_mutually_exclusive_group()
    graph.add_argument("--graph", action="store_true", help="enroll as a graph participant")
    graph.add_argument("--graph-mode", choices=("auto", "off", "participant", "coordinator"))
    output_flag(parser)


def _options(args):
    options = {
        "managed": args.managed,
        "access_mode": args.access,
        "model": args.model,
        "effort": args.effort,
        "workspace_write": args.workspace_write,
        "development": args.development,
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
    if args.pending:
        if _options(args):
            raise ValueError("Continue the original opening without new settings.")
        return pending(discover(Path.cwd()), args.alias, dry_run=args.dry_run)
    if args.dry_run:
        repo = discover(Path.cwd())
        pin = describe_terminal(
            repo,
            args.alias,
            options=_options(args),
            operator_preview=True,
            detached_only=args.detach,
        )
        from .host import installed_comparison

        return {
            "result": {
                **installed_comparison(pin.get("running_build")),
                "deployment": pin["deployment"],
                "alias": args.alias,
                "action": pin["action"],
                "generation": pin["generation"],
                "worktree": pin["target"][0],
                "settings": pin["settings"],
                **{
                    k: pin[k]
                    for k in (
                        "candidate_build",
                        "running_build",
                        "fallback_build",
                        "retained_reason",
                    )
                    if k in pin
                },
                **pin.get("provider_evidence", {}),
                "dry_run": True,
            }
        }
    return open_terminal(
        discover(Path.cwd()),
        args.alias,
        foreground=args.foreground,
        detach=args.detach,
        options=_options(args),
    )


def _paths(deployment, alias, *, create=True):
    if not isinstance(alias, str) or not _ALIAS.fullmatch(alias):
        raise ValueError("Choose a valid seat alias.")
    store.private_dir(deployment.directory)
    directory = deployment.directory
    for name in ("terminal-open", alias):
        directory /= name
        if create:
            directory.mkdir(mode=0o700, exist_ok=True)
        try:
            store.private_dir(directory)
        except FileNotFoundError:
            if create:
                raise
            return None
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
def _operation(path, *, wait=False):
    fd = os.open(path, os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDWR | os.O_CREAT, 0o600)
    try:
        _private_file(os.fstat(fd))
        deadline = time.monotonic() + _TIMEOUT if wait else 0
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if not wait or time.monotonic() >= deadline:
                    raise store.StateConflict(
                        "Another opener already owns this seat operation."
                    ) from error
                time.sleep(0.02)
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


def _opener_ledger(deployment, alias, *, history):
    with store.connect(deployment.directory, deployment.id, readonly=True) as db:
        row = next((r for r in store.seats(db) if r["alias"] == alias), None)
        if row:
            observed = db.execute(
                "SELECT model,effort FROM observed_settings WHERE lineage=? AND epoch=?",
                (row["lineage"], row["epoch"]),
            ).fetchone()
            row["observed_settings"] = dict(observed) if observed is not None else {}
            if (row.get("spec") or {}).get("managed_workspace_write"):
                from .development import latest

                row["permission_request"] = latest(db, row["lineage"], row["epoch"])
                row["root_permission"] = terminal_settings.latest(
                    db, row["lineage"], row["epoch"], row["native_thread"], "permission"
                )
        if row and row["phase"] == "reserved" and (row["spec"] or {}).get("fork"):
            from . import forks

            proof = forks.receipt(db, row["lineage"], row["epoch"])
            if proof and proof["status"] == "confirmed" and proof["phase"] == "attempted":
                value = json.loads(proof["receipt"])
                row["pending_fork_thread"] = value.get("thread")
        from .launch import open_history

        return row, open_history(db, alias) if history else None


def _ledger(deployment, alias):
    return _opener_ledger(deployment, alias, history=False)[0]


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
        if row.get("lineage") and row["phase"] == "active":
            from . import refresh

            with store.connect(deployment.directory, deployment.id, readonly=True) as db:
                refresh.guard_reconnect(db, row)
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
        self.env = dict(os.environ)

    def _query(self, *args, english=False):
        try:
            return subprocess.run(
                [*self.prefix, *args],
                capture_output=True,
                text=True,
                timeout=_TIMEOUT,
                env={**self.env, "LC_ALL": "C"} if english else self.env,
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
        # The dedicated server can outlive the caller and retain older values.
        # Give the pane worker the current terminal locale and color preference.
        worker_env = ["/usr/bin/env"]
        if "HARNESS_CODEX_EXECUTABLE" not in self.env:
            worker_env.extend(("-u", "HARNESS_CODEX_EXECUTABLE"))
        for name in _TERMINAL_ENV:
            if name not in self.env:
                worker_env.extend(("-u", name))
        worker_env.extend(f"{name}={self.env[name]}" for name in _TERMINAL_ENV if name in self.env)
        if "HARNESS_CODEX_EXECUTABLE" in self.env:
            worker_env.append("HARNESS_CODEX_EXECUTABLE=" + self.env["HARNESS_CODEX_EXECUTABLE"])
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
            *worker_env,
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
        target = "=" + session
        result = self._query("list-panes", "-s", "-t", target, "-F", _PANE_FORMAT, english=True)
        if result.returncode == 0:
            return _pane(result.stdout)
        if result.returncode == 1 and not result.stdout:
            error = result.stderr.rstrip("\r\n")
            absent = {f"can't find session: {session}", f"can't find session: {target}"}
            if (
                error in absent
                or error == "no sessions"
                or error.startswith("no server running on ")
            ):
                return None
            if error in {f"can't find window: {session}", f"can't find window: {target}"}:
                # A live server can report a missing window for an absent session.
                exact = self._query("has-session", "-t", target, english=True)
                if (
                    exact.returncode == 1
                    and not exact.stdout
                    and exact.stderr.rstrip("\r\n") in absent
                ):
                    return None
        raise store.UnresolvedEffect("tmux could not verify the recorded seat terminal.")

    def attached(self, pane):
        result = self._query("display-message", "-p", "-t", pane["pane_id"], "#{session_attached}")
        count = result.stdout.strip()
        if result.returncode or not re.fullmatch(r"[0-9]+", count):
            raise store.UnresolvedEffect("tmux could not verify if the seat already has a client.")
        return int(count) > 0

    @staticmethod
    def _same_pane(pane):
        condition = "1"
        for name, field in zip(
            ("pid", "session_id", "pane_id", "pane_pid", "pane_tty", "pane_dead"),
            ("server_pid", "session_id", "pane_id", "pid", "tty", "dead"),
            strict=True,
        ):
            condition = "#{&&:" + condition + ",#{==:#{" + name + "}," + pane[field] + "}}"
        return condition

    def title(self, pane, role):
        from .host import terminal_role

        role = terminal_role(role)
        target = pane["pane_id"]
        # tmux evaluates the complete pane identity and changes only its session.
        commands = (
            f"set-option -t {target} set-titles-string {role} ; "
            f"set-option -t {target} set-titles on ; "
            f"display-message -p -t {target} '#{{set-titles}}|#{{set-titles-string}}'"
        )
        result = self._query("if-shell", "-F", "-t", target, self._same_pane(pane), commands)
        if result.returncode or result.stdout.strip() not in {f"on|{role}", f"1|{role}"}:
            raise store.UnresolvedEffect("The original tmux terminal title could not be verified.")

    def attach(self, pane, session, *, unattached=False):
        condition = self._same_pane(pane)
        if unattached:
            condition = "#{&&:" + condition + ",#{==:#{session_attached},0}}"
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


def _prior(deployment, directory, ticket, row, tmux, requested):
    proof, held = _worker_proof(directory, ticket)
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
                if ticket.get("provider", "codex") == "codex" and requested.get("managed"):
                    requested = {key: value for key, value in requested.items() if key != "managed"}
                if requested and requested != ticket["options"]:
                    raise store.StateConflict("Use the original seat settings when reattaching.")
                return tmux, actual
            if (
                (saved is None or saved == actual)
                and _verified_pane(actual, proof, held)
                and not proof.get("writer")
                and not proof.get("finished")
                and ticket.get("provider", "codex") == "codex"
            ):
                raise store.StateConflict(
                    f"Admission pending in the original seat pane {actual['pane_id']} "
                    f"(worker {proof['pid']}, session {ticket['session']}). Continue in that terminal or run harness open {ticket['alias']} --pending in its checkout if detached."
                )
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


def pending(repo, alias, *, dry_run, shortcut=None):
    """Return only to the same pre-admission pane. Never start another worker."""
    from .launch import LaunchUnavailable

    repo = for_seat(repo, alias)
    dep = deployment_for(repo)
    if dep is None or not (directory := _paths(dep, alias, create=False)):
        raise store.StateConflict("No pending terminal for this seat.")
    tmux = _Tmux(dep)
    with _operation(directory / "operation.lock"):
        ticket = _read(directory / "current.json")
        if (
            not ticket
            or ticket["kind"] != "tmux"
            or ticket["worktree"] != str(repo.worktree)
            or ticket.get("provider", "codex") != "codex"
        ):
            raise store.StateConflict("Inspect the original operator terminal.")
        _check_ticket(ticket, dep, alias)
        proof, held = _worker_proof(directory, ticket)
        pane = tmux.find(ticket["session"])
        if (
            not _verified_pane(pane, proof, held)
            or pane != ticket.get("pane")
            or proof.get("writer")
            or proof.get("finished")
            or tmux.attached(pane)
        ):
            raise store.StateConflict(
                "No verified detached opening. Inspect the original terminal or use the normal opener."
            )
        row = _ledger(dep, alias)
        if ticket["action"] == "resume" and _generation(row) != ticket["generation"]:
            raise store.StateConflict("Original resume changed.")
        if ticket["action"] == "launch" and row and row["phase"] != "reserved":
            raise store.StateConflict("Inspect the original launch owner.")
        if shortcut:
            from .named import resolve

            if (
                not ticket.get("shortcut")
                or ticket["shortcut"]["id"] != shortcut["id"]
                or resolve(shortcut["name"])[1] != shortcut
            ):
                raise store.StateConflict("The original opening has a different shortcut.")
        result = {
            "action": "pending",
            "alias": alias,
            "worker": proof["pid"],
            "generation": _generation(row),
            "dry_run": dry_run,
        }
    if not dry_run:
        if not os.isatty(0) or not os.isatty(1) or os.environ.get("TMUX"):
            raise LaunchUnavailable("Continue from an interactive terminal outside tmux.")
        tmux.attach(pane, ticket["session"], unattached=True)
    return {"result": result, "message": f"{alias} · original opening, admission pending."}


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


def _preview_launch(repo, alias, options, *, detached_only):
    from . import launch

    preview = launch.launch(repo, alias, dry_run=True, **{"managed": None, **options})
    if not preview["cli_available"]:
        raise launch.LaunchUnavailable(preview["launch_problem"] or "Managed Codex is unavailable.")
    provider = preview.get("resolved", {}).get("provider")
    if detached_only and provider in OPERATOR_ADAPTERS:
        raise launch.LaunchUnavailable(
            f"Open {provider.capitalize()} in an attached terminal. Reattachment is unverified."
        )
    return preview


def _ticket(deployment, repo, alias, directory, kind, options, row, pin, *, detached_only=False):
    action = _selection(deployment, row)
    provider = "codex"
    candidate = pin.get("candidate_build") if pin else None
    if action == "launch":
        if pin is None:
            preview = _preview_launch(repo, alias, options, detached_only=detached_only)
            provider = preview.get("resolved", {}).get("provider", "codex")
            if provider == "codex":
                candidate = preview.get("resolved", {}).get("provider_build")
            if provider in OPERATOR_ADAPTERS or preview.get("resolved", {}).get(
                "repository_access"
            ):
                from . import launch

                with store.connect(deployment.directory, deployment.id, readonly=True) as db:
                    history = launch.open_history(db, alias)
                pin = {
                    "configuration": launch.open_configuration(
                        deployment,
                        Path(preview["worktree"]),
                        preview["config_digest"],
                        preview["resolved"],
                        history,
                    ),
                    "target": launch.open_target(Path(preview["worktree"])),
                    "owner": _owner(row),
                }
        else:
            provider = pin["settings"].get("Provider", "codex")
        if provider == "codex":
            from .launch import require_project_trust

            require_project_trust(Path(pin["target"][0] if pin else preview["worktree"]))
    if provider == "codex" and options.get("managed"):
        options = {key: value for key, value in options.items() if key != "managed"}
    fallback = pin.get("fallback_build") if pin else None
    reason = pin.get("retained_reason") if pin else None
    if action == "resume" and not pin:
        from .launch import resume_hosts

        candidate, fallback, reason = resume_hosts(deployment, row)
    if action == "resume" and options:
        raise store.StateConflict(
            "Resume uses the saved generation settings. Open this seat without launch overrides."
        )
    token = secrets.token_hex(16)
    ticket = {
        "kind": kind,
        "provider": provider,
        **({"candidate_build": candidate} if candidate else {}),
        **({"fallback_build": fallback} if fallback else {}),
        **({"retained_reason": reason} if reason else {}),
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
    if pin is not None:
        if "shortcut" in pin:
            ticket["shortcut"] = pin["shortcut"]
        ticket.update(
            target=pin["target"], expected_config=pin["configuration"], owner=pin["owner"]
        )
        if action == "resume" and (row.get("spec") or {}).get("managed_workspace_write"):
            ticket["permission_pin"] = store.fingerprint(
                store.encoded(
                    [row.get("permission_request"), row["root_permission"]["revision"]]
                    if row.get("root_permission")
                    else row.get("permission_request")
                )
            )
    _write(directory / "current.json", ticket)
    return ticket


def _current(deployment, alias, directory, tmux, options, *, history=False):
    previous = _read(directory / "current.json") if directory else None
    row, watermark = _opener_ledger(deployment, alias, history=history)
    pane = None
    if previous is not None:
        _check_ticket(previous, deployment, alias)
        tmux, pane = _prior(deployment, directory, previous, row, tmux, options)
    return previous, row, watermark, tmux, pane


def _bound_target(repo, row):
    from .launch import open_target

    path = Path(row["worktree"])
    selected = discover(path)
    if selected.worktree != path or (selected.common_dir, selected.device, selected.inode) != (
        repo.common_dir,
        repo.device,
        repo.inode,
    ):
        raise store.StateConflict("The saved seat worktree no longer matches this deployment.")
    return open_target(path)


def _display_settings(spec, observed=None, *, db=None, seat=None):
    effective = {**spec, **(observed or {})}
    from . import hybrid

    graph = spec.get("graph_enrollment") or {}
    write = spec.get("managed_workspace_write")
    return {
        **({"Provider": spec["provider"]} if spec.get("provider") in OPERATOR_ADAPTERS else {}),
        "WAIT": hybrid.view(spec, db, seat)["summary"],
        "Role": spec.get("role") or "Unavailable",
        "Model": effective.get("model") or "Unavailable",
        "Effort": effective.get("effort") or "Unavailable",
        **({"Launch tier": spec["service_tier"]} if "service_tier" in spec else {}),
        "Workspace access": "operator-controlled"
        if spec.get("provider") in OPERATOR_ADAPTERS
        else "workspace-write"
        if write is True
        else "read-only"
        if write is False
        else "Unavailable",
        **(
            {
                "Family": spec["family"]["mode"],
                "Task ceiling": "workspace-write without network or Git grants",
                "Guarded return": "reviewer with conditional sibling"
                if spec["family"]["transfer"]
                else "reviewer only",
                "Task allowance": "one archive replacement"
                if spec["family"]["next_task"]
                else "declared slots only",
            }
            if spec.get("family")
            else {}
        ),
        "Graph enrollment": graph.get("mode") or "Unavailable",
        "Graph revision": graph.get("revision") or ("No applied plan" if graph else "Unavailable"),
    }


def _existing_access(settings, row, action, admitted, saved):
    """Report this action's root grant independently of the next fresh launch."""
    spec = row["spec"] or {}
    if spec.get("provider", "codex") != "codex":
        return
    request = row.get("permission_request") or {}
    selection = row.get("root_permission") or {}
    enrolled = spec.get("repository_access")
    if json.loads(row.get("policy") or "{}").get("development"):
        settings["Workspace access"] = "development"
    if action == "resume":
        # Mirror the receiving worker. A later saved default alone is not adoption.
        plan = request.get("repository_access", enrolled)
        narrowed = selection.get("mode") == "read-only"
        if request:
            settings["Workspace access"] = request["mode"]
    else:
        plan = admitted.get("repository_access")
        narrowed = selection.get("effective") == ":read-only"
        if (plan or enrolled or request.get("repository_access")) and (
            not host.admitted_build(row, admitted) or (enrolled and not plan)
        ):
            plan = None
            settings["Workspace access"] = "Unavailable"
            settings["Seat HTTPS hosts"] = "Unavailable"
    if plan:
        settings["Workspace access"] = plan["mode"]
        settings["Seat HTTPS hosts"] = ", ".join(plan["domains"]) or "none"
    if selection:
        settings["Root permission"] = f"{selection['requested']} ({selection['state']})"
    if narrowed:
        settings["Workspace access"] = "read-only"
        settings["Seat HTTPS hosts"] = "none"
    if saved.get("revision"):
        default = saved["default"] or {"mode": "inherited", "domains": []}
        settings["Saved launch default"] = (
            f"{default['mode']} · seat HTTPS hosts {', '.join(default['domains']) or 'none'}"
            f" · revision {saved['revision']}"
        )


def _decision(
    repo,
    deployment,
    alias,
    directory,
    current,
    options,
    *,
    operator_preview=False,
    detached_only=False,
):
    from . import launch

    previous, row, history, tmux, pane = current
    if pane is not None and tmux.attached(pane):
        raise store.StateConflict("The original seat terminal is already attached.")
    window = _read(directory / "window.json") if directory else None
    if pane is not None and window and window.get("ticket") == previous["token"]:
        if window.get("phase") != "finished":
            raise store.UnresolvedEffect(
                "The previous Terminal window is unconfirmed. Use the original terminal or harness open."
            )
    action = "reattach" if pane is not None else _selection(deployment, row)
    if action != "launch" and options:
        raise store.StateConflict("Workspace access can only be chosen for a fresh launch.")
    configuration = None
    provider_evidence = {}
    candidate = None
    running = None
    reason = None
    fallback = None
    if action == "launch":
        preview = _preview_launch(repo, alias, options, detached_only=detached_only)
        if (
            preview["resolved"].get("provider") in OPERATOR_ADAPTERS
            and not operator_preview
            and not options.get("operator_access")
        ):
            raise launch.LaunchUnavailable(
                f"Review operator-controlled {preview['resolved']['provider'].capitalize()} access for this seat."
            )
        if preview["deployment"] != deployment.id:
            raise store.StateConflict("The configured seat deployment changed.")
        configuration = launch.open_configuration(
            deployment,
            Path(preview["worktree"]),
            preview["config_digest"],
            preview["resolved"],
            history,
        )
        target = configuration["target"]
        spec = preview["resolved"]
        if spec.get("provider") in OPERATOR_ADAPTERS:
            provider_evidence = {
                key: spec[key]
                for key in (
                    "provider",
                    "provider_source",
                    "provider_build",
                    "topology",
                    "operations",
                )
            }
        if spec.get("provider", "codex") == "codex":
            candidate = spec.get("provider_build")
        settings = _display_settings(spec)
        if preview["resolved"].get("managed_development"):
            settings["Workspace access"] = (spec.get("repository_access") or {}).get(
                "mode", "development"
            )
        if access_plan := spec.get("repository_access"):
            hosts = access_plan["domains"]
            settings["Seat HTTPS hosts"] = ", ".join(hosts) or "none"
    else:
        admitted, saved = {}, {}
        spec = row["spec"] or {}
        with store.connect(deployment.directory, deployment.id, readonly=True) as db:
            settings = _display_settings(spec, row["observed_settings"], db=db, seat=row)
            if spec.get("provider", "codex") == "codex":
                from .repository_access import selected

                saved = selected(db, repo.worktree, alias)
                if action == "reattach":
                    admitted = store.writer_admission(db, row["lineage"], row["epoch"])
                    running = host.admitted_build(row, admitted)
        if action == "resume":
            candidate, fallback, reason = launch.resume_hosts(deployment, row)
        target = _bound_target(repo, row)
        _existing_access(settings, row, action, admitted, saved)
    from . import domains

    domain_revision = 0
    if candidate:
        with store.connect(deployment.directory, deployment.id, readonly=True) as db:
            domain_revision = domains.desired(db)["revision"]
    return {
        **({"domain_revision": domain_revision} if domain_revision else {}),
        "deployment": deployment.id,
        "config_worktree": launch.open_target(repo.worktree),
        "alias": alias,
        "action": action,
        "target": target,
        "generation": _generation(row),
        "history": history,
        "owner": _owner(row),
        "ticket": previous["token"] if previous else None,
        "pane": pane,
        "window": window.get("id") if window else None,
        "configuration": configuration,
        **({"provider_evidence": provider_evidence} if provider_evidence else {}),
        **({"candidate_build": candidate} if candidate else {}),
        **({"fallback_build": fallback} if fallback else {}),
        **({"retained_reason": reason} if reason else {}),
        **({"running_build": running} if running else {}),
        "settings": settings,
        "options": options,
    }


def _owner(row):
    if row is None:
        return None
    return store.fingerprint(
        store.encoded(
            [
                _generation(row),
                row["phase"],
                row["launch_state"],
                row["endpoint"],
                row.get("pending_fork_thread"),
                row["config_digest"],
                row["role_revision"],
                row.get("observed_settings"),
            ]
            + ([row["permission_request"]] if row.get("permission_request") else [])
            + ([row["root_permission"]["revision"]] if row.get("root_permission") else [])
        )
    )


def _reserve_window(directory, ticket, pane, pin):
    window = {
        "id": secrets.token_hex(16),
        "ticket": ticket["token"],
        "pane": pane,
        "action": pin["action"],
        "target": pin["target"],
        "owner": pin["owner"],
        "phase": "queued",
    }
    _write(directory / "window.json", window)
    return window["id"]


def _window_path(directory, request):
    if not _TOKEN.fullmatch(request):
        raise store.StateConflict("The Terminal window request is invalid.")
    return directory / f"window-{request}.command"


def _attach_window(repo, deployment, alias, directory, request):
    from .launch import LaunchUnavailable

    if not os.isatty(0) or not os.isatty(1):
        raise LaunchUnavailable("The requested Terminal window has no interactive TTY.")
    script = _window_path(directory, request)
    tmux = _Tmux(deployment)
    with _operation(directory / "operation.lock", wait=True):
        window = _read(directory / "window.json")
        ticket = _read(directory / "current.json")
        if (
            not window
            or not ticket
            or window.get("id") != request
            or window.get("phase") != "queued"
            or window.get("ticket") != ticket.get("token")
        ):
            raise store.StateConflict("This Terminal window request is stale or already used.")
        _check_ticket(ticket, deployment, alias)
        proof, held = _worker_proof(directory, ticket)
        pane = tmux.find(ticket["session"])
        if (
            pane != window.get("pane")
            or pane != ticket.get("pane")
            or not _verified_pane(pane, proof, held)
        ):
            raise store.UnresolvedEffect(
                "The Terminal window could not verify its original tmux pane."
            )
        row = _ledger(deployment, alias)
        # A newly opened pane may be waiting for the operator to enter its first
        # prompt. Its exact private worker can be attached before writer adoption.
        action = window.get("action")
        if action == "reattach":
            bound = _matches_writer(deployment, row, proof) and _owner(row) == window.get("owner")
        elif action == ticket["action"] and window.get("target") == ticket.get("target"):
            if proof.get("writer"):
                bound = _matches_writer(deployment, row, proof)
            else:
                bound = action == "launch" or _generation(row) == ticket["generation"]
        else:
            bound = False
        if not bound or (
            row and row["phase"] == "active" and _bound_target(repo, row) != window["target"]
        ):
            raise store.StateConflict("The confirmed Terminal writer or worktree changed.")
        _write(directory / "window.json", {**window, "phase": "attaching"})
        script.unlink(missing_ok=True)
    tmux.attach(pane, ticket["session"], unattached=True)
    with _operation(directory / "operation.lock", wait=True):
        current = _read(directory / "window.json")
        if current and current.get("id") == request:
            _write(directory / "window.json", {**current, "phase": "finished"})


def describe_terminal(repo, alias, *, options=None, operator_preview=False, detached_only=False):
    """Inspect a registered seat without creating an opener or launch receipt."""
    from .launch import LaunchUnavailable

    repo = for_seat(repo, alias)
    deployment = deployment_for(repo)
    if deployment is None:
        raise LaunchUnavailable("Run harness init in this deployment before opening a seat.")
    directory = _paths(deployment, alias, create=False)
    if directory and _locked(directory / "operation.lock"):
        raise store.StateConflict("Another opener already owns this seat operation.")
    current = _current(
        deployment,
        alias,
        directory,
        None if operator_preview else _Tmux(deployment),
        {},
        history=True,
    )
    return _decision(
        repo,
        deployment,
        alias,
        directory,
        current,
        dict(options or {}),
        operator_preview=operator_preview,
        detached_only=detached_only,
    )


def open_terminal(
    repo,
    alias,
    *,
    foreground=False,
    detach=False,
    options=None,
    expected=None,
    show=None,
    named=None,
):
    """Open an interactive operator endpoint using the current deployment ledger."""
    from .launch import LaunchUnavailable

    if foreground and detach:
        raise ValueError("Choose either current-terminal or detached mode.")
    if (expected is None) != (show is None) or (expected is not None and (not detach or options)):
        raise ValueError("A dashboard terminal needs a confirmed detached open without overrides.")
    if not detach and (not os.isatty(0) or not os.isatty(1)):
        raise LaunchUnavailable(
            "Opening an interactive terminal requires a TTY. Use --detach to leave it open."
        )
    if not (foreground or detach) and os.environ.get("TMUX"):
        raise LaunchUnavailable("Attach from outside tmux, or use --detach here.")
    repo = for_seat(repo, alias)
    deployment = deployment_for(repo)
    if deployment is None:
        raise LaunchUnavailable("Run harness init in this deployment before opening a seat.")
    if named:
        expected = named[1]
    if expected is not None and (
        deployment.id != expected.get("deployment") or alias != expected.get("alias")
    ):
        raise store.StateConflict("The confirmed deployment or seat changed.")
    tmux = None if foreground else _Tmux(deployment)
    directory = _paths(deployment, alias)
    options = expected["options"] if expected is not None else dict(options or {})
    ticket, window = None, None
    with _operation(directory / "operation.lock"):
        current = _current(
            deployment,
            alias,
            directory,
            tmux,
            options if expected is None else {},
            history=expected is not None,
        )
        previous, row, _, tmux, pane = current
        # Only this preflight is known to precede ticket creation and native effects.
        try:
            if named or (expected and "shortcut" in expected):
                from .named import guard

                guard(repo, alias, named[0] if named else expected["shortcut"], expected)
            if expected is not None and {
                k: v for k, v in expected.items() if k != "shortcut"
            } != _decision(
                repo,
                deployment,
                alias,
                directory,
                current,
                options,
                operator_preview=bool(named),
                detached_only=detach and show is None,
            ):
                raise store.StateConflict(
                    "The confirmed terminal action changed. Review the seat again."
                )
        except config.ConfigError as error:
            raise store.StateConflict(
                f"Terminal settings changed. Review the original worktree again. {error}"
            ) from error
        if pane is None:
            ticket = _ticket(
                deployment,
                repo,
                alias,
                directory,
                "foreground" if foreground else "tmux",
                options,
                row,
                {**expected, "shortcut": named[0]} if named else expected,
                detached_only=detach and show is None,
            )
            if not foreground:
                pane = tmux.create(repo, alias, ticket)
                _write(directory / "current.json", {**ticket, "pane": pane})
                _wait_boot(directory, ticket, pane)
                if tmux.find(ticket["session"]) != pane:
                    raise store.UnresolvedEffect(
                        "The new seat pane changed before it could be opened."
                    )
        elif previous.get("pane") is None:
            _write(directory / "current.json", {**previous, "pane": pane})
        if pane is not None and row and (ticket is None or ticket["action"] == "resume"):
            role = (row.get("spec") or {}).get("role")
            if role is not None:
                tmux.title(pane, role)
        if show is not None:
            window = _reserve_window(directory, ticket or previous, pane, expected)
    if foreground:
        if ticket is None:
            raise store.StateConflict(
                "This seat already has a verified tmux terminal. Open that terminal without --foreground."
            )
        return _run_worker(repo, deployment, alias, directory, ticket["token"])
    disposition = ticket["action"] if ticket else "reattach"
    if show is not None:
        show(repo, alias, directory, window)
    if not detach:
        tmux.attach(pane, (ticket or previous)["session"])
    if show is not None:
        return {
            "alias": alias,
            "terminal": {"mode": "tmux", "disposition": disposition, "window": "requested"},
            "message": f"Requested a Terminal window for {alias}.",
        }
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
        if ticket.get("shortcut"):
            from .named import guard

            guard(repo, alias, ticket["shortcut"], ticket)
        proof = {"token": token, "pid": str(os.getpid()), "tty": os.ttyname(0)}
        _write(receipt, proof)

        def on_writer(binding):
            proof["writer"] = binding
            _write(receipt, proof)
            if ticket.get("shortcut"):
                from .named import adopted

                adopted(repo, ticket["shortcut"], binding)
            if ticket["kind"] == "foreground":
                return None
            try:
                tmux = _Tmux(deployment)
                pane = tmux.find(ticket["session"])
                current = _ledger(deployment, alias)
                if _verified_pane(pane, proof, True) and _matches_writer(
                    deployment, current, proof
                ):
                    tmux.title(pane, current["spec"]["role"])
                    return "verified"
            except (OSError, RuntimeError, ValueError):
                pass
            return "unverified"

        try:
            if ticket["action"] == "resume":
                target = ticket.get("target")
                if "owner" in ticket and _owner(row) != ticket["owner"]:
                    raise store.StateConflict(
                        "The confirmed managed settings changed before resume."
                    )
                return launch.resume_managed(
                    repo,
                    alias,
                    expected_generation=ticket["generation"],
                    **(
                        {"retained_reason": ticket["retained_reason"]}
                        if ticket.get("retained_reason")
                        else {}
                    ),
                    **(
                        {"expected_build": ticket["candidate_build"]}
                        if ticket.get("candidate_build")
                        else {}
                    ),
                    on_writer=on_writer,
                    **(
                        {"fallback_build": ticket["fallback_build"]}
                        if ticket.get("fallback_build")
                        else {}
                    ),
                    **(
                        {"permission_pin": ticket["permission_pin"]}
                        if "permission_pin" in ticket
                        else {}
                    ),
                    **({"expected_target": target} if target is not None else {}),
                )
            options = dict(ticket["options"])
            if ticket.get("candidate_build"):
                options["expected_build"] = ticket["candidate_build"]
            if (expected_config := ticket.get("expected_config")) is not None:
                options = {**options, "expected_config": expected_config}
            return launch.launch(
                repo,
                alias,
                dry_run=False,
                on_writer=on_writer,
                **{"managed": ticket.get("provider", "codex") == "codex", **options},
            )
        finally:
            # Preserve a consumed attempt even when no writer was adopted.
            _write(receipt, {**proof, "finished": True})


def _worker_main():
    from .launch import LaunchUnavailable

    try:
        window = sys.argv[1:2] == ["--attach-window"]
        alias, token = sys.argv[2:] if window else sys.argv[1:]
        repo = discover(Path.cwd())
        repo = for_seat(repo, alias)
        deployment = deployment_for(repo)
        if deployment is None:
            raise store.StateConflict("The terminal deployment is unavailable.")
        if window:
            directory = _paths(deployment, alias, create=False)
            if directory is None:
                raise store.StateConflict("The Terminal window has no recorded attempt.")
            _attach_window(repo, deployment, alias, directory, token)
        else:
            _run_worker(repo, deployment, alias, _paths(deployment, alias), token)
    except (ValueError, OSError, LaunchUnavailable, store.UnresolvedEffect) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_worker_main())
