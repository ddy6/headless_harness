"""Create a disposable topology and inspect a new app-server connection."""

import argparse
import hashlib
import json
import os
import platform
import subprocess
import tempfile
from pathlib import Path


def output(*argv: str | Path, cwd: Path | None = None) -> str:
    return subprocess.check_output(argv, cwd=cwd, text=True, timeout=20).strip()


def prepare(directory: Path, object_format: str) -> dict:
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    engine, review = directory / "engine", directory / "review"
    output("git", "init", "-q", "-b", "engine", f"--object-format={object_format}", engine)
    (engine / "README.md").write_text("# Disposable terminal fixture\n", encoding="utf-8")
    output("git", "add", "README.md", cwd=engine)
    output(
        "git",
        "-c",
        "user.name=Harness Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-qm",
        "Seed disposable terminal fixture",
        cwd=engine,
    )
    output("git", "worktree", "add", "-q", "-b", "review", review, cwd=engine)
    common_dirs = {
        output("git", "rev-parse", "--path-format=absolute", "--git-common-dir", cwd=seat)
        for seat in [engine, review]
    }
    if len(common_dirs) != 1:
        raise ValueError("The fixture worktrees do not share a common directory")
    schema = directory / "schema"
    schema.mkdir()
    output("codex", "app-server", "generate-json-schema", "--out", schema)
    files = sorted(schema.rglob("*.json"))
    if not files:
        raise ValueError("Codex generated no JSON schemas")
    digest = hashlib.sha256()
    for path in files:
        digest.update(
            path.relative_to(schema).as_posix().encode() + b"\0" + path.read_bytes() + b"\0"
        )
    return {
        "os": platform.platform(),
        "arch": platform.machine(),
        "cli": output("codex", "--version"),
        "schema_sha256": digest.hexdigest(),
        "schema_files": len(files),
        "git": output("git", "--version"),
        "fixture_commit": output("git", "rev-parse", "HEAD", cwd=engine),
        "object_format": output("git", "rev-parse", "--show-object-format", cwd=engine),
        "linked_worktrees": True,
        "candidate": "two independent interactive codex TUIs",
        "endpoint": "unbound",
        "effective_native_profile": "unverified",
    }


def handshake(directory: Path) -> dict:
    """Initialize a new stdio server. Never select an existing thread."""
    import selectors
    import time

    request = {
        "id": 1,
        "method": "initialize",
        "params": {
            "clientInfo": {"name": "harness-compatibility", "version": "0"},
            "capabilities": {},
        },
    }
    with (
        tempfile.TemporaryFile() as log,
        subprocess.Popen(
            ["codex", "app-server", "--listen", "stdio://"],
            cwd=directory,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=log,
            bufsize=0,
        ) as proc,
    ):
        assert proc.stdin and proc.stdout
        try:
            proc.stdin.write(json.dumps(request).encode() + b"\n")
            deadline = time.monotonic() + 5
            buffer = b""
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while time.monotonic() < deadline and selector.select(
                    max(0, deadline - time.monotonic())
                ):
                    data = os.read(proc.stdout.fileno(), 65536)
                    if not data:
                        break
                    buffer += data
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        response = json.loads(line)
                        if response.get("id") == 1:
                            if "result" in response:
                                return {
                                    "outcome": "initialized",
                                    "result_keys": sorted(response["result"]),
                                }
                            return {
                                "outcome": "protocol_error",
                                "code": response.get("error", {}).get("code"),
                            }
            log.seek(0)
            state_denied = b"failed to initialize sqlite state runtime" in log.read()
            return {"outcome": "state_unavailable" if state_denied else "no_initialize_receipt"}
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("prepare", help="create two linked worktrees in a new directory")
    create.add_argument("directory", type=Path)
    create.add_argument("--object-format", choices=["sha1", "sha256"], default="sha256")
    probe = commands.add_parser("handshake", help="probe the stdio transport in a prepared fixture")
    probe.add_argument("directory", type=Path)
    args = parser.parse_args()
    directory = args.directory.resolve()
    if args.command == "prepare":
        result = prepare(directory, args.object_format)
        (directory / "topology.json").write_text(
            json.dumps(result, indent=2) + "\n", encoding="utf-8"
        )
    else:
        if not (directory / "topology.json").is_file():
            parser.error("a prepared fixture directory is required")
        result = handshake(directory / "engine")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
