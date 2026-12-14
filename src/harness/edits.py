"""Operator edits of portable role and seat configuration."""

import copy
import json
import os
import re
import shlex
import subprocess
import tempfile
import tomllib
from pathlib import Path

from .config import _CatalogMiss, _name, compile_config, compile_portable, read_config
from .install import (
    InstallConflict,
    declared_config,
    diff,
    locked_directory,
    managed_path,
    read_lock,
    read_text,
    replace_file,
)
from .portable_toml import dumps

PENDING = ".pending-edit.json"
ROOT_EDIT = "root-settings-v1"
HEADER = re.compile(r"^\s*\[([A-Za-z0-9_.-]+)\]\s*(?:#.*)?$")
FIELD = re.compile(r"^(\s*)([A-Za-z0-9_-]+)(\s*=\s*)(.*)$")


def _sections(table, path=()):
    result = {path: {key: value for key, value in table.items() if not isinstance(value, dict)}}
    for key, value in table.items():
        if isinstance(value, dict):
            result.update(_sections(value, (*path, key)))
    return result


def _comment(value):
    quote = None
    escaped = False
    for i, c in enumerate(value):
        if escaped:
            escaped = False
        elif quote == '"' and c == "\\":
            escaped = True
        elif quote:
            if quote == c:
                quote = None
        elif c in ("'", '"'):
            quote = c
        elif c == "#":
            return " " + value[i:].rstrip()
    return ""


def edit_manifest_text(source, before, after):
    """Preserve original text outside changed scalar fields and sections. Verify the semantic result."""
    if before == after:
        return source
    old, new = _sections(before), _sections(after)
    blocks = {}
    path = ()
    blocks[path] = []
    for line in source.splitlines(keepends=True):
        header = HEADER.match(line)
        if header:
            path = tuple(header[1].split("."))
            blocks[path] = []
        blocks[path].append(line)
    parts = []
    for path, lines in blocks.items():
        if path not in new:
            continue
        previous = old.get(path, {})
        current = new[path]
        if previous == current:
            parts.extend(lines)
            continue
        seen = set()
        for line in lines:
            match = FIELD.match(line.rstrip("\r\n"))
            if match and match[2] in previous:
                key = match[2]
                seen.add(key)
                if key not in current:
                    continue
                if previous[key] != current[key]:
                    line = f"{match[1]}{key}{match[3]}{json.dumps(current[key], ensure_ascii=False)}{_comment(match[4])}\n"
            parts.append(line)
        for key, value in current.items():
            if key not in seen and key not in previous:
                parts.append(f"\n{key} = {json.dumps(value, ensure_ascii=False)}\n")
    for path, fields in new.items():
        if path not in blocks and (fields or path not in old):
            parts.append("\n[" + ".".join(path) + "]\n")
            parts.extend(
                f"{key} = {json.dumps(value, ensure_ascii=False)}\n"
                for key, value in fields.items()
            )
    rendered = "".join(parts)
    try:
        if tomllib.loads(rendered) == after:
            return rendered
    except tomllib.TOMLDecodeError:
        pass
    proposed = dumps(after)
    raise InstallConflict(
        "This TOML layout requires an explicit merge. Review the proposed manifest.",
        [
            {
                "path": "team.toml",
                "action": "conflict",
                "incoming_diff": diff(source, proposed, "team.toml", "proposed"),
            }
        ],
    )


def _lock_text(template, files, pins, project, *, root_edit=False):
    from .install import make_lock

    value = make_lock(template, files, project=project, root_edit=root_edit)
    value["customized"] = True
    if pins:
        value["pins"] = pins
    return json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def _finish(directory, journal):
    before, after = journal["before"], journal["after"]
    scoped = "root_settings" in journal
    if scoped:
        from .root_settings import check_journal

        check_journal(directory, journal)
    for project_files in (before, after):
        if project_files is before:
            # An older provider may have removed the model we are replacing.
            compile_config(before, validate_codex=False)
        elif not scoped:
            compile_portable(after, project=directory.parent)
        if {PENDING, "lock.json"} & project_files.keys():
            raise InstallConflict("Portable assets cannot use internal state filenames.")
    changed = [k for k in before.keys() | after.keys() if before.get(k) != after.get(k)]
    for k in before.keys() | after.keys():
        value = read_text(managed_path(directory, k))
        if value not in (before.get(k), after.get(k)):
            raise InstallConflict(f"Resolve the concurrent edit to {k} before continuing.")
    lockpath = managed_path(directory, "lock.json")
    target_lock = _lock_text(
        journal["template"], after, journal.get("pins", {}), directory.parent, root_edit=scoped
    )
    if read_text(lockpath) not in (journal["old_lock"], target_lock):
        raise InstallConflict("The recorded configuration base changed during the edit.")
    for k in sorted(changed, key=lambda k: (k == "team.toml", k)):
        path = managed_path(directory, k)
        if k in after:
            current = read_text(path)
            if current not in (before.get(k), after[k]):
                raise InstallConflict(f"Concurrent change to {k}. Inspect the pending edit.")
            if current != after[k]:
                replace_file(path, after[k])
        else:
            path.unlink(missing_ok=True)
    if read_text(lockpath) not in (journal["old_lock"], target_lock):
        raise InstallConflict("The configuration lock changed. Inspect the pending edit.")
    replace_file(lockpath, target_lock)
    managed_path(directory, PENDING).unlink()


def _pending_text(journal):
    if "root_settings" in journal:
        # Older writers read these two keys and compile both file maps before
        # writing anything. Nulls give them a validation error (missing keys
        # would crash). Never expose usable file maps in the legacy positions.
        documents = {key: journal[key] for key in ("before", "after")}
        journal = dict(journal, format=ROOT_EDIT, documents=documents, before=None, after=None)
    return json.dumps(journal, ensure_ascii=False)


def _unique_fields(items):
    fields = dict(items)
    if len(fields) != len(items):
        raise InstallConflict("Duplicate field in pending edit. Preserve the journal.")
    return fields


def _read_pending(text):
    journal = json.loads(text, object_pairs_hook=_unique_fields)
    ordinary = {"before", "after", "template", "old_lock", "pins"}
    if not isinstance(journal, dict):
        raise InstallConflict("Invalid pending edit. Preserve the journal.")
    keys = set(journal)
    if keys in (ordinary, ordinary - {"pins"}):
        return journal
    documents = journal.get("documents")
    if (
        keys != ordinary | {"format", "documents", "root_settings"}
        or journal["format"] != ROOT_EDIT
        or journal["before"] is not None
        or journal["after"] is not None
        or not isinstance(documents, dict)
        or set(documents) != {"before", "after"}
        or not all(isinstance(files, dict) for files in documents.values())
    ):
        raise InstallConflict("Unrecognized pending edit. Keep the original files and writer.")
    return {**journal, **documents}


def recover(directory):
    path = managed_path(directory, PENDING)
    previous = read_text(path)
    if previous is not None:
        _finish(directory, _read_pending(previous))
        return True
    return False


def apply(project, transform, *, dry_run=False, pin=None, guard=None, root_settings=None):
    directory = project / ".harness"

    def plan():
        lock = read_lock(directory)
        if not lock:
            raise InstallConflict("Run harness init before editing roles and seats.")
        before = read_config(directory)
        if guard is not None:
            guard(before)
        after = transform(dict(before))
        if root_settings is not None:
            old = declared_config(before)[0]
            new = declared_config(after)[0]
        else:
            try:
                old = compile_portable(before, project=project)[0]
            except _CatalogMiss:
                old = compile_config(before, validate_codex=False)
            new = compile_portable(after, project=project)[0]
        paths = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
        for key in paths:
            found = read_text(managed_path(directory, key))
            if found not in (before.get(key), after.get(key)):
                raise InstallConflict(
                    f"An existing file conflicts with the proposed edit to {key}."
                )
        result = {
            "dry_run": dry_run,
            "digest": new["digest"],
            "previous_digest": old["digest"],
            "activation": "next-launch",
            "affected_seats": [
                k
                for k in sorted(old["roots"].keys() | new["roots"].keys())
                if old["roots"].get(k) != new["roots"].get(k)
            ],
            "files": [
                {
                    "path": k,
                    "action": "update"
                    if k in before and k in after
                    else "create"
                    if k in after
                    else "remove",
                    "incoming_diff": diff(before.get(k), after.get(k), k, "proposed"),
                }
                for k in paths
            ],
        }
        pins = dict(lock.get("pins", {}))
        if pin:
            pins[pin.split("@")[0]] = pin
        journal = {
            **({"root_settings": root_settings} if root_settings is not None else {}),
            "before": before,
            "pins": pins,
            "after": after,
            "template": lock["template"],
            "old_lock": read_text(managed_path(directory, "lock.json")),
        }
        return result, journal

    if dry_run:
        if managed_path(directory, PENDING).exists():
            raise InstallConflict("Complete the recorded edit with harness init before previewing.")
        return plan()[0]
    with locked_directory(directory, create=guard is None):
        if guard is not None and managed_path(directory, PENDING).exists():
            raise InstallConflict("Resolve the pending configuration edit with harness init first.")
        recover(directory)
        result, journal = plan()
        if result["files"] or (
            pin and read_lock(directory).get("pins", {}).get(pin.split("@")[0]) != pin
        ):
            replace_file(managed_path(directory, PENDING), _pending_text(journal))
            _finish(directory, journal)
        return result


def modify(files, args):
    source = files["team.toml"]
    before = tomllib.loads(source)
    manifest = copy.deepcopy(before)
    name = _name(args.name, "role or seat")
    roles = manifest["roles"]
    if args.command == "root":
        roots = manifest["roots"]
        if args.action == "add":
            if name in roots and not args.new_lineage:
                raise InstallConflict("The seat already exists.")
            roots[name] = {"role": args.role}
        elif name not in roots:
            raise ValueError("Unknown seat.")
        if args.action == "unset":
            for field in args.fields:
                roots[name].pop(field, None)
        else:
            roots[name].update(
                {
                    k: getattr(args, k)
                    for k in ("role", "provider", "model", "effort", "worktree")
                    if getattr(args, k, None) is not None
                }
            )
    elif args.action == "create":
        if name in roles or args.base not in roles:
            raise InstallConflict("Choose a new role name and an existing base role.")
        value = copy.deepcopy(roles[args.base])
        target = f"roles/{name}.md"
        if target in files:
            raise InstallConflict("The target instruction file is already in use.")
        files[target] = files[value["instructions"]]
        value["instructions"] = target
        roles[name] = value
    elif name not in roles:
        raise ValueError("Unknown role.")
    elif args.action == "set":
        roles[name].update(
            {
                k: getattr(args, k)
                for k in ("model", "effort", "duties")
                if getattr(args, k, None) is not None
            }
        )
    elif args.action == "mail":
        roles[name]["peer_mail_handlers"] = [args.primary, *args.fallback]
    elif args.action == "slot":
        slots = roles[name].setdefault("slots", {})
        key = _name(args.slot, "slot")
        if args.slot_action == "remove":
            if key not in slots:
                raise ValueError("Unknown explicit slot.")
            del slots[key]
        else:
            if (key in slots) != (args.slot_action == "set"):
                raise InstallConflict("Use add for a new slot or set for an existing slot.")
            value = slots.setdefault(key, {})
            value.update(
                {
                    k: v
                    for k, v in {
                        "role": args.role,
                        "activation": args.on,
                        "count": args.count,
                    }.items()
                    if v is not None
                }
            )
    files["team.toml"] = edit_manifest_text(source, before, manifest)
    return files


def edit_instructions(project, args):
    directory = project / ".harness"
    files = read_config(directory)
    roles = compile_portable(files, project=project)[0]["roles"]
    if args.name not in roles:
        raise ValueError("Unknown role.")
    source = roles[args.name]["instructions"]
    original = files[source]
    with tempfile.TemporaryDirectory() as scratch:
        draft = Path(scratch) / "instructions.md"
        draft.write_text(original)
        editor = shlex.split(os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi")
        if not editor:
            raise ValueError("Set VISUAL or EDITOR to the desired editor.")
        result = subprocess.run([*editor, str(draft)])
        if result.returncode:
            raise InstallConflict(
                f"The editor exited with status {result.returncode}. The role was preserved."
            )
        edited = draft.read_text()

    def transform(current):
        if current.get(source) != original:
            raise InstallConflict(
                "Role instructions changed during editing. Merge the two revisions."
            )
        return {**current, source: edited}

    return apply(project, transform, dry_run=args.dry_run)
