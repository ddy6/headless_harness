"""Typed dashboard operations using the same portable edits and library as the CLI."""

import copy
import tomllib
from types import SimpleNamespace

from . import config, discovery, edits, install, library, store, teams

_FIELDS = {
    "team-name": {"name"},
    "create-role": {"name", "from_role"},
    "edit-role": {"role", "model", "effort", "instructions"},
    "add-seat": {"alias", "role"},
    "assign-role": {"alias", "role"},
    "save-role": {"role", "name"},
    "save-preset": {"name"},
    "import-role": {"reference"},
    "terminal": {"alias"},
}


def _current(repo, files=None):
    directory = repo.worktree / ".harness"
    if install.managed_path(directory, edits.PENDING).exists():
        raise install.InstallConflict("Resolve the pending configuration edit with harness init.")
    raw_lock = install.read_text(install.managed_path(directory, "lock.json"))
    if not raw_lock:
        raise install.InstallConflict("Initialize the worktree with harness init first.")
    files = config.read_config(directory) if files is None else files
    return files, store.fingerprint(store.encoded([files, raw_lock]))


def workspace(repo):
    files, base = _current(repo)
    raw = tomllib.loads(files["team.toml"])
    compiled, _ = config.compile_portable(files)
    dep = discovery.deployment_for(repo)
    if dep is None:
        raise store.StateConflict("This worktree is no longer registered. Refresh Teams.")
    with store.connect(dep.directory, dep.id, readonly=True) as db:
        launch_states = dict(
            db.execute(
                """SELECT l.alias,i.phase FROM lineages l LEFT JOIN launch_intents i
            ON i.lineage=l.id AND i.epoch=l.epoch WHERE l.retired=0"""
            ).fetchall()
        )
    return {
        "files": files,
        "base": base,
        "raw": raw,
        "team": compiled,
        "other_seats": sorted(launch_states.keys() - compiled["roots"].keys()),
        "fresh_seats": {
            alias
            for alias in compiled["roots"]
            if alias not in launch_states or launch_states[alias] == "failed"
        },
        "deployment_directory": dep.directory,
    }


def _transform(repo, values, files):
    op = values["op"]
    if op == "import-role":
        return library.import_role(repo, files, values["reference"])
    if op == "create-role":
        args = SimpleNamespace(
            command="role", action="create", name=values["name"], base=values["from_role"]
        )
        return edits.modify(files, args)
    if op in ("add-seat", "assign-role"):
        args = SimpleNamespace(
            command="root",
            action="add" if op == "add-seat" else "set",
            name=values["alias"],
            role=values["role"],
            new_lineage=False,
        )
        return edits.modify(files, args)
    source = files["team.toml"]
    old = tomllib.loads(source)
    new = copy.deepcopy(old)
    if op == "team-name":
        new["team"] = values["name"]
    elif op == "edit-role":
        role = new["roles"].get(values["role"])
        if role is None:
            raise ValueError("Choose a configured role.")
        for field in ("model", "effort"):
            if values[field]:
                role[field] = values[field]
            else:
                role.pop(field, None)
        asset = role["instructions"]
        if asset in ("team.toml", "lock.json", edits.PENDING):
            raise ValueError("Choose a role with a dedicated instruction file.")
        text = values["instructions"].replace("\r\n", "\n")
        if not text.strip():
            raise ValueError("Enter instructions for this role.")
        files[asset] = text
    else:
        raise ValueError("Unsupported configuration edit.")
    files["team.toml"] = edits.edit_manifest_text(source, old, new)
    return files


def _check_base(repo, values, files=None):
    current, digest = _current(repo, files)
    if digest != values["base"]:
        raise install.InstallConflict(
            "The worktree configuration changed. Open the team again to review its current settings."
        )
    return current


def _edit(repo, values, dry_run, check_target):
    def guard(files):
        check_target()
        _check_base(repo, values, files)

    return edits.apply(
        repo.worktree,
        lambda files: _transform(repo, values, files),
        dry_run=dry_run,
        guard=guard,
        pin=values["reference"] if values["op"] == "import-role" else None,
    )


def preview(repo, values):
    op = values.get("op")
    fields = set(values) - {"access"} if op == "terminal" else set(values)
    if op not in _FIELDS or fields != _FIELDS[op] | {"op", "base"}:
        raise ValueError("The submitted form does not match this dashboard operation.")
    files = _check_base(repo, values)
    intent = {"values": values}
    if op == "terminal":
        from . import dashboard_terminal

        choice = dashboard_terminal.describe(repo, values["alias"], access=values.get("access"))
        if not choice["action"]:
            raise store.StateConflict(
                choice["reason"] or "Inspect the original seat before opening."
            )
        intent["terminal"] = choice["pin"]
        return intent, {
            "action": choice["action"],
            "alias": values["alias"],
            "details": choice.get("details", {}),
        }
    if op in ("save-role", "save-preset"):
        if op == "save-role":
            kind = "roles"
            portable, pins = library.prepare_role(files, values["role"], values["name"])
        else:
            kind = "templates"
            portable, pins = library.prepare_template(files, values["name"])
        head = library.latest(repo, kind, values["name"])
        intent["head"] = head
        return intent, {
            "reference": f"{values['name']}@{head + 1}",
            "assets": sorted(portable),
            "roles": sorted(pins),
        }
    return intent, _edit(repo, values, True, lambda: None)


def apply(identifier, key, intent):
    repo = teams.selected_worktree(identifier, key)
    values = intent["values"]
    op = values["op"]

    def check_target():
        current = teams.selected_worktree(identifier, key)
        if (current.worktree, current.common_dir, current.device, current.inode) != (
            repo.worktree,
            repo.common_dir,
            repo.device,
            repo.inode,
        ):
            raise store.StateConflict("The registered worktree changed. Refresh Teams.")

    if op == "terminal":
        from . import dashboard_terminal

        _check_base(repo, values)
        result = dashboard_terminal.perform(repo, values["alias"], intent["terminal"])
        return result["message"]
    if op in ("save-role", "save-preset"):
        with install.locked_directory(repo.worktree / ".harness", create=False):
            check_target()
            files = _check_base(repo, values)
            if op == "save-role":
                ref = library.save_role(
                    repo, files, values["role"], values["name"], expected_latest=intent["head"]
                )
                return f"Saved role {ref} to your private library."
            ref = library.save_template(repo, files, values["name"], expected_latest=intent["head"])
            return f"Saved team preset {ref} to your private library. Use harness init --template {ref} in another worktree."
    result = _edit(repo, values, False, check_target)
    if op == "import-role":
        return f"Imported {values['reference']}. The role is available for the next launch."
    return (
        "Configuration saved for the next launch."
        if result["files"]
        else "The configuration already matches."
    )
