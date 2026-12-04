import errno
import fcntl
import json
import os
import pty
import select
import signal
import struct
import termios
from contextlib import contextmanager
from sys import executable
from time import monotonic, sleep

import pytest

from harness.config import compile_config, preset_files
from harness.host import launch_argv


@pytest.fixture
def interactive_command(tmp_path):
    terminal = tmp_path / "fixture codex"
    terminal.write_text(
        f"#!{executable}\n"
        "import json, os, signal, sys, termios\n"
        "def resize(signum, frame):\n"
        "    size = os.get_terminal_size(0)\n"
        "    print('SIZE', size.columns, size.lines, flush=True)\n"
        "def interrupt(signum, frame):\n"
        "    print('INTERRUPTED', flush=True)\n"
        "    sys.exit(130)\n"
        "signal.signal(signal.SIGWINCH, resize)\n"
        "signal.signal(signal.SIGINT, interrupt)\n"
        "state = termios.tcgetattr(0)\n"
        "state[3] = (state[3] | termios.ISIG) & ~termios.ECHO\n"
        "state[6][termios.VINTR] = b'\\x03'\n"
        "termios.tcsetattr(0, termios.TCSANOW, state)\n"
        "print('READY', json.dumps({'cwd': os.getcwd(), 'argv': sys.argv[1:],\n"
        "                           'tty': [os.isatty(fd) for fd in range(3)]}), flush=True)\n"
        "sys.stdin.readline()\n"
        "sys.exit(23)\n",
        encoding="utf-8",
    )
    terminal.chmod(0o700)
    worktree = tmp_path / "worktree ; space"
    worktree.mkdir()
    compiled = compile_config(preset_files("small-team"))
    paths = {
        role: tmp_path / f"{revision}.md" for role, revision in compiled["role_revisions"].items()
    }
    argv = launch_argv(str(terminal), worktree, compiled["roots"]["engine"], paths, alias="engine")
    return worktree, argv


@contextmanager
def terminal_exec(worktree, argv):
    pid, master = pty.fork()
    if pid == 0:
        try:
            os.chdir(worktree)
            os.execv(argv[0], argv)
        finally:
            os._exit(127)
    try:
        yield pid, master
    finally:
        os.close(master)
        try:
            waited, _ = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass
        else:
            if not waited:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)


def matching_line(master, prefix):
    deadline = monotonic() + 5
    output = bytearray()
    while monotonic() < deadline:
        if not select.select([master], [], [], max(0, deadline - monotonic()))[0]:
            break
        try:
            data = os.read(master, 8192)
        except OSError as error:
            if error.errno != errno.EIO:
                raise
            break
        if not data:
            break
        output.extend(data)
        for line in output.splitlines(keepends=True):
            if line.startswith(prefix) and line.endswith(b"\n"):
                return line.strip()
    pytest.fail(f"fixture terminal did not report {prefix!r}")


def exit_code(pid):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        waited, status = os.waitpid(pid, os.WNOHANG)
        if waited:
            return os.waitstatus_to_exitcode(status)
        sleep(0.01)
    pytest.fail("fixture terminal did not exit")


def test_direct_exec_preserves_worktree_argv_terminal_and_exit(interactive_command):
    worktree, argv = interactive_command
    with terminal_exec(worktree, argv) as (pid, master):
        record = json.loads(matching_line(master, b"READY ").removeprefix(b"READY "))
        assert record == {"cwd": str(worktree), "argv": argv[1:], "tty": [True, True, True]}
        os.write(master, b"finish\n")
        assert exit_code(pid) == 23


def test_direct_exec_receives_terminal_resize_and_control_c(interactive_command):
    worktree, argv = interactive_command
    with terminal_exec(worktree, argv) as (pid, master):
        matching_line(master, b"READY ")
        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 41, 99, 0, 0))
        assert matching_line(master, b"SIZE ") == b"SIZE 99 41"
        os.write(master, b"\x03")
        assert matching_line(master, b"INTERRUPTED") == b"INTERRUPTED"
        assert exit_code(pid) == 130
