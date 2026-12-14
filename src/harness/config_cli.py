"""Operator command registration and configuration editing."""

import json

from .actor import require_actor
from .config import PROVIDERS, compile_portable, read_config, seat_provider
from .discovery import deployment_for, discover
from .install import InstallConflict


def register(commands, roles, roots, output_flag):
    from . import root_settings

    root_settings.register(roots, output_flag)
    branch = roots.add_parser("branch", help="fork a managed root at a completed turn")
    branch.add_argument("name", help="source seat")
    branch.add_argument("--as", dest="destination", required=True, help="new seat name")
    branch.add_argument("--at", help="inclusive source turn (defaults to latest completed)")
    branch.add_argument("--role", help="configured destination root role")
    branch.add_argument("--worktree", help="existing destination worktree in the same deployment")
    branch.add_argument("--dry-run", action="store_true", help="preview the resolved cutoff")
    branch.add_argument(
        "--no-launch", action="store_true", help="leave the new seat pending adoption"
    )
    branch.add_argument("--recover", action="store_true", help="reconcile the reserved fork")
    branch.add_argument("--candidate", help="native thread ID to check during recovery")
    output_flag(branch)

    def edit(subparsers, action):
        p = subparsers.add_parser(action)
        p.add_argument("name")
        p.add_argument("--dry-run", action="store_true")
        output_flag(p)
        return p

    create = edit(roles, "create")
    create.add_argument("--from", dest="base", required=True)
    edit(roles, "edit")
    role = edit(roles, "set")
    role.add_argument("--model")
    role.add_argument("--effort")
    role.add_argument("--duties", nargs="+")
    save = roles.add_parser("save")
    save.add_argument("name")
    save.add_argument("--as", dest="as_name", required=True)
    output_flag(save)
    imp = edit(roles, "import")
    imp.add_argument("--apply", action="store_true", help="apply the previewed pinned role")
    named = roles.add_parser("slot").add_subparsers(dest="slot_action", required=True)
    for action in ("add", "set", "remove", "list"):
        slot = edit(named, action)
        if action != "list":
            slot.add_argument("slot")
        if action in {"add", "set"}:
            slot.add_argument("--role", required=action == "add")
            slot.add_argument(
                "--on", choices=["startup", "demand"], default="demand" if action == "add" else None
            )
            slot.add_argument("--count", type=int)
    handler = edit(
        roles.add_parser("mail").add_subparsers(dest="mail_action", required=True), "set"
    )
    handler.add_argument("--primary", required=True)
    handler.add_argument("--fallback", action="append", default=[])
    for action in ("add", "set", "unset"):
        seat = edit(roots, action)
        if action == "unset":
            seat.add_argument(
                "fields",
                choices=["provider", "model", "effort", "service_tier", "worktree", "max_children"],
                nargs="+",
            )
        else:
            seat.add_argument("--role", required=action == "add")
            seat.add_argument("--provider", choices=PROVIDERS, help="CLI adapter for the seat")
            seat.add_argument("--worktree")
            seat.add_argument("--model")
            seat.add_argument("--effort")
            if action == "add":
                seat.add_argument("--new-lineage", action="store_true")
    route = commands.add_parser("route").add_subparsers(dest="action", required=True)
    for action in ("allow", "revoke"):
        p = route.add_parser(action)
        p.add_argument("source")
        p.add_argument("target")
        output_flag(p)
    team = (
        commands.add_parser("template")
        .add_subparsers(dest="action", required=True)
        .add_parser("save")
    )
    team.add_argument("name")
    output_flag(team)
    children = commands.add_parser("child").add_subparsers(dest="action", required=True)
    child = children.add_parser("request")
    child.add_argument("name")
    output_flag(child)
    packet = children.add_parser(
        "instructions", help="read a verified slot assignment for its native parent"
    )
    packet.add_argument("--seat", required=True)
    packet.add_argument("--slot", required=True)
    output_flag(packet)


def run(repo, args, *, native=None):
    from . import edits, launch, library, mail, slots, store

    project = repo.worktree
    deploy = deployment_for(repo)
    if args.command == "child" and args.action == "instructions":
        return launch.child_instructions(repo, args.seat, args.slot)
    if args.command == "child":
        root = native.actor() if native else require_actor()
        if not deploy:
            raise store.StateConflict("Register the actor deployment first.")
        with store.connect(deploy.directory, deploy.id) as db:
            return {"result": slots.request(db, root, args.name)}
    if args.command == "route":
        if not deploy:
            raise store.StateConflict("Register the deployment before binding a directional grant.")
        with store.connect(deploy.directory, deploy.id) as db:
            return {
                "result": mail.grant_lineages(
                    db, args.source, args.target, allowed=args.action == "allow"
                )
            }
    if args.command == "template":
        return {"result": library.save_template(repo, read_config(project / ".harness"), args.name)}
    if args.command == "role":
        if args.action == "save":
            return {
                "result": library.save_role(
                    repo,
                    read_config(project / ".harness"),
                    args.name,
                    args.as_name,
                )
            }
        if args.action == "import":
            return edits.apply(
                project,
                lambda f: library.import_role(repo, f, args.name),
                dry_run=args.dry_run or not args.apply,
                pin=args.name,
            )
        if args.action == "edit":
            return edits.edit_instructions(project, args)
        if args.action == "slot" and args.slot_action == "list":
            role = compile_portable(read_config(project / ".harness"), project=project)[0][
                "roles"
            ].get(args.name)
            if not role or role["kind"] != "root":
                raise ValueError("Choose a configured root role.")
            return {"result": role["slots"]}
    if args.command == "root":
        if args.action == "settings":
            from . import root_settings

            return root_settings.run(repo, args)
        if args.action == "branch":
            from .forks import branch

            return branch(repo, args)
        if getattr(args, "new_lineage", False):
            if not deploy:
                raise InstallConflict("No retired seat in this deployment.")
            with store.connect(deploy.directory, deploy.id, readonly=True) as db:
                rows = list(db.execute("SELECT retired FROM lineages WHERE alias=?", (args.name,)))
                if not rows or not all(r["retired"] for r in rows):
                    raise InstallConflict("A new lineage requires the previous seat to be retired.")
        if getattr(args, "worktree", None):
            path = (project / args.worktree).resolve(strict=True)
            selected = discover(path)
            if selected.worktree != path or selected.common_dir != repo.common_dir:
                raise store.StateConflict("Select an existing worktree in the same deployment.")

    provider_edit = args.command == "root" and (
        args.action == "add"
        or getattr(args, "provider", None) is not None
        or "provider" in getattr(args, "fields", ())
    )

    def transform(files):
        proposed = edits.modify(files, args)
        if provider_edit and deploy and not getattr(args, "new_lineage", False):
            provider, _ = seat_provider(proposed, args.name)
            with store.connect(deploy.directory, deploy.id, readonly=True) as db:
                row = db.execute(
                    """SELECT s.spec FROM lineages l LEFT JOIN launch_intents i
                    ON i.lineage=l.id AND i.epoch=l.epoch
                    LEFT JOIN launch_specs s ON s.intent=i.id WHERE l.alias=?
                    ORDER BY l.rowid DESC LIMIT 1""",
                    (args.name,),
                ).fetchone()
            if row is not None:
                spec = json.loads(row["spec"] or "{}")
                if not isinstance(spec, dict) or spec.get("provider", "codex") not in PROVIDERS:
                    raise InstallConflict("The seat's recorded provider cannot be verified.")
                if provider != spec.get("provider", "codex"):
                    raise InstallConflict(
                        "Changing the recorded provider requires a retired seat and --new-lineage."
                    )
        return proposed

    return edits.apply(project, transform, dry_run=args.dry_run)
