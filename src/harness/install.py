"""Plan and apply portable team files in a trusted Git worktree."""

import difflib
import fcntl
import hashlib
import json
import os
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from .config import compile_config, preset_files

LOCK = "lock.json"


class InstallConflict(ValueError):
    def __init__(self, message: str, files: list[dict] | None = None):
        super().__init__(message)
        self.files = files or []


def worktree(path: Path) -> Path:
    command = subprocess.run(
        ["git", "-C", path, "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if command.returncode:
        raise ValueError("Run Harness inside a Git worktree.")
    return Path(command.stdout.rstrip("\n")).resolve(strict=True)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def managed_path(directory: Path, name: str) -> Path:
    path = PurePosixPath(name)
    if not path.parts or path.is_absolute() or ".." in path.parts or str(path) != name:
        raise InstallConflict("The managed file list contains an invalid relative path.")
    dest = directory
    for component in path.parts:
        if dest.is_symlink() or (dest.exists() and not dest.is_dir()):
            raise InstallConflict(f"Managed path conflicts with a file or symlink: {name}")
        dest = dest / component
    if dest.is_symlink() or (dest.exists() and not dest.is_file()):
        raise InstallConflict(f"Managed destination is not a regular file: {name}")
    return dest


def read_text(path: Path) -> str | None:
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None
    except UnicodeDecodeError as err:
        raise InstallConflict(f"Managed file contains non-UTF-8 data: {path.name}") from err


def read_lock(directory: Path) -> dict:
    contents = read_text(managed_path(directory, LOCK))
    if contents is None:
        return {}
    try:
        lock = json.loads(contents)
        if (
            not isinstance(lock, dict)
            or lock.get("schema") != 1
            or not isinstance(lock["files"], dict)
            or not isinstance(lock["template"], str)
        ):
            raise ValueError
        for name, record in lock["files"].items():
            managed_path(directory, name)
            if (
                name == LOCK
                or not isinstance(record["text"], str)
                or digest(record["text"]) != record["sha256"]
            ):
                raise ValueError
        recorded = compile_config({name: record["text"] for name, record in lock["files"].items()})
        if (
            recorded["digest"] != lock["config_digest"]
            or recorded["role_revisions"] != lock["role_revisions"]
        ):
            raise ValueError
    except (KeyError, ValueError, TypeError) as err:
        raise InstallConflict(
            "The managed lock is invalid. Restore .harness/lock.json to review changes."
        ) from err
    return lock


def diff(before: str | None, after: str | None, name: str, side: str) -> str:
    lines = difflib.unified_diff(
        (before or "").splitlines(keepends=True),
        (after or "").splitlines(keepends=True),
        fromfile=f"base/{name}",
        tofile=f"{side}/{name}",
    )
    return "".join(
        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines
    )


def write_action(current: str | None, target: str | None) -> str:
    if current == target:
        return "unchanged"
    if current is None:
        return "create"
    return "remove" if target is None else "update"


def plan_files(
    directory: Path, desired: dict[str, str], lock_text: str, old_lock: dict
) -> list[dict]:
    changes = []
    previous = old_lock.get("files", {})
    for name in sorted(previous.keys() | desired.keys()):
        src = previous.get(name, {}).get("text")
        local = read_text(managed_path(directory, name))
        target = desired.get(name)
        action = write_action(local, target)
        if local != src and local != target:
            action = "conflict"
        row = {"path": name, "action": action}
        if action == "conflict":
            row.update(
                local_diff=diff(src, local, name, "local"),
                incoming_diff=diff(src, target, name, "incoming"),
            )
        changes.append(row)
    current = read_text(managed_path(directory, LOCK))
    changes.append({"path": LOCK, "action": write_action(current, lock_text)})
    return changes


@contextmanager
def locked_directory(directory: Path):
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise InstallConflict(".harness must be a directory within this worktree.")
    directory.mkdir(mode=0o755, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def replace_file(path: Path, contents: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=".harness-write-", delete=False
    ) as tmp:
        tmp_path = Path(tmp.name)
        try:
            tmp.write(contents.encode("utf-8"))
            tmp.flush()
            os.fsync(tmp.fileno())
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
    try:
        if path.exists():
            tmp_path.chmod(path.stat().st_mode & 0o777)
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def install(project: Path, template: str, *, dry_run: bool = False) -> dict:
    directory = project / ".harness"
    desired = preset_files(template)
    resolved = compile_config(desired)
    for name in desired:
        if name == LOCK:
            raise ValueError("A preset cannot supply its own install lock.")
        managed_path(directory, name)
    new_lock = {
        "schema": 1,
        "template": template,
        "config_digest": resolved["digest"],
        "role_revisions": resolved["role_revisions"],
        "files": {
            name: {"sha256": digest(value), "text": value}
            for name, value in sorted(desired.items())
        },
    }
    lock_text = json.dumps(new_lock, sort_keys=True, indent=2, ensure_ascii=False) + "\n"

    def plan() -> dict:
        files = plan_files(directory, desired, lock_text, read_lock(directory))
        if any(row["action"] == "conflict" for row in files):
            raise InstallConflict(
                "Managed files differ from the recorded base. Review the changes.", files
            )
        return {
            "template": template,
            "dry_run": dry_run,
            "digest": resolved["digest"],
            "files": files,
        }

    if dry_run:
        return plan()
    with locked_directory(directory):
        result = plan()
        for row in result["files"]:
            name = row["path"]
            if row["action"] == "unchanged":
                continue
            dest = managed_path(directory, name)
            if row["action"] == "remove":
                dest.unlink()
            else:
                replace_file(dest, lock_text if name == LOCK else desired[name])
        return result
