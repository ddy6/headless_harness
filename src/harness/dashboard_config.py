"""Typed configuration, terminal and retired-lineage operations for Teams."""

import copy
import tomllib
from types import SimpleNamespace

from . import (
    archive,
    config,
    dashboard_terminal,
    discovery,
    edits,
    install,
    library,
    named,
    store,
    teams,
)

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
    "name": {"alias", "name"},
    "rename": {"alias", "name", "new"},
    "unlink": {"alias", "name"},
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
    compiled, _ = config.compile_portable(files, project=repo.worktree)
    dep = discovery.deployment_for(repo)
    if dep is None:
        raise store.StateConflict("This worktree is no longer registered. Refresh Teams.")
    with store.connect(dep.directory, dep.id, readonly=True) as db:
        from .repository_access import selected

        row = discovery.membership(dep)
        compiled["roots"] = {
            k: v
            for k, v in compiled["roots"].items()
            if k not in row.get("excluded", ()) and row.get("independent", k) == k
        }

        saved_seats = {
            seat for seat in compiled["roots"] if selected(db, repo.worktree, seat)["default"]
        }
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
        "saved_access_seats": saved_seats,
        "fresh_seats": {
            alias
            for alias in compiled["roots"]
            if alias not in launch_states or launch_states[alias] == "failed"
        },
        "deployment_directory": dep.directory,
        "launch_names": {
            r["alias"]: r["name"]
            for r in named.links(dep.id)
            if r["worktree_key"] == teams.worktree_key(repo.worktree)
        },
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


def _archive_deployment(repo):
    dep = discovery.deployment_for(repo)
    if dep is None:
        raise store.StateConflict("This worktree is no longer registered. Refresh Teams.")
    return dep


def _preview_archive(repo, values):
    if set(values) != {"op", "lineage", "epoch", "revision"}:
        raise ValueError("The submitted form does not match this dashboard operation.")
    for field in ("epoch", "revision"):
        value = values[field]
        if not (value.isascii() and value.isdecimal() and len(value) <= 19):
            raise ValueError("Choose a lineage from the current retirement view.")

    dep = _archive_deployment(repo)
    with store.connect(dep.directory, dep.id, readonly=True) as db:
        row = archive.lookup(db, values["lineage"])
    if not row["eligible"]:
        raise store.StateConflict(row["reason"])
    desired = values["op"] == "archive"
    if (
        row["epoch"] != int(values["epoch"])
        or row["revision"] != int(values["revision"])
        or row["archived"] == desired
    ):
        raise store.StateConflict("The retirement view changed. Refresh Teams and review again.")
    pin = {"deployment": dep.id, "row": row}
    return {"archive": pin}, {**pin, "archived": desired}


def _selected_terminal(target):
    try:
        return teams.selected_worktree(*target)
    except discovery.DiscoveryConflict:
        raise
    except ValueError:
        raise store.StateConflict(
            "The registered terminal target changed. Refresh Teams."
        ) from None


def _terminal_review(repo, target, alias, files, base, access):
    team = config._text(tomllib.loads(files["team.toml"]).get("team"), "team")
    return dashboard_terminal.review(
        repo, target, alias, base=base, team=team, access=None if access == "default" else access
    )


def preview_terminal(target, alias, *, access=None):
    repo = _selected_terminal(target)
    files, base = _current(repo)
    return _terminal_review(repo, target, alias, files, base, access)


def confirm_terminal(review):
    try:
        repo = _selected_terminal(review.target)
        _check_base(repo, {"base": review.base})
    except teams._ERRORS as error:
        return dashboard_terminal.receipt(review, problem=dashboard_terminal.failure(error))
    try:
        result = dashboard_terminal.perform(repo, review.proposal["seat"], review.pin)
    except Exception as error:
        return dashboard_terminal.receipt(
            review, problem=dashboard_terminal.failure(error, after_claim=True)
        )
    return dashboard_terminal.receipt(review, result=result)


def preview(repo, values, *, target):
    op = values.get("op")
    if op in ("archive", "unarchive"):
        return _preview_archive(repo, values)
    fields = set(values) - {"access"} if op == "terminal" else set(values)
    if op not in _FIELDS or fields != _FIELDS[op] | {"op", "base"}:
        raise ValueError("The submitted form does not match this dashboard operation.")
    files = _check_base(repo, values)
    intent = {"values": values}
    if op in ("name", "rename", "unlink"):
        edit = named.proposal(repo, values["alias"], op, values["name"], values.get("new"))
        return {**intent, "shortcut": edit}, edit
    if op == "terminal":
        review = _terminal_review(
            repo, target, values["alias"], files, values["base"], values.get("access")
        )
        return review, dashboard_terminal.browser_preview(review)
    if op in ("save-role", "save-preset"):
        if op == "save-role":
            kind = "roles"
            portable, pins = library.prepare_role(
                files, values["role"], values["name"], project=repo.worktree
            )
        else:
            kind = "templates"
            portable, pins = library.prepare_template(files, values["name"], project=repo.worktree)
        head = library.latest(repo, kind, values["name"])
        intent["head"] = head
        return intent, {
            "reference": f"{values['name']}@{head + 1}",
            "assets": sorted(portable),
            "roles": sorted(pins),
        }
    return intent, _edit(repo, values, True, lambda: None)


def _apply_archive(repo, identifier, pin):
    dep = _archive_deployment(repo)
    if dep.id != identifier or dep.id != pin["deployment"]:
        raise store.StateConflict("The registered deployment changed. Refresh Teams.")
    observed = pin["row"]
    with store.connect(dep.directory, dep.id) as db:
        row = archive.set_archived(
            db,
            observed["lineage"],
            archived=not observed["archived"],
            expected_epoch=observed["epoch"],
            expected_revision=observed["revision"],
        )
    verb = "Archived" if row["archived"] else "Unarchived"
    return f"{verb} {row['alias']} (generation {row['epoch']}, lineage {row['lineage']})."


def archive_result(identifier, key, lineage):
    repo = teams.selected_worktree(identifier, key, require_manifest=False)
    dep = _archive_deployment(repo)
    if dep.id != identifier:
        raise store.StateConflict("The registered deployment changed. Refresh Teams.")
    with store.connect(dep.directory, dep.id, readonly=True) as db:
        rows = archive.list_retired(db)
    selected = next((row for row in rows if row["lineage"] == lineage), None)
    if selected is None:
        raise store.StateConflict("The retired lineage is unavailable. Refresh Teams.")
    return selected, len(rows), sum(r["archived"] for r in rows)


def apply(identifier, key, intent):
    if "archive" in intent:
        repo = teams.selected_worktree(identifier, key, require_manifest=False)
        return _apply_archive(repo, identifier, intent["archive"])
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
    if "shortcut" in intent:
        check_target()
        _check_base(repo, values)
        view = named.apply(repo, intent["shortcut"])
        return (
            view.get("command_line")
            if op != "unlink"
            else "Shortcut removed. The team and its history are unchanged."
        )
    result = _edit(repo, values, False, check_target)
    if op == "import-role":
        return f"Imported {values['reference']}. The role is available for the next launch."
    return (
        "Configuration saved for the next launch."
        if result["files"]
        else "The configuration already matches."
    )
