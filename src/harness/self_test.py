"""Exercise the installed operator CLI in two isolated pseudo-terminals."""

import errno
import hashlib
import json
import os
import pty
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path


class SelfTestError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise SelfTestError(message)


def fixture_host():
    """The disposable codex executable delegates here; it never contacts a provider."""
    args = sys.argv[1:]
    if args == ["--version"]:
        print("codex-cli 0.0.0")
    elif args == ["--help"]:
        print("Usage: codex [OPTIONS] [PROMPT]\n--cd --model --config")
    elif args == ["debug", "models", "--bundled"]:
        print('{"models":[]}')
    else:
        packet = json.loads(args[-1].split("Startup packet follows.\n", 1)[1])
        alias = packet["seat"]
        status = json.loads(run_command(packet["seat_status_argv"], os.getcwd(), os.environ))
        seat = status["seat"]
        require(
            status["ok"]
            and seat["alias"] == alias
            and seat["worktree"] == os.getcwd()
            and seat["launch_state"] == "attempted"
            and seat["binding"] == "unverified"
            and status["wake_mode"] == "manual"
            and "roots" not in status,
            "Startup packet could not inspect its own reserved seat",
        )
        ready = {
            "seat": alias,
            "cwd": os.getcwd(),
            "pid": os.getpid(),
            "tty": os.ttyname(0),
            "interactive": all(os.isatty(fd) for fd in range(3)),
            "role": packet["root_role"],
        }
        print("HARNESS_READY " + json.dumps(ready), flush=True)
        line = sys.stdin.readline().rstrip("\n")
        print("HARNESS_REPLY " + json.dumps([alias, line]), flush=True)


def run_command(argv, cwd, env, expected=0):
    try:
        result = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except subprocess.TimeoutExpired:
        raise SelfTestError(f"Timed out running {Path(argv[0]).name} {argv[1]}") from None
    if result.returncode != expected:
        raise SelfTestError(
            f"{Path(argv[0]).name} {argv[1]} exited {result.returncode}, expected {expected}"
        )
    return result.stdout


@contextmanager
def terminal(argv, cwd, env):
    pid, fd = pty.fork()
    if pid == 0:
        try:
            os.chdir(cwd)
            os.execve(argv[0], argv, env)
        finally:
            os._exit(127)
    try:
        yield pid, fd
    finally:
        os.close(fd)
        # The PID belongs to this child until it is reaped. Never signal a reaped PID.
        try:
            waited, _ = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass
        else:
            if not waited:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)


def response(fd, prefix, *, role=None):
    # On launch the terminal title and the fixture's READY record share one line.
    frame = prefix if role is None else f"\x1b]0;{role}\x07".encode("ascii") + prefix
    deadline = time.monotonic() + 20
    pending = bytearray()
    remaining = 65536
    while time.monotonic() < deadline and remaining:
        if not select.select([fd], [], [], max(0, deadline - time.monotonic()))[0]:
            break
        try:
            data = os.read(fd, min(4096, remaining))
        except OSError as error:
            if error.errno != errno.EIO:
                raise
            break
        if not data:
            break
        remaining -= len(data)
        pending.extend(data)
        if b"\n" in data:
            *lines, pending = pending.split(b"\n")
            for line in lines:
                if line.startswith(frame):
                    return json.loads(line[len(frame) :])
    raise SelfTestError(f"Fixture terminal did not return {prefix.decode().strip()}")


def wait_for_exit(pid):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        child, status = os.waitpid(pid, os.WNOHANG)
        if child:
            require(
                os.waitstatus_to_exitcode(status) == 0, "Fixture terminal exited unsuccessfully"
            )
            return
        time.sleep(0.02)
    raise SelfTestError("Fixture terminal did not exit")


def exercise(base, cli, git):
    tools, home, project, linked = (base / name for name in ("bin", "home", "project", "review"))
    tools.mkdir()
    home.mkdir()
    host = tools / "codex"
    host.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -I {shlex.quote(str(Path(__file__).resolve()))} "$@"\n'
    )
    host.chmod(0o700)
    (tools / "git").symlink_to(git)
    env = {
        "HOME": str(home),
        "XDG_STATE_HOME": str(base / "state"),
        "CODEX_HOME": str(home / ".codex"),
        "PATH": os.pathsep.join([str(tools), os.defpath]),
        "LANG": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        # An installed --user console script also needs its package under the disposable HOME.
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    run_command([git, "init", "-q", "-b", "main", "--object-format=sha256", project], base, env)
    run_command(
        [
            git,
            "-c",
            "user.name=Harness Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--allow-empty",
            "-qm",
            "fixture",
        ],
        project,
        env,
    )
    run_command([git, "worktree", "add", "-q", "-b", "review", linked], project, env)

    def command(*args, expected=0):
        data = json.loads(run_command([cli, *args, "--json"], project, env, expected))
        require(
            data.get("schema") == 1 and data.get("ok") is (expected == 0), "Invalid CLI response"
        )
        return data

    command("init", "--dry-run")
    require(
        not (project / ".harness").exists() and not (base / "state").exists(), "Preview wrote state"
    )
    deployment = command("init")["deployment"]
    command("root", "set", "review", "--worktree", "../review")
    with ExitStack() as stack:
        terminals = {}
        ttys = set()
        for seat, role, worktree in (
            ("engine", "engineer", project),
            ("review", "integrator", linked),
        ):
            preview = command("launch", seat, "--dry-run")
            require(
                preview["deployment"] == deployment and preview["worktree"] == str(worktree),
                "Incorrect deployment or target worktree",
            )
            pid, fd = stack.enter_context(terminal([cli, "launch", seat], project, env))
            ready = response(fd, b"HARNESS_READY ", role=role)
            require(
                (ready["seat"], ready["role"], ready["cwd"], ready["pid"], ready["interactive"])
                == (seat, role, str(worktree), pid, True),
                "Incorrect terminal launch",
            )
            ttys.add(ready["tty"])
            terminals[seat] = (pid, fd)
        require(len(ttys) == 2, "The two seats shared a terminal")
        before = command("status")
        for seat in terminals:
            require(
                before["roots"][seat]["launch_state"] == "attempted", "Missing seat reservation"
            )
            packet = command("child", "instructions", "--seat", seat, "--slot", "reviewer")
            require(
                hashlib.sha256(packet["instructions"].encode()).hexdigest() == packet["sha256"],
                "Pinned instructions failed verification",
            )
        require(
            command("launch", "engine", expected=3)["category"] == "conflict",
            "Expected occupied seat",
        )
        require(
            command("inbox", "claim", "fixture", expected=4)["category"] == "unavailable",
            "Expected unauthenticated claim refusal",
        )
        require(command("status") == before, "A refused operation changed the deployment")
        for seat, (pid, fd) in terminals.items():
            token = "input-for-" + seat
            os.write(fd, token.encode() + b"\n")
            require(
                response(fd, b"HARNESS_REPLY ") == [seat, token], "Terminal input crossed seats"
            )
            wait_for_exit(pid)
    return {
        "terminal_host": "fixture",
        "seats": sorted(terminals),
        "distinct_terminals": len(ttys),
        "linked_worktree": True,
        "pinned_instructions_verified": True,
        "duplicate_launch_exit": 3,
        "actor_claim_exit": 4,
        "state_preserved": True,
    }


def run():
    from importlib.metadata import PackageNotFoundError, distribution

    git = shutil.which("git")
    require(git, "The self-test requires Git on PATH")
    try:
        dist = distribution("headless-harness")
    except PackageNotFoundError:
        raise SelfTestError("Install the Harness wheel to run the console self-test") from None
    scripts = [
        Path(dist.locate_file(item)).resolve()
        for item in dist.files or ()
        if item.name == "harness" and item.parent.name == "bin"
    ]
    require(
        len(scripts) == 1 and os.access(scripts[0], os.X_OK),
        "Install the Harness wheel to run the console self-test",
    )
    with tempfile.TemporaryDirectory(prefix="harness-self-test-") as directory:
        return exercise(Path(directory).resolve(), str(scripts[0]), str(Path(git).absolute()))


if __name__ == "__main__":
    fixture_host()
