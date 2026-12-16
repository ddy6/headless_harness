"""Save and read versioned portable bundles in the operator's private library.

The instruction check catches recognizable nonportable content. Operators still
review arbitrary prose for sensitive or machine-specific references before export.
"""

import fcntl
import hashlib
import json
import os
import re
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import discovery, portable_toml
from .config import _instructions, _manifest, compile_config, compile_portable

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_REFERENCE = re.compile(r"([A-Za-z0-9][A-Za-z0-9_-]*)@([1-9][0-9]*)")
_VERSION_FILE = re.compile(r"([1-9][0-9]*)\.json")
_NONPORTABLE = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{16,}|xox[baprs]-[A-Za-z0-9-]{12,}|(?:AKIA|ASIA)[A-Z0-9]{16})\b"
    ),
    re.compile(
        r"(?i)\bauthorization[\"']?\s*:\s*[\"']?(?:bearer|basic)[ \t]+[A-Za-z0-9._~+/-]{12,}={0,2}"
    ),
    re.compile(
        r"(?im)(?:^|(?<=[\s`'\"(=:]))/(?:Users/|home/|private/(?:tmp|var/folders)/|var/folders/)\S+"
    ),
    re.compile(r"(?i)\b[A-Z]:[\\/]Users[\\/]\S+|file:///\S+|~/(?:\.codex|\.ssh|\.aws)(?:/|\b)"),
    re.compile(r"(?i)\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b"),
)
_LITERAL_SECRET = re.compile(
    r"(?im)^[ \t]*(?:export[ \t]+)?[\"']?"
    r"(?:[A-Za-z0-9_-]*(?:API[_-]?KEY|ACCESS[_-]?TOKEN|CLIENT[_-]?SECRET|SECRET[_-]?ACCESS[_-]?KEY|PASSWORD|PASSWD)|TOKEN)"
    r"[\"']?[ \t]*[:=][ \t]*[\"']?([^ \t\r\n\"'`,}#]+)"
)


class LibraryConflict(ValueError):
    """A portable revision could not be read, saved or imported without conflict."""


def _name(value: str) -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise LibraryConflict("Library names must use letters, digits, hyphens or underscores")
    return value


def _reference(ref: str) -> tuple[str, int]:
    match = _REFERENCE.fullmatch(ref) if isinstance(ref, str) else None
    if match is None:
        raise LibraryConflict("Use an explicit library revision such as team-name@1")
    return match.group(1), int(match.group(2))


def _location(repo: discovery.Repository, kind: str, name: str, *, create: bool) -> Path:
    root = discovery._state_directory(repo)
    path = root
    for part in (None, "library", kind, _name(name)):
        if part is not None:
            path /= part
        if create:
            discovery._make_private_directory(path)
        elif not discovery._private_node(path, directory=True):
            raise LibraryConflict(f"No saved {kind} entry named {name!r}")
    return path


def _json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def _digest(payload: Mapping) -> str:
    return hashlib.sha256(_json(payload)).hexdigest()


def _compile(files, catalog, project):
    if catalog is None:
        return compile_portable(files, project=project)
    return compile_config(files, catalog=catalog), catalog


def _latest(directory):
    revisions = []
    for path in directory.iterdir():
        match = _VERSION_FILE.fullmatch(path.name)
        if match:
            discovery._private_node(path, directory=False)
            revisions.append(int(match.group(1)))
    return max(revisions, default=0)


def latest(repo, kind, name):
    """Read a library head without creating a directory or a revision."""
    if kind not in ("roles", "templates"):
        raise LibraryConflict("Unsupported library kind.")
    path = discovery._state_directory(repo)
    for part in (None, "library", kind, _name(name)):
        if part is not None:
            path /= part
        if not discovery._private_node(path, directory=True):
            return 0
    return _latest(path)


def template_choices(repo, *, limit, width):
    """Bound desktop discovery separately from the unrestricted CLI library."""
    folder = discovery._state_directory(repo)
    for part in (None, "library", "templates"):
        if part:
            folder /= part
        if not discovery._private_node(folder, directory=True):
            return [], False, False
    entries = []
    limited = False
    count = 0
    with os.scandir(folder) as paths:
        for path in paths:
            if count == limit:
                limited = True
                break
            count += 1
            if _NAME.fullmatch(path.name):
                revision = latest(repo, "templates", path.name)
                if revision:
                    reference = f"{path.name}@{revision}"
                    if len(reference) <= width:
                        entries.append(reference)
                    else:
                        limited = True
    return sorted(entries, key=lambda ref: ref.split("@")[0]), limited, count >= limit


def saved_references(repo):
    """List the latest named versions in this operator's private library, on request."""
    root = discovery._state_directory(repo)
    result = {"roles": [], "templates": []}
    if not discovery._private_node(root, directory=True) or not discovery._private_node(
        root / "library", directory=True
    ):
        return result
    for kind, entries in result.items():
        folder = root / "library" / kind
        if discovery._private_node(folder, directory=True):
            for path in folder.iterdir():
                if _NAME.fullmatch(path.name):
                    rev = latest(repo, kind, path.name)
                    if rev:
                        entries.append(f"{path.name}@{rev}")
            entries.sort(key=lambda ref: ref.split("@")[0])
    return result


def _save(repo, kind, name, files, pins, *, expected_latest=None) -> str:
    try:
        directory = _location(repo, kind, name, create=True)
        lock = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            previous = _latest(directory)
            if expected_latest is not None and previous != expected_latest:
                raise LibraryConflict("A newer library revision exists. Review the save again.")
            revision = previous + 1
            payload = {
                "schema": 1,
                "kind": kind,
                "name": name,
                "revision": revision,
                "files": files,
                "role_revisions": pins,
            }
            with NamedTemporaryFile(dir=directory, prefix=".revision-", delete=False) as stream:
                temporary = Path(stream.name)
                try:
                    stream.write(_json({**payload, "digest": _digest(payload)}) + b"\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                    os.link(temporary, directory / f"{revision}.json")
                finally:
                    temporary.unlink(missing_ok=True)
            os.fsync(lock)
            return f"{name}@{revision}"
        finally:
            os.close(lock)
    except (OSError, UnicodeError, RuntimeError, discovery.DiscoveryConflict) as error:
        raise LibraryConflict(f"Could not save {kind} revision: {error}") from error


def _instruction_text(name: str, assets: Mapping[str, str]) -> str:
    if name in {"team.toml", "lock.json"}:
        raise LibraryConflict(
            f"Managed configuration file {name!r} cannot be exported as instructions"
        )
    text = assets.get(name)
    if not isinstance(text, str):
        raise LibraryConflict(f"Missing portable instruction asset {name!r}")
    literals = (match.group(1).lower() for match in _LITERAL_SECRET.finditer(text))
    if any(pattern.search(text) for pattern in _NONPORTABLE) or any(
        value not in {"none", "null", "redacted", "true", "false", "placeholder"}
        and not value.startswith(
            (
                "$",
                "<",
                "[",
                "your-",
                "your_",
                "example-",
                "example_",
                "replace-",
                "os.getenv",
                "os.environ",
            )
        )
        for value in literals
    ):
        raise LibraryConflict(
            f"Nonportable instruction text in {name!r}. Review this file before export"
        )
    return text


def _portable_files(manifest: Mapping, assets: Mapping[str, str]) -> dict[str, str]:
    return {
        "team.toml": portable_toml.dumps(manifest),
        **{
            name: _instruction_text(name, assets)
            for name in sorted(set(_instructions(manifest).values()))
        },
    }


def _read(repo, kind, ref, catalog):
    name, revision = _reference(ref)
    try:
        path = _location(repo, kind, name, create=False) / f"{revision}.json"
        if not discovery._private_node(path, directory=False):
            raise LibraryConflict(f"Library revision {ref!r} is missing")
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
            document = json.load(stream)
    except (
        OSError,
        UnicodeError,
        RuntimeError,
        json.JSONDecodeError,
        discovery.DiscoveryConflict,
    ) as error:
        raise LibraryConflict(f"Could not read library revision {ref!r}: {error}") from error
    if not isinstance(document, dict) or set(document) != {
        "schema",
        "kind",
        "name",
        "revision",
        "files",
        "role_revisions",
        "digest",
    }:
        raise LibraryConflict(f"Library revision {ref!r} has an invalid envelope")
    digest = document.pop("digest")
    try:
        matches = digest == _digest(document)
    except (UnicodeError, ValueError) as error:
        raise LibraryConflict(f"Library revision {ref!r} has invalid encoded contents") from error
    if not matches or (
        document["schema"],
        document["kind"],
        document["name"],
        document["revision"],
    ) != (1, kind, name, revision):
        raise LibraryConflict(f"Library revision {ref!r} has a mismatched identity or digest")

    files = document["files"]
    if not isinstance(files, dict) or not all(isinstance(value, str) for value in files.values()):
        raise LibraryConflict(f"Library revision {ref!r} requires portable text assets")
    manifest = _manifest(files.get("team.toml"))
    expected = _portable_files(manifest, files)
    if files != expected:
        raise LibraryConflict(
            f"Library revision {ref!r} has unexpected files or noncanonical layout"
        )
    compiled, catalog = _compile(files, catalog, repo.worktree)
    if compiled["role_revisions"] != document["role_revisions"]:
        raise LibraryConflict(f"Library revision {ref!r} has mismatched pinned roles")
    if kind == "roles":
        entry = compiled["roles"].get(name)
        dependencies = {slot["role"] for slot in (entry or {}).get("slots", {}).values()}
        if (
            entry is None
            or set(compiled["roles"]) != {name, *dependencies}
            or manifest.get("roots")
            or manifest.get("routes")
        ):
            raise LibraryConflict(
                f"Library revision {ref!r} does not contain exactly its named role and dependencies"
            )
    if kind == "templates" and any(
        "worktree" in root for root in manifest.get("roots", {}).values()
    ):
        raise LibraryConflict(f"Library template {ref!r} contains a local worktree binding")
    return dict(files), compiled["role_revisions"], catalog


def prepare_template(files: Mapping[str, str], name: str, *, project, catalog=None):
    """Save the template's roles and logical layout without local worktrees."""
    _name(name)
    _, catalog = _compile(files, catalog, project)
    manifest = _manifest(files["team.toml"])
    for root in manifest.get("roots", {}).values():
        root.pop("worktree", None)
    portable = _portable_files(manifest, files)
    pinned = _compile(portable, catalog, project)[0]["role_revisions"]
    return portable, pinned


def save_template(repo, files, name, *, catalog=None, expected_latest=None) -> str:
    portable, pinned = prepare_template(files, name, project=repo.worktree, catalog=catalog)
    return _save(repo, "templates", name, portable, pinned, expected_latest=expected_latest)


def template_files(repo, ref: str, *, catalog=None) -> dict[str, str]:
    """Read and verify a pinned private template without modifying any files."""
    return _read(repo, "templates", ref, catalog)[0]


def prepare_role(files: Mapping[str, str], role: str, as_name: str, *, project, catalog=None):
    """Save the named role and the exact child roles it references."""
    _name(as_name)
    compiled, catalog = _compile(files, catalog, project)
    selected = compiled["roles"].get(role)
    if selected is None:
        raise LibraryConflict(f"Unknown role {role!r}")
    original = _manifest(files["team.toml"])["roles"]
    children = {slot["role"] for slot in selected.get("slots", {}).values()}
    if as_name in children:
        raise LibraryConflict(f"Saved role name {as_name!r} conflicts with its child dependency")
    role_definition = deepcopy(original[role])
    if selected["kind"] == "root":
        for setting in ("model", "effort", "peer_mail_handlers"):
            if setting in selected:
                role_definition[setting] = selected[setting]
    roles = {name: original[name] for name in sorted(children)}
    roles[as_name] = role_definition
    assets = dict(files)
    if as_name != role:
        source = role_definition["instructions"]
        destination = f"roles/{as_name}.md"
        if destination in {original[child]["instructions"] for child in children}:
            raise LibraryConflict(
                f"Saved role instruction path {destination!r} conflicts with a dependency"
            )
        assets[destination] = _instruction_text(source, assets)
        role_definition["instructions"] = destination

    manifest = {"schema": 1, "team": f"role-{as_name}", "roles": roles}
    if selected["kind"] == "root" and selected.get("provider", "codex") == "codex":
        manifest["defaults"] = {"reviewer": compiled["defaults"]["reviewer"]}
    portable = _portable_files(manifest, assets)
    pinned = _compile(portable, catalog, project)[0]["role_revisions"]
    if any(pinned[child] != compiled["role_revisions"][child] for child in children):
        raise LibraryConflict("Export changed a pinned child role")
    return portable, pinned


def save_role(repo, files, role, as_name, *, catalog=None, expected_latest=None) -> str:
    portable, pinned = prepare_role(files, role, as_name, project=repo.worktree, catalog=catalog)
    return _save(repo, "roles", as_name, portable, pinned, expected_latest=expected_latest)


def import_role(repo, files: Mapping[str, str], ref: str, *, catalog=None) -> dict[str, str]:
    """Preview an import while preserving the destination's roles and local policy."""
    from .edits import edit_manifest_text

    bundle, pins, catalog = _read(repo, "roles", ref, catalog)
    incoming = _manifest(bundle["team.toml"])
    current, catalog = _compile(files, catalog, repo.worktree)
    before = _manifest(files["team.toml"])
    after = deepcopy(before)
    merged = dict(files)
    reviewer = incoming.get("defaults", {}).get("reviewer")
    if reviewer is not None and reviewer != current["defaults"]["reviewer"]:
        raise LibraryConflict(
            f"Saved role requires implicit reviewer {reviewer!r}. The destination selects {current['defaults']['reviewer']!r}"
        )
    roles = after["roles"]
    for name, role in incoming["roles"].items():
        if name in roles:
            if current["role_revisions"][name] != pins[name]:
                raise LibraryConflict(f"Local role {name!r} differs from the imported pin")
            continue
        asset = role["instructions"]
        if asset in merged and merged[asset] != bundle[asset]:
            raise LibraryConflict(
                f"Local instruction file {asset!r} differs from the imported asset"
            )
        merged[asset] = bundle[asset]
        roles[name] = role
    if after != before:
        merged["team.toml"] = edit_manifest_text(files["team.toml"], before, after)
        if _manifest(merged["team.toml"]) != after:
            raise LibraryConflict("The edited manifest differs from the import preview")
    result = _compile(merged, catalog, repo.worktree)[0]["role_revisions"]
    if any(result.get(name) != pin for name, pin in pins.items()):
        raise LibraryConflict("The destination changes an imported role revision")
    return merged
