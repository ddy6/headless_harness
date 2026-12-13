"""A request-time inventory of repositories explicitly registered with this install."""

import json
import os
import sqlite3
import stat
import tomllib
from collections import Counter
from datetime import UTC, datetime
from functools import cache
from pathlib import Path

from . import archive, config, discovery, host, presence, store, terminal_settings

# Project exactly the fields used for status. Messages, instructions, graph plans,
# receipts and native history do not enter this view.
_ROSTER = """SELECT l.alias,l.id AS lineage,l.epoch,l.retired,g.phase,g.native_thread,g.worktree,
    g.endpoint,i.phase AS intent,json_type(s.spec,'$.fork')='object' AS fork,
    json_extract(s.spec,'$.role') AS role,json_extract(s.spec,'$.slots') AS slots,
    COALESCE(json_extract(s.spec,'$.provider'),'codex') AS provider
    FROM lineages l LEFT JOIN generations g ON g.lineage=l.id AND g.epoch=l.epoch
    LEFT JOIN launch_intents i ON i.lineage=l.id AND i.epoch=l.epoch
    LEFT JOIN launch_specs s ON s.intent=i.id ORDER BY l.alias,l.retired"""
_ERRORS = (OSError, ValueError, RuntimeError, sqlite3.Error)


class UsageUnavailable(RuntimeError):
    """The registered deployment's aggregate Usage report cannot be read."""


def _manifest(worktree):
    directory = worktree / ".harness"
    if directory.is_symlink():
        raise ValueError("Invalid configuration directory")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(directory / "team.toml", flags), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Invalid configuration file")
        data = stream.read(512 * 1024 + 1)
    if len(data) > 512 * 1024:
        raise ValueError("Configuration too large")
    manifest = tomllib.loads(data.decode())
    if (
        manifest.get("schema") != 1
        or not isinstance(manifest.get("team"), str)
        or not isinstance(manifest.get("roots"), dict)
    ):
        raise ValueError("Invalid team or root roster")
    config._text(manifest["team"], "team")
    seats = {}
    for alias, root in manifest["roots"].items():
        config._name(alias, "root alias")
        if not isinstance(root, dict) or not isinstance(root.get("worktree", "."), str):
            raise ValueError("Invalid seat")
        target = config._text(root.get("worktree", "."), "worktree")
        seats[alias] = str((worktree / target).resolve())
    return manifest["team"], seats


def _status(row, deployment, paths):
    if row["retired"]:
        return "retired"
    if row["phase"] == "parked":
        return "parked"
    if row["phase"] == "reserved":
        return "failed" if row["intent"] == "failed" else "reserved"
    if row["phase"] != "active" or not row["native_thread"]:
        return "unknown"
    if row["endpoint"] == "managed-mail:disconnected":
        return "disconnected"
    if row["worktree"] in paths and presence.writer_connected(deployment, row):
        return "connected"
    return "bound-unconfirmed"


def worktree_key(path):
    identity = path.stat()
    return store.fingerprint(store.encoded([str(path), identity.st_dev, identity.st_ino]))


def selected_worktree(identifier, key, *, require_manifest=True):
    """Resolve a browser selection exclusively from current registered Git identities."""
    state, rows = discovery.registrations()
    row = next((r for r in rows if r["deployment_id"] == identifier), None)
    if row:
        dep, common, candidates = discovery.registered_worktrees(state, row)
        for path in candidates:
            try:
                if worktree_key(path) != key:
                    continue
            except OSError:
                continue
            repo = discovery.discover(path)
            if "independent" in row:
                repo = discovery.for_seat(repo, row["independent"])
            if (
                repo.worktree == path
                and repo.common_dir == common
                and discovery.deployment_for(repo) == dep
                and (not require_manifest or (path / ".harness/team.toml").is_file())
            ):
                return repo
    raise ValueError("This registered worktree is unavailable. Refresh Teams.")


def _registered(state, row, *, archived, installed_build):
    deployment = row["deployment_id"]
    team = {
        "deployment": deployment,
        "repository": "(unavailable)",
        "name": None,
        "worktree": None,
        "coverage": "unavailable",
        "seats": [],
        "counts": None,
    }
    try:
        if not isinstance(row["common_dir"], (bytes, str)):
            raise ValueError("Invalid registered path")
        registered = Path(os.fsdecode(row["common_dir"]))
        team["repository"] = (
            registered.parent.name if registered.name == ".git" else registered.name
        )
        dep, common, candidates = discovery.registered_worktrees(state, row)
        available, manifests = [], []
        partial = False
        for path in candidates:
            try:
                if path.resolve(strict=True) != path or not path.is_dir():
                    raise ValueError("Worktree unavailable")
                if not (path / ".git").exists():
                    if path == common:  # Bare main entry of a linked-worktree repo.
                        continue
                    raise ValueError("Worktree unavailable")
                info = discovery._git(
                    path, "rev-parse", "--path-format=absolute", "--git-common-dir"
                ).stdout
                if Path(discovery._line(info)).resolve(strict=True) != common:
                    raise ValueError("Worktree identity changed")
                available.append(str(path))
                if os.path.lexists(path / ".harness" / "team.toml"):
                    manifests.append((path, *_manifest(path)))
            except _ERRORS:
                partial = True
        if not available:
            return team, None
        configured = {}
        names = set()
        for path, name, roots in manifests:
            names.add(name)
            for alias, location in roots.items():
                if alias not in row.get("excluded", ()) and row.get("independent", alias) == alias:
                    configured.setdefault(alias, set()).add(location)
        team.update(
            archive_worktree_key=worktree_key(Path(available[0])),
            configurations=[
                {"key": worktree_key(path), "path": str(path)} for path, _, _ in manifests
            ],
            name=" / ".join(sorted(names)) or None,
            worktree=str(manifests[0][0]) if manifests else available[0],
        )
        with store.connect(dep.directory, deployment, readonly=True) as db:
            ledger = db.execute(_ROSTER).fetchall()
            from . import family, hybrid, lanes

            coordination = lanes.views(db)
            wait_views = {
                r["lineage"]: hybrid.view(r["spec"] or {}, db, r) for r in store.seats(db)
            }
            families = {
                r["lineage"]: family.view(db, r["lineage"], r["epoch"])
                for r in ledger
                if not r["retired"]
            }
            children = store.startup_bindings(db)
            history = {r["lineage"]: r for r in archive.list_retired(db)}
            statuses = {r["lineage"]: _status(r, deployment, available) for r in ledger}
            preferences = {
                r["lineage"]: terminal_settings.report(
                    db, r["lineage"], r["epoch"], r["native_thread"]
                )
                for r in ledger
            }
            builds = {
                r["lineage"]: host.connected_builds(
                    r, store.writer_admission(db, r["lineage"], r["epoch"]), installed_build()
                )
                for r in ledger
                if statuses[r["lineage"]] == "connected" and r["provider"] == "codex"
            }
        lanes.include_batches(dep, coordination)
        seats = []
        live_aliases = set()
        for item in ledger:
            identity = history.get(item["lineage"], {})
            if not item["retired"]:
                live_aliases.add(item["alias"])
                identity = {key: item[key] for key in ("lineage", "epoch", "role")}
                if item["lineage"] in wait_views:
                    identity["wait_policy"] = wait_views[item["lineage"]]
                if item["lineage"] in coordination:
                    identity["coordination"] = coordination[item["lineage"]]
                if families.get(item["lineage"]):
                    identity["family"] = families[item["lineage"]]
                if item["slots"] is not None:
                    startup = store.startup_slots(
                        {"slots": json.loads(item["slots"])}, item, children
                    )
                    identity["startup_slots"] = {
                        name: {key: slot[key] for key in ("ready", "count", "observed")}
                        for name, slot in startup.items()
                    }
            seats.append(
                {
                    **identity,
                    "alias": item["alias"],
                    "worktree": item["worktree"],
                    "configured": item["alias"] in configured and not item["retired"],
                    "fork": bool(item["fork"]),
                    "bound": bool(item["native_thread"]) and not item["retired"],
                    "status": statuses[item["lineage"]],
                    **(
                        {"terminal_preferences": preferences[item["lineage"]]}
                        if preferences[item["lineage"]]
                        else {}
                    ),
                    **(
                        {"connected_builds": builds[item["lineage"]]}
                        if item["lineage"] in builds
                        else {}
                    ),
                }
            )
        for alias in sorted(configured.keys() - live_aliases):
            locations = configured[alias]
            seats.append(
                {
                    "alias": alias,
                    "worktree": next(iter(locations)) if len(locations) == 1 else None,
                    "configured": True,
                    "fork": False,
                    "bound": False,
                    "status": "unlaunched"
                    if len(locations) == 1 and locations <= set(available)
                    else "unknown",
                }
            )
        seats.sort(key=lambda item: (item["alias"], item["status"] == "retired"))
        states = Counter(item["status"] for item in seats)
        counts = {
            "archived": sum(r["archived"] for r in history.values()),
            "retired": len(history),
            "configured": len(configured) if manifests else None,
            "roots": len(seats) - states["retired"],
            "forks": sum(item["fork"] and item["status"] != "retired" for item in seats),
            "bound": sum(item["bound"] for item in seats),
            "pending_unknown": sum(
                states[key] for key in ("reserved", "unknown", "bound-unconfirmed")
            ),
            **{
                key: states[key]
                for key in (
                    "connected",
                    "disconnected",
                    "reserved",
                    "parked",
                    "failed",
                    "unlaunched",
                    "unknown",
                    "bound-unconfirmed",
                )
            },
        }
        partial |= (
            len(names) != 1
            or any(
                len(paths) != 1 or not paths.issubset(available) for paths in configured.values()
            )
            or any(item["worktree"] not in available for item in ledger if not item["retired"])
            or bool(states["unknown"] or states["bound-unconfirmed"])
        )
        team.update(
            coverage="partial" if partial else "available",
            counts=counts,
            seats=[seat for seat in seats if seat.get("archived", False) == archived],
        )
        return team, dep.directory
    except _ERRORS:
        return team, None


def snapshot(*, archived=False, deployment=None):
    state, rows = discovery.registrations()
    teams, directories = [], {}
    installed_build = cache(host.installed_build)
    for row in rows:
        if deployment is not None and row["deployment_id"] != deployment:
            continue
        team, directory = _registered(
            state, row, archived=archived, installed_build=installed_build
        )
        from . import named

        if shortcuts := named.links(team["deployment"]):
            team["launch_names"] = shortcuts
        teams.append(team)
        if directory is not None:
            directories[team["deployment"]] = directory
    return {
        "refreshed_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "teams": teams,
    }, directories


def inventory():
    return snapshot()[0]


def usage_report(deployment, *, seat=None):
    from . import usage

    if not deployment:
        raise ValueError("Provide the deployment ID from Teams.")
    if seat is not None:
        usage.validate_seat(seat)
    try:
        report, directories = snapshot(deployment=deployment)
    except _ERRORS:
        raise UsageUnavailable("The Teams registry is unavailable.") from None
    if not report["teams"]:
        raise store.StateConflict("The deployment ID is not registered with this install.")
    if deployment not in directories:
        raise UsageUnavailable("The registered deployment is unavailable. Refresh Teams.")
    try:
        data = usage.report(directories[deployment], seat=seat)
    except (*_ERRORS, LookupError, TypeError, ArithmeticError):
        raise UsageUnavailable("The deployment's Usage report is unavailable.") from None
    return {
        "deployment": deployment,
        "refreshed_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "usage": data,
    }
