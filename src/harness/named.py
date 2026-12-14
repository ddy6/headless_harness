"""Private operator shortcuts. The deployment ledger remains the runtime authority."""

import json
import os
import re
import secrets
import sqlite3
import stat
import sys
import tomllib
from pathlib import Path

from . import config, discovery, launch, store, teams
from . import terminal_open as opener


def normalize(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value):
        raise ValueError(
            "Use 1–64 ASCII letters, numbers, dots, underscores or hyphens. Start with a letter or number."
        )
    return value.lower()


def index():
    state = discovery._state_directory()
    path = state / "launch-names.json"
    if not discovery._private_node(state, directory=True) or not discovery._private_node(
        path, directory=False
    ):
        return {"revision": 0, "entries": {}}
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        opener._private_file(os.fstat(stream.fileno()))
        value = json.load(stream)
    if (
        not isinstance(value, dict)
        or value.get("schema") != 1
        or not isinstance(value.get("revision"), int)
        or not isinstance(value.get("entries"), dict)
    ):
        raise store.StateConflict("Inspect the original private launch-name index.")
    for name, row in value["entries"].items():
        if (
            normalize(name) != name
            or not isinstance(row, dict)
            or not {"identity", "prior", "lineage", "id"} <= row.keys()
            or not isinstance(row["identity"], dict)
            or not {
                "deployment",
                "worktree_key",
                "checkout",
                "common",
                "target",
                "alias",
                "provider",
                "route",
            }
            <= row["identity"].keys()
        ):
            raise store.StateConflict("Invalid private launch binding. Inspect the original index.")
    return value


def lock(repo=None):
    directory = discovery._state_directory(repo)
    discovery._make_private_directory(directory)
    return opener._operation(directory / "launch-names.lock", wait=True)


def _lookup(data, key):
    if key not in data["entries"]:
        raise store.StateConflict(f"Unknown launch name {key}. Run harness team list.")
    return data["entries"][key]


def _route(checkout):
    native = checkout / ".codex/config.toml"
    if native.parent.is_symlink():
        raise store.StateConflict(
            "Verify native startup routing in a checkout without a linked .codex directory."
        )
    try:
        fd = os.open(native, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise store.StateConflict("Inspect the native startup configuration file.")
        body = stream.read(1024 * 1024 + 1)
    if len(body) > 1024 * 1024:
        raise store.StateConflict("Review the oversized native startup configuration.")
    settings = tomllib.loads(body.decode())
    if any(
        k in settings
        for k in ("developer_instructions", "model_instructions_file", "instructions", "profile")
    ):
        return store.fingerprint(body.decode())
    return None


def _identity(repo, compiled, alias, *, accept=False):
    roots = compiled["roots"]
    if alias is None and len(roots) == 1:
        alias = next(iter(roots))
    if alias not in roots:
        raise ValueError("Select an explicit --seat from " + ", ".join(sorted(roots)))
    spec = roots[alias]
    target = (repo.worktree / spec["worktree"]).resolve(strict=True)
    selected = discovery.discover(target)
    if (
        selected.worktree != target
        or selected.common_dir != repo.common_dir
        or (selected.device, selected.inode) != (repo.device, repo.inode)
    ):
        raise store.StateConflict("Select a registered worktree of the same Git common directory.")
    route = _route(target) if spec.get("provider", "codex") == "codex" else None
    if route and not accept:
        raise store.StateConflict(
            "Native startup instructions may conflict. Review .codex/config.toml and use --accept-startup only if compatible, or use a separate checkout. No dispatcher is replaced."
        )
    repo = discovery.for_seat(repo, alias)
    if repo.partition and target != repo.worktree:
        raise store.StateConflict("Keep an independent seat on its registered checkout.")
    dep = discovery.deployment_for(repo)
    return dict(
        deployment=dep.id if dep else None,
        worktree_key=teams.worktree_key(repo.worktree),
        checkout=str(repo.worktree),
        common=launch.open_target(repo.common_dir),
        target=launch.open_target(target),
        alias=alias,
        provider=spec.get("provider", "codex"),
        route=route,
    )


def _history(identity):
    dep = discovery._registered_deployment(discovery._state_directory(), identity["deployment"])
    with store.connect(dep.directory, dep.id, readonly=True) as db:
        rows = db.execute(
            "SELECT id,retired FROM lineages WHERE alias=? ORDER BY rowid", (identity["alias"],)
        ).fetchall()
        current = next((r for r in store.seats(db) if r["alias"] == identity["alias"]), None)
    if current and current["worktree"] != identity["target"][0]:
        raise store.StateConflict(
            "This alias belongs to a different worktree. Inspect the original seat."
        )
    if current and (current["spec"] or {}).get("provider", "codex") != identity["provider"]:
        raise store.StateConflict("The original seat has a different provider.")
    return store.fingerprint(store.encoded([r[0] for r in rows if r[1]])), opener._generation(
        current
    )


def _check(key, entry, identity):
    if entry["identity"] != identity:
        raise store.StateConflict(
            f"Target changed for {key}. Inspect the original checkout, then unlink and name explicitly."
        )
    prior, generation = _history(identity)
    # An unlaunched shortcut accepts only the first lineage after its immutable
    # retirement watermark, including when another client opened the seat.
    if prior != entry["prior"] or (
        entry["lineage"] and (not generation or generation[0] != entry["lineage"])
    ):
        raise store.StateConflict(
            f"Original lineage retired or unavailable. Inspect it before harness team unlink {key}."
        )
    return generation


def resolve(name):
    key = normalize(name)
    entry = _lookup(index(), key)
    identity = entry["identity"]
    try:
        repo = teams.selected_worktree(identity["deployment"], identity["worktree_key"])
    except (OSError, ValueError, discovery.DiscoveryConflict) as exc:
        raise store.StateConflict(
            f"Stale worktree for {key}. Verify the original registration before unlinking and naming again."
        ) from exc
    compiled = config.compile_portable(
        config.read_config(repo.worktree / ".harness"), project=repo.worktree
    )[0]
    actual = _identity(repo, compiled, identity["alias"], accept=True)
    generation = _check(key, entry, actual)
    return repo, dict(name=key, id=entry["id"], identity=identity, generation=generation)


def links(deployment):
    return [
        dict(
            name=k,
            alias=r["identity"]["alias"],
            worktree_key=r["identity"]["worktree_key"],
            checkout=r["identity"]["checkout"],
            id=r["id"],
        )
        for k, r in sorted(index()["entries"].items())
        if r["identity"]["deployment"] == deployment
    ]


def proposal(repo, alias, action, name, new=None, *, accept=False, compiled=None):
    key = normalize(name)
    data = index()
    entries = data["entries"]
    if action not in ("name", "rename", "unlink"):
        raise ValueError("Choose name, rename or unlink.")
    destination = normalize(new) if action == "rename" else key
    if action == "rename" and destination in entries:
        raise store.StateConflict("Launch name already in use. Choose another name.")
    if action != "name":
        row = _lookup(data, key)
        original = row["identity"]
        if repo is None and action == "unlink":
            return dict(
                action=action, name=key, identity=original, revision=data["revision"], id=row["id"]
            )
        if repo is None:
            repo, _ = resolve(key)
            alias = original["alias"]
        accept = True
    if compiled is None and not discovery.deployment_for(repo):
        raise store.StateConflict(
            "Run harness init in the original checkout before naming its seats."
        )
    compiled = (
        compiled
        or config.compile_portable(
            config.read_config(repo.worktree / ".harness"), project=repo.worktree
        )[0]
    )
    identity = _identity(repo, compiled, alias, accept=accept)
    alias = identity["alias"]
    if action != "name" and original != identity:
        raise store.StateConflict("The selected name belongs to another seat.")
    if key in entries and entries[key]["identity"] != identity:
        raise store.StateConflict(f"Launch name {key} is already in use. Choose another name.")
    if identity["deployment"]:
        for other, r in entries.items():
            target = r["identity"]
            if other != key and (target["deployment"], target["alias"]) == (
                identity["deployment"],
                alias,
            ):
                raise store.StateConflict(
                    f"Seat already named {other}. Use harness team rename or unlink."
                )
    generation = None
    prior = None
    if identity["deployment"]:
        prior, generation = _history(identity)
        if key in entries and action != "unlink":
            _check(key, entries[key], identity)
    spec = compiled["roots"][alias]
    return dict(
        action=action,
        name=key,
        destination=destination,
        identity=identity,
        revision=data["revision"],
        prior=prior,
        generation=generation,
        configuration=compiled["digest"],
        settings=dict(
            role=spec["role"],
            model=spec.get("model"),
            effort=spec.get("effort"),
            provider=identity["provider"],
        ),
        command_line=f"harness team launch {destination}" if action != "unlink" else None,
        unchanged=action == "name" and key in entries,
    )


def _publish(view):
    data = index()
    entries = data["entries"]
    if data["revision"] != view["revision"] or not view["identity"]["deployment"]:
        raise store.StateConflict("Registration changed. Review again.")
    if view.get("unchanged"):
        return view
    if view["action"] == "name":
        gen = view["generation"]
        entry = dict(
            identity=view["identity"], prior=view["prior"], lineage=gen[0] if gen else None
        )
    else:
        from . import refresh

        entry = entries.pop(view["name"])
        identity = entry["identity"]
        directory = discovery._state_directory() / "deployments" / identity["deployment"]
        if directory.exists():
            dep = discovery._registered_deployment(
                discovery._state_directory(), identity["deployment"]
            )
            with store.connect(dep.directory, dep.id, readonly=True) as db:
                row = next((r for r in store.seats(db) if r["alias"] == identity["alias"]), None)
                from . import migration

                receipt = migration.latest(db, identity["alias"])
                if receipt and receipt["phase"] != "withdrawn" and not row:
                    raise store.StateConflict(
                        "Keep the original handoff shortcut. Withdraw preparation before changing it."
                    )
                refresh.guard_reconnect(db, row)
    if view["action"] != "unlink":
        entries[view["destination"]] = {**entry, "id": secrets.token_hex(16)}
    data["revision"] += 1
    opener._write(discovery._state_directory() / "launch-names.json", data)
    return {**view, "revision": data["revision"]}


def apply(repo, view):
    with lock(repo):
        target = view["identity"]
        fresh = proposal(
            repo,
            target["alias"],
            view["action"],
            view["name"],
            view.get("destination"),
            accept=bool(target["route"]),
        )
        if fresh != view:
            raise store.StateConflict("Launch-name review changed. Review again.")
        return _publish(fresh)


def setup(repo, args, desired, install):
    compiled = config.compile_portable(desired, project=repo.worktree)[0]

    def plan():
        return proposal(
            repo, args.seat, "name", args.name, accept=args.accept_startup, compiled=compiled
        )

    if args.dry_run:
        return {**install(), "shortcut": plan()}
    with lock(repo):
        before = plan()
        result = install()
        after = proposal(repo, args.seat, "name", args.name, accept=args.accept_startup)
        if (
            before["configuration"] != after["configuration"]
            or {**before["identity"], "deployment": result["deployment"]} != after["identity"]
        ):
            raise store.StateConflict("Setup changed. Verify the checkout and repeat naming.")
        return {**result, "shortcut": _publish(after)}


def guard(repo, alias, proof, decision):
    current, now = resolve(proof["name"])
    if (
        current.worktree != repo.worktree
        or now != proof
        or now["identity"]["alias"] != alias
        or decision["generation"] != now["generation"]
        or decision["target"] != now["identity"]["target"]
    ):
        raise store.StateConflict("The named terminal changed. Review its status again.")


def adopted(repo, proof, binding):
    """Remember the first confirmed writer. Never resurrect an unlinked shortcut."""
    with lock(repo):
        data = index()
        entry = data["entries"].get(proof["name"])
        if not entry or entry["id"] != proof["id"] or entry["lineage"]:
            return
        generation = _check(proof["name"], entry, proof["identity"])
        if generation != [binding[k] for k in ("lineage", "epoch", "thread")]:
            raise store.StateConflict("The newly bound writer changed. Inspect the original seat.")
        entry["lineage"] = generation[0]
        data["revision"] += 1
        opener._write(discovery._state_directory() / "launch-names.json", data)


def inspect(name, *, strict=False, detached=False):
    repo, proof = resolve(name)
    alias = proof["identity"]["alias"]
    if strict and (not proof["generation"] or not proof["generation"][2]):
        raise store.StateConflict(
            "No verified original root to resume. Inspect team status and use team launch for first use."
        )
    pin = opener.describe_terminal(repo, alias, operator_preview=True, detached_only=detached)
    guard(repo, alias, proof, pin)
    if strict and pin["action"] not in ("reattach", "resume"):
        raise store.StateConflict("Exact resume is unavailable. Inspect the original owner.")
    return repo, proof, pin


def status(name):
    key = normalize(name)
    target = _lookup(index(), key)["identity"]
    result = dict(name=key, identity=target, action="held")
    try:
        repo, proof = resolve(key)
        result.update(
            generation=proof["generation"],
            seat=launch.roster(repo, recover_status=True, seat=target["alias"])["seat"],
        )
        from . import migration

        dep = discovery.deployment_for(repo)
        with store.connect(dep.directory, dep.id, readonly=True) as db:
            if repo.partition:
                from . import jobs

                result["independent"] = True
                result["jobs"] = jobs.list_jobs(db, target["alias"])
            if mapping := migration.latest(db, target["alias"]):
                result["migration"] = {"phase": mapping["phase"], "review": mapping["review"]}
        if proof["generation"]:
            from . import refresh

            dep = discovery.deployment_for(repo)
            with store.connect(dep.directory, dep.id, readonly=True) as db:
                operation = refresh.latest(db, proof["generation"][0])
                if operation:
                    result["refresh"] = refresh.project(operation, db)
        _, checked, pin = inspect(key)
        if proof != checked or target != proof["identity"]:
            raise store.StateConflict("Shortcut changed. Refresh status.")
        result.update(summary(pin))
    except (
        ValueError,
        OSError,
        store.StateConflict,
        store.UnresolvedEffect,
        launch.LaunchUnavailable,
        discovery.DiscoveryConflict,
        sqlite3.Error,
    ) as exc:
        result["blocker"] = str(exc)
        if "Admission pending" in str(exc):
            result["pending_command"] = f"harness team launch {key} --pending"
    return result


def summary(pin):
    return {
        k: pin[k]
        for k in (
            "action",
            "generation",
            "settings",
            "candidate_build",
            "running_build",
            "fallback_build",
            "retained_reason",
            "provider_evidence",
            "domain_revision",
        )
        if k in pin
    }


def describe(view):
    target = view["identity"]
    label = view.get("name", "")
    action = view["action"]
    lines = [f"{label} · {target['alias']} · {action}", f"  {target['target'][0]}"]
    if view.get("independent"):
        lines.append("  Independent registration, outside lane scheduling")
    if "migration" in view:
        lines.append(f"  Handoff {view['migration']['phase']} · {view['migration']['review']}")
    for item in view.get("jobs", []):
        lines.append(f"  {item['id']} · {item['state']} · {item['next_action']}")
    if target["checkout"] != target["target"][0]:
        lines.append(f"  Configured in {target['checkout']}")
    if target["route"]:
        lines.append("  Existing native startup instructions retained.")
    if seat := view.get("seat"):
        lines.append(
            f"  {seat['phase']} · {seat['binding']} · {seat['provider']} · {seat['model']} / {seat['effort']}"
        )
        for slot, state in seat.get("startup_slots", {}).items():
            lines.append(
                f"  Startup {slot} · {state['ready']} ({state['observed']}/{state['count']})"
            )
        if seat.get("next_action"):
            lines.append("  " + seat["next_action"])
        if prefs := seat.get("terminal_preferences"):
            lines.append("  " + prefs["summary"])
    if generation := view.get("generation"):
        lines.append(f"  {generation[0]} · epoch {generation[1]} · {generation[2] or 'unbound'}")
    for key, value in (view.get("settings") or {}).items():
        if key == "WAIT" and view.get("seat", {}).get("wait_policy"):
            continue
        lines.append(f"  {key} · {value}")
    if reason := view.get("blocker"):
        lines.append("  " + reason)
        if pending := view.get("pending_command"):
            lines.append("  " + pending)
    elif action != "unlink":
        lines.append(
            "  "
            + (
                view.get("command_line")
                or f"harness team {'resume' if action in ('reattach', 'resume') else 'launch'} {label}"
            )
        )
    if wait := view.get("seat", {}).get("wait_policy"):
        lines.append(wait["summary"])
    if lanes := view.get("seat", {}).get("coordination"):
        lines.append(lanes["summary"])
    if family := view.get("seat", {}).get("family"):
        lines.append(family["summary"])
    return "\n".join(lines)


def render(payload):
    for key in ("migration", "sidecar", "controller", "custody", "bridge"):
        if key in payload:
            print(json.dumps(payload[key], indent=2))
            return
    if "refresh" in payload:
        from . import refresh

        print(refresh.describe(payload["refresh"]))
        return
    if "shortcuts" in payload:
        rows = payload["shortcuts"]
        if not rows:
            print(
                "No launch names yet. Run harness team name NAME --seat SEAT in a registered checkout."
            )
        for row in rows:
            print(describe(row))
        return
    if payload.get("dry_run"):
        print("Preview only")
    view = payload.get("shortcut", payload.get("result", {}))
    if "identity" in view:
        print(describe(view))
        if view.get("refresh"):
            from . import refresh

            print(refresh.describe(view["refresh"]))
    if payload.get("message"):
        print(payload["message"])
    if payload.get("terminal", {}).get("detached"):
        print("Terminal requested. Check team status for native binding and child readiness.")


def register(commands, output_flag):
    team = commands.add_parser("team", help="manage private launch names")
    actions = team.add_subparsers(dest="action", required=True)
    from .bridge_gateway import options
    from .custody_gateway import ACTIONS

    for op in ("peer", "notify"):
        shortcut = actions.add_parser(op, help="Use the original owner's private bridge")
        shortcut.add_argument("name")
        options(shortcut, op)
        output_flag(shortcut)

    custody = actions.add_parser("custody", help="Inspect or transfer an existing native family")
    custody.add_argument("name")
    endpoint = custody.add_mutually_exclusive_group()
    endpoint.add_argument("--gateway", type=Path, help="Private socket of the original owner")
    endpoint.add_argument(
        "--owner-fd", type=int, help="Connected Unix socket inherited from the original owner"
    )
    decision = custody.add_mutually_exclusive_group()
    decision.add_argument("--status", action="store_true", help="Last durable receipt only")
    for operation in ACTIONS:
        decision.add_argument(
            "--" + operation, metavar="REVIEW" if operation in ("prepare", "resume") else "RECEIPT"
        )
    output_flag(custody)
    controller = actions.add_parser(
        "controller", help="Pin a private process controller for one managed handoff"
    )
    controller.add_argument("name")
    controller.add_argument("--file", type=Path, required=True)
    controller.add_argument("--confirm", metavar="REVIEW")
    output_flag(controller)
    side = actions.add_parser("sidecar", help="Register an unused seat independently")
    side.add_argument("seat")
    side.add_argument("--confirm", metavar="REVIEW")
    output_flag(side)
    migration = actions.add_parser(
        "migration", help="Compare private handoff references or record a cutover decision"
    )
    migration.add_argument("name")
    migration.add_argument("--file", type=Path)
    choice = migration.add_mutually_exclusive_group()
    for action in ("prepare", "activate", "withdraw", "reconcile"):
        choice.add_argument("--" + action, metavar="TICKET")
    output_flag(migration)
    for op in (
        "list",
        "status",
        "name",
        "rename",
        "unlink",
        "preview",
        "launch",
        "resume",
        "refresh",
        "family",
    ):
        parser = actions.add_parser(op)
        if op != "list":
            parser.add_argument("name")
        if op == "family":
            parser.add_argument("--mode", choices=("optional", "exceptional", "off"), required=True)
            parser.add_argument("--transfer", action="store_true")
            parser.add_argument("--next-task", action="store_true")
        if op == "refresh":
            choice = parser.add_mutually_exclusive_group()
            choice.add_argument("--status", action="store_true")
            for key in ("request", "confirm", "cancel"):
                choice.add_argument("--" + key, metavar="TICKET")
        if op == "rename":
            parser.add_argument("new")
        if op == "name":
            parser.add_argument("--seat")
            parser.add_argument("--accept-startup", action="store_true")
        if op in ("launch", "resume"):
            if op == "resume":
                options(parser, op)
            modes = parser.add_mutually_exclusive_group()
            if op == "launch":
                modes.add_argument(
                    "--pending",
                    action="store_true",
                    help="continue a detached pre-admission opening",
                )
            modes.add_argument("--detach", action="store_true")
            modes.add_argument("--foreground", action="store_true")
        if op not in ("list", "status"):
            parser.add_argument("--dry-run", action="store_true")
        output_flag(parser)


def dispatch(args):
    if args.action in ("peer", "notify") or (
        args.action == "resume"
        and (
            getattr(args, "preview", False)
            or any(
                getattr(args, k, None) is not None
                for k in ("m", "id", "owner_fd", "expires", "confirm")
            )
        )
    ):
        from . import bridge_gateway

        return bridge_gateway.dispatch(args)
    if args.action == "custody":
        from . import custody_gateway

        return custody_gateway.dispatch(args)
    if args.action == "controller":
        from . import process_lease

        return {"controller": process_lease.configure(args.name, args.file, args.confirm)}
    if args.action in ("sidecar", "migration"):
        from . import migration

        if args.action == "sidecar":
            return {"sidecar": migration.sidecar(args.seat, args.confirm)}
        action = next(
            (
                k
                for k in ("prepare", "activate", "withdraw", "reconcile")
                if getattr(args, k) is not None
            ),
            None,
        )
        return {
            "migration": migration.inspect(
                args.name, args.file, action, getattr(args, action) if action else None
            )
        }
    if args.action == "family":
        from . import family

        return family.configure(args)
    if args.action == "refresh":
        from . import refresh

        return refresh.dispatch(args)
    if args.action == "list":
        return {"shortcuts": [status(k) for k in sorted(index()["entries"])]}
    if args.action == "status":
        return {"shortcut": status(args.name)}
    if args.action in ("name", "rename", "unlink"):
        repo = discovery.discover(Path.cwd()) if args.action == "name" else None
        view = proposal(
            repo,
            getattr(args, "seat", None),
            args.action,
            args.name,
            getattr(args, "new", None),
            accept=getattr(args, "accept_startup", False),
        )
        if args.dry_run:
            return {"shortcut": view, "dry_run": True}
        if sys.stdin.isatty() and sys.stdout.isatty() and not getattr(args, "json", False):
            print(describe(view))
            if input("Save this shortcut change? [y/N] ").strip().lower() != "y":
                return {"message": "Cancelled. No shortcut changed."}
        return {"shortcut": apply(repo, view)}
    if getattr(args, "pending", False):
        repo, proof = resolve(args.name)
        return opener.pending(
            repo, proof["identity"]["alias"], dry_run=args.dry_run, shortcut=proof
        )
    repo, proof, pin = inspect(
        args.name, strict=args.action == "resume", detached=getattr(args, "detach", False)
    )
    info = dict(name=proof["name"], identity=proof["identity"], **summary(pin))
    if args.dry_run or args.action == "preview":
        return {"result": info, "dry_run": True}
    result = opener.open_terminal(
        repo, pin["alias"], foreground=args.foreground, detach=args.detach, named=(proof, pin)
    )
    return {**result, "result": info}
