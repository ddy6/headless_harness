"""Plan and apply portable team files in a trusted Git worktree."""

import difflib
import fcntl
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from .config import compile_config, compile_portable, preset_files

LOCK = "lock.json"


class InstallConflict(ValueError):
    def __init__(self, message: str, files: list[dict] | None = None):
        super().__init__(message)
        self.files = files or []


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
    return parse_lock(directory, contents)


def parse_lock(directory: Path, contents: str) -> dict:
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
        recorded = compile_config(
            {name: record["text"] for name, record in lock["files"].items()},
            catalog=lock.get("catalog"),
        )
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
def locked_directory(directory: Path, *, create=True, wait=True):
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise InstallConflict(".harness must be a directory within this worktree.")
    if create:
        directory.mkdir(mode=0o755, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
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


def declared_config(files):
    """Reproduce every declaration in a portable lock, without asserting host support."""
    layout = compile_config(files, validate_codex=False)
    pairs = {}
    for root in layout["roots"].values():
        if root.get("provider", "codex") == "codex":
            pairs.setdefault(root["model"], set()).add(root["effort"])
    for role in layout["roles"].values():
        if role["kind"] == "child":
            pairs.setdefault(role["model"], set()).add(role["effort"])
    catalog = {
        "source": "portable-declarations",
        "models": {m: sorted(v) for m, v in pairs.items()},
    }
    return compile_config(files, catalog=catalog), catalog


def make_lock(template, desired, *, project, root_edit=False):
    # A scoped edit qualifies its actual roster in root_settings, including on recovery.
    # The lock still binds the entire document. Launch always probes its own target.
    resolved, catalog = (
        declared_config(desired) if root_edit else compile_portable(desired, project=project)
    )
    return {
        **({"catalog": catalog} if catalog else {}),
        "schema": 1,
        "template": template,
        "config_digest": resolved["digest"],
        "role_revisions": resolved["role_revisions"],
        "files": {
            name: {"sha256": digest(value), "text": value}
            for name, value in sorted(desired.items())
        },
    }


def install(
    project: Path, template: str, *, dry_run: bool = False, files=None, review=None
) -> dict:
    directory = project / ".harness"
    incoming = preset_files(template) if files is None else files

    def plan():
        current = read_lock(directory)
        customized = current.get("customized") is True and current["template"] == template
        desired = {k: v["text"] for k, v in current["files"].items()} if customized else incoming
        for name in desired:
            if name in {LOCK, ".pending-edit.json"}:
                raise ValueError("A preset cannot supply internal state files.")
            managed_path(directory, name)
        lock = current if customized else make_lock(template, desired, project=project)
        lock_text = json.dumps(lock, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
        changes = plan_files(directory, desired, lock_text, current)
        if any(row["action"] == "conflict" for row in changes):
            raise InstallConflict(
                "Managed files differ from the recorded base. Review the changes.", changes
            )
        return (
            {
                "template": template,
                "dry_run": dry_run,
                "digest": lock["config_digest"],
                "files": changes,
                "approved_routes": compile_config(desired, catalog=lock.get("catalog"))["routes"][
                    "by_role"
                ],
            },
            desired,
            lock_text,
        )

    if dry_run:
        if managed_path(directory, ".pending-edit.json").exists():
            raise InstallConflict("Complete the recorded configuration edit with harness init.")
        return plan()[0]
    # Resolve unknown templates before creating a worktree directory.
    # A customized saved template may itself include a now unavailable sibling.
    # In that case plan() uses the recorded files, never the incoming template.
    current = read_lock(directory)
    if current.get("template") != template or not (
        current.get("customized") or (directory / ".pending-edit.json").exists()
    ):
        compile_portable(incoming, project=project)
    with locked_directory(directory, wait=review is None):
        from .edits import recover

        if review is None:
            recover(directory)
        elif managed_path(directory, ".pending-edit.json").exists() or read_lock(directory):
            raise InstallConflict("Checkout changed after review.")
        result, desired, lock_text = plan()
        if review is not None and (result["digest"], result["files"]) != review:
            raise InstallConflict("Setup changed after review.")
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
