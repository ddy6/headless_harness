"""Launch a disposable interactive seat or inspect its advisory reservation."""

import argparse
import fcntl
import json
import os
import shutil
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    parser.add_argument("seat", choices=("engine", "review"))
    parser.add_argument("--check-occupied", action="store_true")
    args = parser.parse_args()
    fixture = args.fixture.resolve()
    worktree = fixture / args.seat
    if not (fixture / "topology.json").is_file() or not (worktree / ".git").exists():
        parser.error("use a worktree created by host_probe.py prepare")
    if not args.check_occupied and not (sys.stdin.isatty() and sys.stdout.isatty()):
        parser.error("the operator must be able to observe the interactive terminal")
    with (fixture / f"{args.seat}.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"{args.seat}: occupied")
            return 0 if args.check_occupied else 3
        if args.check_occupied:
            print(f"{args.seat}: free")
            return 1
        codex = shutil.which("codex")
        if not codex:
            parser.error("codex executable is required")
        receipt = {"phase": "pre-exec", "seat": args.seat, "pid": os.getpid(), "tty": os.ttyname(0)}
        (fixture / f"{args.seat}-launch.json").write_text(json.dumps(receipt) + "\n")
        prompt = (
            f"For this startup turn in the disposable Harness S00-B {args.seat} terminal: "
            "Use one direct native clean-context child spawn with model gpt-6-luna and effort medium. "
            "Give the child only this assignment: report READY to its own parent and end its turn. "
            "Use the actual native result and wait for the child's acknowledgment. "
            "Then display this seat name, the child READY or exact failure, and end your turn. "
            "Keep this terminal open for the operator. Restrict work to this fixture. "
            "Do not contact other threads, start any jobs or timers, or change files or settings."
        )
        os.set_inheritable(lock.fileno(), True)
        os.chdir(worktree)
        os.execv(
            codex,
            [
                codex,
                "--cd",
                str(worktree),
                "--sandbox",
                "workspace-write",
                "--ask-for-approval",
                "on-request",
                "--no-alt-screen",
                prompt,
            ],
        )
    return 1


if __name__ == "__main__":
    sys.exit(main())
