"""Command-line interface for Harness."""

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

from . import (
    __version__,
    config_cli,
    host,
    launch,
    library,
    maintenance,
    named,
    retention,
    store,
    teams,
    terminal_settings,
)
from .actor import ACTOR_MODE, ActorUnavailable, JobUnavailable, require_actor
from .config import PROVIDERS, compile_portable, read_config
from .discovery import DiscoveryConflict, deployment_for, discover, rebind_deployment
from .install import InstallConflict, install, read_lock

EXIT = {"ok": 0, "validation": 2, "conflict": 3, "unavailable": 4, "unresolved": 5}


class CommandParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(f"{self.prog}: {message}")


def output_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="emit machine-readable schema 1",
    )


def _register_status(commands) -> None:
    status = commands.add_parser("status", help="read the local deployment and reservation state")
    status.add_argument("seat", nargs="?", help="inspect one seat and its startup slots")
    output_flag(status)


def parser(*, status_only: bool = False) -> argparse.ArgumentParser:
    cli = CommandParser(
        prog="harness", description="Manage a local team of interactive CLI sessions."
    )
    cli.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    output_flag(cli)
    commands = cli.add_subparsers(dest="command", required=True)
    if status_only:
        _register_status(commands)
        return cli
    access = commands.add_parser("access", help="review and save repository access for a seat")
    access_actions = access.add_subparsers(dest="action", required=True)
    for op in ("status", "preview", "reset", "apply", "cancel"):
        p = access_actions.add_parser(op)
        p.add_argument("alias")
        if op == "preview":
            from .repository_access import MODES

            p.add_argument("mode", choices=(*MODES, "adopt"))
            p.add_argument("--github-git", action="store_true")
            p.add_argument("--github-api", action="store_true")
        if op in ("apply", "cancel"):
            p.add_argument("ticket")
        output_flag(p)
    domains_parser = commands.add_parser(
        "domains", help="inspect or edit private team network domains"
    )
    domain_actions = domains_parser.add_subparsers(dest="action", required=True)
    for operation in ("list", "add", "remove", "confirm", "cancel"):
        entry = domain_actions.add_parser(operation)
        if operation != "list":
            entry.add_argument(
                "value", metavar="HOST" if operation in ("add", "remove") else "TICKET"
            )
        output_flag(entry)
    permission = commands.add_parser(
        "permissions", help="inspect or select a managed seat's permission profile"
    )
    profiles = permission.add_subparsers(dest="action", required=True)
    for mode in ("status", "development", "workspace-write", "read-only"):
        profile = profiles.add_parser(mode)
        profile.add_argument("alias")
        output_flag(profile)
    init = commands.add_parser("init", help="preview or install portable team configuration")
    init.add_argument("--template", help="bundled or saved team template")
    init.add_argument(
        "--dry-run", action="store_true", help="show planned changes without writing files"
    )
    init.add_argument("--name")
    init.add_argument("--seat")
    init.add_argument("--accept-startup", action="store_true")
    named.register(commands, output_flag)
    output_flag(init)
    rebind = commands.add_parser("rebind", help="verify a moved Git common directory")
    rebind.add_argument("--from", dest="previous_common_dir", type=Path, required=True)
    rebind.add_argument("--deployment", required=True, help="previously registered deployment ID")
    output_flag(rebind)
    role = commands.add_parser("role", help="inspect team roles")
    output_flag(role)
    roles = role.add_subparsers(dest="action", required=True)
    listing = roles.add_parser("list", help="list the roles declared by this worktree")
    output_flag(listing)
    roots = commands.add_parser("root", help="inspect team seats and their retired lineages")
    output_flag(roots)
    root_commands = roots.add_subparsers(dest="action", required=True)
    root_list = root_commands.add_parser("list", help="list the configured seats")
    root_visibility = root_list.add_mutually_exclusive_group()
    root_visibility.add_argument(
        "--retired", action="store_true", help="list visible retired lineages"
    )
    root_visibility.add_argument(
        "--archived", action="store_true", help="list archived retired lineages"
    )
    output_flag(root_list)
    for action, help_text in (
        ("show", "inspect a retired lineage by ID"),
        ("archive", "hide a retired lineage from the visible list"),
        ("unarchive", "return a retired lineage to the visible list"),
    ):
        history = root_commands.add_parser(action, help=help_text)
        history.add_argument("lineage", metavar="LINEAGE", help="exact retired lineage ID")
        output_flag(history)
    start = commands.add_parser("launch", help="start a seat in this interactive terminal")
    start.add_argument("alias")
    start.add_argument("--dry-run", action="store_true", help="preview resolved settings and argv")
    start.add_argument("--model")
    start.add_argument("--effort")
    start.add_argument(
        "--development",
        action="store_true",
        help="opt in to local development permissions on a dedicated clone",
    )
    start.add_argument(
        "--managed",
        action="store_true",
        help="use the managed Codex terminal with authenticated root mail (macOS)",
    )
    start.add_argument(
        "--workspace-write",
        action="store_true",
        help="opt into workspace writes for this new managed generation",
    )
    start.add_argument(
        "--delegate-mail",
        action="store_true",
        help="allow an enrolled startup mail handler to read and acknowledge assigned claims",
    )
    start.add_argument(
        "--automatic-return",
        action="store_true",
        help="enroll the managed reviewer for one-shot original-job returns",
    )
    graph_modes = start.add_mutually_exclusive_group()
    graph_modes.add_argument("--graph-mode", choices=("auto", "off", "participant", "coordinator"))
    graph_modes.add_argument(
        "--graph",
        action="store_true",
        help="enable the pinned private graph handler for this managed generation",
    )
    output_flag(start)
    _register_status(commands)
    usage = commands.add_parser("usage", help="inspect opt-in native token usage coverage")
    usage.set_defaults(usage_action="report")
    usage.add_argument("--seat", help="show usage for one configured seat")
    usage_actions = usage.add_subparsers(dest="usage_action")
    usage_enable = usage_actions.add_parser("enable", help="start recording native usage events")
    usage_enable.add_argument("--retention-days", type=int)
    usage_enable.add_argument("--max-threads", type=int)
    output_flag(usage_enable)
    usage_disable = usage_actions.add_parser("disable", help="stop recording native usage events")
    output_flag(usage_disable)
    usage_dashboard = usage_actions.add_parser(
        "dashboard", help="write an offline HTML report for this deployment"
    )
    usage_dashboard.add_argument("--to", type=Path, required=True, help="new HTML file to create")
    usage_dashboard.add_argument("--seat", help="limit every worktree report to one seat")
    usage_dashboard.add_argument(
        "--compare-worktree",
        type=Path,
        action="append",
        default=[],
        help="explicit registered worktree to compare; may be repeated up to eight times",
    )
    usage_dashboard.add_argument(
        "--open", action="store_true", help="open the saved local file in a browser"
    )
    output_flag(usage_dashboard)
    output_flag(usage)
    from . import graph_cli, terminal_open

    graph_cli.register(commands, output_flag)
    terminal_open.register(commands, output_flag)
    team = commands.add_parser("teams", help="inspect all locally registered teams")
    output_flag(team)
    team_actions = team.add_subparsers(dest="teams_action")
    team_usage = team_actions.add_parser("usage", help="read Usage for a registered deployment")
    team_usage.add_argument("--deployment", required=True, help="exact deployment ID from Teams")
    team_usage.add_argument("--seat", help="show retained Usage for one seat alias")
    team_usage.set_defaults(action="usage")
    output_flag(team_usage)
    control = team_actions.add_parser(
        "control", help="serve private terminal confirmations over stdio"
    )
    control.add_argument(
        "--stdio", action="store_true", required=True, help="use this process's input and output"
    )
    dashboard = team_actions.add_parser("dashboard", help="serve the local Teams and Usage pages")
    dashboard.add_argument(
        "--open", action="store_true", help="open the local dashboard in your browser"
    )

    dashboard.add_argument("--read-only", action="store_true", help="serve status and usage only")

    doctor = commands.add_parser("doctor", help="inspect local CLI hosts and capabilities")
    doctor.add_argument("--provider", choices=PROVIDERS, help="inspect this CLI host")
    doctor.add_argument(
        "--host", action="store_true", help="inspect the local host and installed binary"
    )
    output_flag(doctor)
    doctor.add_argument(
        "--migrate", action="store_true", help="upgrade the registered private ledger"
    )
    doctor.add_argument(
        "--ledger", action="store_true", help="inspect held work in this deployment"
    )
    doctor.add_argument(
        "--self-test",
        action="store_true",
        help="exercise the installed CLI in two disposable terminals using a fixture host",
    )
    save = commands.add_parser("backup", help="snapshot the private deployment and portable files")
    save.add_argument("--to", type=Path, required=True)
    output_flag(save)
    restore = commands.add_parser(
        "restore", help="verify and restore a snapshot for isolated inspection"
    )
    restore.add_argument("snapshot", type=Path)
    restore.add_argument("--to", type=Path, required=True)
    output_flag(restore)
    recovery = commands.add_parser("recovery").add_subparsers(dest="action", required=True)
    opening = recovery.add_parser("opening", help="reconcile a settled historical frontend attempt")
    opening.add_argument("alias")
    opening.add_argument("--evidence", type=Path, required=True)
    opening.add_argument("--sha256", required=True)
    opening.add_argument("--apply", action="store_true")
    output_flag(opening)
    for name in ("inspect", "compare"):
        check = recovery.add_parser(name)
        check.add_argument("snapshot", type=Path)
        output_flag(check)
    retention_cli = commands.add_parser("retention").add_subparsers(dest="action", required=True)
    for name in ("pin", "unpin"):
        pin = retention_cli.add_parser(name)
        pin.add_argument("message_id")
        pin.add_argument("--reason", required=True)
        output_flag(pin)
    compact = commands.add_parser(
        "compact", help="preview retired mail payloads eligible for cleanup"
    )
    compact.add_argument("--apply", action="store_true")
    compact.add_argument("--grace-days", type=int, default=30)
    output_flag(compact)
    from . import lanes

    lanes.register(commands, output_flag)
    peers = commands.add_parser("peers", help="inspect registered peers and directional routes")
    peers.add_argument("--from", dest="source", help="show routes from a specific seat")
    peers.add_argument("--to", dest="target", help="inspect a recorded route with --from")
    output_flag(peers)
    peers.add_argument("--team", help="Select a named source for link administration")
    peer_commands = peers.add_subparsers(dest="action")
    link = peer_commands.add_parser("link", help="grant one direction between two managed teams")
    link.add_argument("--source-lineage", required=True)
    link.add_argument("--source-epoch", required=True, type=int)
    link.add_argument("--target-deployment", required=True)
    link.add_argument("--target-lineage", required=True)
    link.add_argument("--target-epoch", required=True, type=int)
    output_flag(link)
    links = peer_commands.add_parser("links", help="inspect this deployment's cross-team grants")
    output_flag(links)
    unlink = peer_commands.add_parser("unlink", help="revoke an exact cross-team grant")
    unlink.add_argument("link_id")
    output_flag(unlink)
    send = (
        commands.add_parser("mail", help="publish authenticated peer work")
        .add_subparsers(dest="action", required=True)
        .add_parser("send")
    )
    send.add_argument("--to", required=True)
    send.add_argument("--kind", required=True)
    send.add_argument("--file", required=True, type=Path)
    send.add_argument("--id")
    send.add_argument("--reply-to")
    output_flag(send)
    box = commands.add_parser("inbox", help="inspect and process peer work").add_subparsers(
        dest="action", required=True
    )
    listing = box.add_parser("list", help="inspect envelope metadata")
    listing.add_argument("alias", nargs="?")
    listing.add_argument("--limit", type=int, default=100)
    output_flag(listing)
    for action, key in (("claim", "message_id"), ("ack", "claim_id")):
        mutation = box.add_parser(action)
        mutation.add_argument(key)
        if action == "ack":
            mutation.add_argument(
                "--disposition", choices=("handled", "declined", "held"), default="handled"
            )
        output_flag(mutation)
    for action in ("park", "resume", "refresh", "retire"):
        lifecycle_command = commands.add_parser(action, help=f"{action} a verified native seat")
        lifecycle_command.add_argument("alias")
        if action == "resume":
            lifecycle_command.add_argument(
                "--model", help="explicit replacement for an unavailable managed root model"
            )
            lifecycle_command.add_argument("--effort", choices=terminal_settings.EFFORTS)
            lifecycle_command.add_argument("--tier", choices=("default", "priority", "inherit"))
            lifecycle_command.add_argument(
                "--managed", action="store_true", help="reconnect an opted-in managed terminal"
            )
            lifecycle_command.add_argument(
                "--prompt", help="first operator turn on managed reconnect"
            )
        output_flag(lifecycle_command)
    handoff = (
        commands.add_parser("handoff", help="prepare a generation handoff")
        .add_subparsers(dest="action", required=True)
        .add_parser("prepare")
    )
    handoff.add_argument("--summary")
    handoff.add_argument("--next-decision")
    output_flag(handoff)
    timeline = (
        commands.add_parser("lineage", help="inspect lineage assignments and transitions")
        .add_subparsers(dest="action", required=True)
        .add_parser("history")
    )
    timeline.add_argument("alias")
    output_flag(timeline)
    workloads = commands.add_parser("jobs", help="inspect registered workloads")
    workloads.add_argument("alias", nargs="?")
    output_flag(workloads)
    operations = commands.add_parser(
        "job", help="inspect or operate an owned workload"
    ).add_subparsers(dest="action", required=True)
    for action in ("status", "result", "cancel", "start"):
        operation = operations.add_parser(action)
        output_flag(operation)
        if action == "start":
            operation.add_argument("argv", nargs=argparse.REMAINDER)
        else:
            operation.add_argument("job_id")
    config_cli.register(commands, roles, root_commands, output_flag)
    return cli


def initialize(repo, args, *, review=None):
    project = repo.worktree
    from . import mail

    lock = read_lock(project / ".harness")
    template = args.template or lock.get("template", "small-team")
    files = None
    if "@" in template:
        files = (
            {k: v["text"] for k, v in lock["files"].items()}
            if lock.get("template") == template
            else library.template_files(repo, template)
        )

    def perform():
        deploy = deployment_for(repo)
        result = install(
            project,
            template,
            dry_run=args.dry_run,
            files=files,
            **({"review": review} if review is not None else {}),
        )
        routes = result.pop("approved_routes")
        if not args.dry_run:
            deploy = deployment_for(repo, create=True)
            store.initialize(deploy.directory, deploy.id)
            with store.connect(deploy.directory, deploy.id) as db:
                mail.approve_roles(db, routes)
        return {
            **result,
            "deployment": deploy.id if deploy else None,
            "revision": {"algorithm": repo.object_format, "commit": repo.commit},
            "actor_mode": ACTOR_MODE,
        }

    if args.name is not None:
        from .config import preset_files

        desired = (
            {k: v["text"] for k, v in lock["files"].items()}
            if lock.get("customized") and lock.get("template") == template
            else files
            if files is not None
            else preset_files(template)
        )
        return named.setup(repo, args, desired, perform)
    if args.seat or args.accept_startup:
        raise ValueError("Use --name to select a launch shortcut.")
    return perform()


def dispatch(args: argparse.Namespace, *, native=None) -> dict:
    if args.command == "access":
        from . import repository_access as service

        repo = discover(Path.cwd())
        from .discovery import for_seat

        repo = for_seat(repo, args.alias)
        if args.action == "status":
            return service.inspect(repo, args.alias)
        if args.action in ("apply", "cancel"):
            return service.finish(repo, args.alias, args.ticket, cancel=args.action == "cancel")
        names = [
            h
            for h, k in zip(service.HOSTS, ("github_git", "github_api"))
            if getattr(args, k, False)
        ]
        return service.preview(repo, args.alias, getattr(args, "mode", "reset"), names)
    if args.command == "domains":
        from . import domains

        repo = discover(Path.cwd())
        if args.action == "list":
            return domains.inspect(repo)
        if args.action in ("add", "remove"):
            return domains.preview(repo, args.action, args.value)
        return domains.finish(repo, args.value, cancel=args.action == "cancel")
    if args.command == "team":
        return named.dispatch(args)
    if args.command == "open":
        from . import terminal_open

        return terminal_open.dispatch(args)
    if args.command == "teams":
        if args.teams_action == "usage":
            return teams.usage_report(args.deployment, seat=args.seat)
        if args.teams_action == "dashboard":
            from . import teams_dashboard

            teams_dashboard.serve(open_browser=args.open, controls=not args.read_only)
            return {}
        return {"teams": teams.inventory()}
    if (
        args.command == "doctor"
        and args.provider
        and (args.self_test or args.ledger or args.migrate)
    ):
        raise ValueError("--provider selects a host check. Run other doctor checks separately.")
    if args.command == "doctor" and args.self_test:
        if args.ledger or args.host or args.migrate:
            raise ValueError("Run doctor --self-test separately from host and ledger checks.")
        if os.name != "posix":
            raise launch.LaunchUnavailable(
                "The terminal self-test requires POSIX pseudo-terminals."
            )
        from . import self_test

        return {"self_test": self_test.run()}
    if args.command == "restore":
        return {"result": maintenance.restore(args.snapshot, args.to)}
    if args.command == "recovery" and args.action == "opening":
        from .discovery import for_seat
        from .opening_recovery import reconcile

        return {
            "result": reconcile(
                for_seat(discover(Path.cwd()), args.alias),
                args.alias,
                args.evidence,
                args.sha256,
                args.apply,
            )
        }
    if args.command == "recovery" and args.action == "inspect":
        meta = maintenance.inspect_snapshot(args.snapshot)
        return {
            "result": {
                k: meta[k]
                for k in (
                    "deployment",
                    "schema_version",
                    "git_revision",
                    "harness_version",
                    "runtime_sha256",
                )
            }
        }
    if args.command == "doctor" and not args.ledger and not args.migrate:
        adapter = launch.OPERATOR_ADAPTERS.get(args.provider, host)
        return {"host": adapter.host_report()}
    if args.command == "resume":
        choice = {
            key: value
            for key, value in (
                ("model", args.model),
                ("effort", args.effort),
                ("serviceTier", args.tier),
            )
            if value is not None
        }
        if choice and not args.managed:
            raise ValueError("Root preference substitutions require --managed.")
        if args.managed:
            return launch.resume_managed(
                discover(Path.cwd()),
                args.alias,
                prompt=args.prompt,
                **({"substitute": choice} if choice else {}),
            )
    if args.command == "resume" and getattr(args, "prompt", None) is not None:
        raise ValueError("--prompt requires --managed.")
    if args.command == "usage":
        from . import usage as usage_api
        from .discovery import for_seat

        repo = discover(Path.cwd())
        action = getattr(args, "usage_action", None) or "report"
        if args.seat:
            if action not in ("report", "dashboard"):
                raise ValueError("Use --seat only with a usage report.")
            repo = for_seat(repo, args.seat)
        deployment = deployment_for(repo)
        directory = deployment.directory if deployment else None
        if action == "enable":
            result = usage_api.configure(
                directory,
                enabled=True,
                retention_days=args.retention_days,
                max_threads=args.max_threads,
            )
            message = (
                "Native token usage recording enabled. Reconnect managed sessions to apply it."
            )
        elif action == "disable":
            result = usage_api.configure(directory, enabled=False)
            message = (
                "Native token usage recording disabled. Reconnect managed sessions to apply it; "
                "retained history is preserved."
            )
        elif action == "dashboard":
            from . import usage_dashboard

            result = usage_dashboard.write(
                repo,
                directory,
                args.to,
                seat=args.seat,
                compare_worktrees=args.compare_worktree,
                open_browser=args.open,
            )
            return {"dashboard": result}
        else:
            result = usage_api.report(directory, seat=args.seat)
            message = None
        return {"usage": result, **({"message": message} if message else {})}
    if args.command == "graph":
        from . import graph_cli

        repo = discover(Path.cwd())
        deployment = deployment_for(repo)
        result = graph_cli.dispatch(
            args, repo, deployment.directory if deployment is not None else None
        )
        if (
            deployment
            and not getattr(args, "dry_run", False)
            and args.graph_action in {"apply", "resume", "complete"}
        ):
            from .managed_graph import notify_ready

            notify_ready(deployment, result["graph"])
        return result
    transition = args.command in {"park", "resume", "refresh", "retire", "handoff"}
    if transition and native is None:
        raise ActorUnavailable(
            "Native writer and child attestation is unavailable. Inspect harness status and lineage history in this deployment."
        )
    live_job = args.command == "job" and (args.action in {"start", "cancel"} or native is not None)
    if live_job and native is None:
        require_actor()
    runtime_mail = args.command == "mail" or (args.command == "inbox" and args.action != "list")
    if runtime_mail:
        actor = require_actor() if native is None else native.actor()
    if args.command == "lanes" and args.team is not None:
        from . import lanes

        if not args.action.startswith("service-"):
            raise ValueError("Use --team only for service administration.")
        with named.lock():
            repo, proof = named.resolve(args.team)
            return lanes.dispatch(repo, args, proof=proof)
    if args.command == "peers" and args.team:
        if not args.action:
            raise ValueError("Use --team only with link, links or unlink.")
        repo, proof = named.resolve(args.team)
        if args.action == "link" and (
            not proof["generation"]
            or proof["generation"][:2] != [args.source_lineage, args.source_epoch]
        ):
            raise store.StateConflict("Recheck the named source generation.")
    else:
        repo = discover(Path.cwd())
    if (
        args.command in {"jobs", "lineage"} or (args.command == "inbox" and args.action == "list")
    ) and args.alias:
        from .discovery import for_seat

        repo = for_seat(repo, args.alias)
    if args.command == "peers" and not args.action and args.source:
        from .discovery import for_seat

        repo = for_seat(repo, args.source)
    project = repo.worktree
    if args.command == "lanes":
        from . import lanes

        return lanes.dispatch(repo, args)
    if args.command == "peers" and args.action:
        from . import peer_links

        if args.source is not None:
            raise ValueError("Use --from only when listing seats within this team.")
        if args.action == "links":
            return {"links": peer_links.list_links(repo)}
        if args.action == "unlink":
            return {"link": peer_links.remove(repo, args.link_id)}
        return {
            "link": peer_links.create(
                repo,
                source_lineage=args.source_lineage,
                source_epoch=args.source_epoch,
                target_deployment=args.target_deployment,
                target_lineage=args.target_lineage,
                target_epoch=args.target_epoch,
            )
        }
    if args.command == "root" and (
        args.action in {"show", "archive", "unarchive"}
        or (args.action == "list" and (args.retired or args.archived))
    ):
        from . import archive

        deploy = deployment_for(repo) if project in repo.worktrees else None
        if deploy is None:
            raise store.StateConflict("Use a Git worktree from a registered deployment.")
        with store.connect(
            deploy.directory, deploy.id, readonly=args.action in {"list", "show"}
        ) as db:
            if args.action == "list":
                field = "archived" if args.archived else "retired"
                return {
                    "deployment": deploy.id,
                    field: archive.list_retired(db, archived=args.archived),
                }
            if args.action == "show":
                row = archive.lookup(db, args.lineage)
            else:
                row = archive.set_archived(db, args.lineage, archived=args.action == "archive")
            return {"deployment": deploy.id, "lineage": row}
    if args.command in {"backup", "recovery", "compact", "retention"}:
        deploy = deployment_for(repo)
        if deploy is None:
            raise store.StateConflict("Run harness init to register this deployment.")
        if args.command == "retention":
            with store.connect(deploy.directory, deploy.id) as db:
                return {
                    "result": retention.set_pin(
                        db, args.message_id, args.reason, release=args.action == "unpin"
                    )
                }
        if args.command == "backup":
            return {"result": maintenance.backup(deploy, project, args.to)}
        if args.command == "recovery":
            return {"result": maintenance.compare(deploy, args.snapshot)}
        with store.connect(deploy.directory, deploy.id, readonly=not args.apply) as db:
            return {
                "result": maintenance.compact(
                    db, deploy.directory, apply=args.apply, grace_days=args.grace_days
                )
            }
    if transition or live_job:
        from . import jobs, lifecycle

        deploy = deployment_for(repo)
        if deploy is None:
            raise store.StateConflict("The operation requires a registered deployment.")

        def connect():
            return store.connect(deploy.directory, deploy.id)

        if transition:
            return {"result": lifecycle.apply_native(connect, repo, args, native)}
        actor = native.actor()
        controller = native.controller
        if args.action == "start":
            argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
            result = jobs.start(
                connect, actor, argv=argv, cwd=project, grant=native.grant, controller=controller
            )
        elif args.action == "cancel":
            result = jobs.cancel(connect, actor, args.job_id, controller=controller)
        elif args.action == "result":
            result = jobs.result(connect, actor, args.job_id, controller=controller)
        else:
            result = jobs.status(connect, actor, args.job_id, controller=controller)
        return {"result": result}
    if runtime_mail:
        from . import mail

        deploy = deployment_for(repo)
        if deploy is None:
            raise store.StateConflict("The actor requires a registered deployment.")
        with store.connect(deploy.directory, deploy.id) as db:
            if args.action == "send":
                with args.file.open("rb") as stream:
                    raw = stream.read(mail.PAYLOAD_LIMIT + 1)
                if len(raw) > mail.PAYLOAD_LIMIT:
                    raise ValueError("Message exceeds the private payload limit.")
                result = mail.publish(
                    db,
                    deploy.directory,
                    actor,
                    to=args.to,
                    kind=args.kind,
                    body=json.loads(raw),
                    message_id=args.id,
                    reply_to=args.reply_to,
                )
            elif args.action == "claim":
                result = mail.claim(db, actor, args.message_id)
            else:
                result = mail.acknowledge(
                    db, actor, actor.thread, args.claim_id, disposition=args.disposition
                )
        response = {"result": result}
        resolve = getattr(native, "peer_channel", None)
        if args.action == "send" and resolve is not None:
            notice = mail.notify_published(
                lambda: store.connect(deploy.directory, deploy.id), actor, result, resolve
            )
            response["notice"] = notice.outcome.value
        return response
    if args.command in {"doctor", "peers", "inbox", "jobs", "job", "lineage"}:
        from . import jobs, lifecycle, mail

        deploy = deployment_for(repo)
        if deploy is None:
            raise store.StateConflict("Run harness init to register this deployment.")
        if args.command == "doctor" and args.migrate:
            store.initialize(deploy.directory, deploy.id)
            return {"deployment": deploy.id, "message": "Private ledger reconciled."}
        with store.connect(deploy.directory, deploy.id, readonly=True) as db:
            if args.command == "doctor":
                return {"result": {"held": maintenance.holds(db)}}
            if args.command == "lineage":
                from . import continuity, graph, usage

                db.execute("BEGIN")
                rows = continuity.report(db, args.alias)
                return {
                    "history": lifecycle.history(db, args.alias),
                    "lineages": rows,
                    "graph_boundary": graph.refresh_snapshot(deploy.directory) if rows else None,
                    "retained_seat_usage": usage.report(deploy.directory, seat=rows[0]["alias"])
                    if rows
                    else None,
                }
            if args.command == "jobs":
                return {"jobs": jobs.list_jobs(db, args.alias)}
            if args.command == "job":
                rows = [r for r in jobs.list_jobs(db) if r["id"] == args.job_id]
                if not rows:
                    raise store.StateConflict("Unknown job ID in this deployment.")
                return {"jobs": rows, "source": "recorded ledger"}
            if args.command == "peers":
                if args.target is not None:
                    if not args.source:
                        raise ValueError("--to requires --from.")
                    db.execute("BEGIN")
                    return {"result": mail.inspect_route(db, args.source, args.target)}
                return {"peers": mail.peers(db, args.source)}
            messages = mail.inbox(db, args.alias, limit=args.limit)
            from . import peer_links

            if peer_links.configured(deploy):
                from . import peer_mail

                lineage = None
                if args.alias:
                    target = db.execute(
                        "SELECT id FROM lineages WHERE alias=? AND retired=0", (args.alias,)
                    ).fetchone()
                    if target is None:
                        return {"messages": messages}
                    lineage = target["id"]
                external = peer_mail.operator_metadata(deploy, lineage=lineage, limit=args.limit)
                messages = sorted(messages + external, key=lambda row: row["created"], reverse=True)
            return {"messages": messages[: args.limit]}
    if args.command in {"child", "template", "route"} or (
        args.command in {"root", "role"} and args.action != "list"
    ):
        return config_cli.run(repo, args, native=native)
    if args.command in {"status", "root"}:
        return launch.roster(
            repo, recover_status=args.command == "status", seat=getattr(args, "seat", None)
        )
    if args.command == "launch":
        return launch.launch(
            repo,
            args.alias,
            dry_run=args.dry_run,
            model=args.model,
            effort=args.effort,
            managed=args.managed,
            development=args.development,
            workspace_write=args.workspace_write or None,
            delegate_mail=args.delegate_mail,
            graph_work=args.graph,
            graph_mode=args.graph_mode,
            automatic_return=args.automatic_return,
        )
    if args.command == "permissions":
        from .development import configure

        return {"result": configure(repo, args.alias, args.action)}
    if args.command == "rebind":
        deploy = rebind_deployment(
            repo, previous_common_dir=args.previous_common_dir, expected_id=args.deployment
        )
        return {"deployment": deploy.id, "message": "Verified the moved Git common directory."}
    if args.command == "init":
        return initialize(repo, args)
    compiled = compile_portable(read_config(project / ".harness"), project=project)[0]
    return {
        "team": compiled["team"],
        "digest": compiled["digest"],
        "roles": compiled["roles"],
        "role_revisions": compiled["role_revisions"],
    }


def _render_retired_lineage(row: dict, stream) -> None:
    visibility = "archived" if row["archived"] else "visible"
    if "changed" in row:
        visibility = f"{'now' if row['changed'] else 'already'} {visibility}"
    print(
        f"{row['alias']}  {row['lineage']}  generation {row['epoch']}  "
        f"{visibility}  revision {row['revision']}",
        file=stream,
    )
    if not row["eligible"]:
        print(f"  Archive visibility is held. {row['reason']}", file=stream)


def render(payload: dict, machine: bool) -> None:
    if machine:
        print(json.dumps(payload, sort_keys=True, ensure_ascii=False))
        return
    stream = sys.stdout if payload["ok"] else sys.stderr
    if payload["ok"] and ("shortcut" in payload or payload["command"].split()[0] == "team"):
        named.render(payload)
        return
    if payload["ok"] and payload["command"].split()[0] == "access":
        print(
            json.dumps(
                {
                    k: v
                    for k, v in payload.items()
                    if k not in ("schema", "ok", "category", "command")
                },
                indent=2,
            ),
            file=stream,
        )
        return
    if payload["ok"] and payload["command"].startswith("domains "):
        view = payload.get("proposal", payload)
        if "deployment" in view:
            print(f"{view['team']} · {view['deployment']} · {view['worktree']}")
            print(
                f"Desired revision {view['revision']}: "
                + (", ".join(view["domains"]) or "no team grants")
            )
            for actor in view["actors"]:
                print(
                    f"{actor['role']} {actor['actor']} · {actor['status']} · effective revision {actor['effective_revision']} · last verified {actor['last_verified_revision']} · worker {(actor['worker_build'] or {}).get('version', 'unknown')}"
                )
                if actor["retained_after_removal"]:
                    print(
                        "  Removed grants still loaded:", ", ".join(actor["retained_after_removal"])
                    )
            for source in view["project_rule_files"]:
                print(source)
            print(view["scope"])
        if "ticket" in payload:
            print(
                "Add:",
                ", ".join(view["add"]) or "none",
                " Remove:",
                ", ".join(view["remove"]) or "none",
            )
            if view["pending_actors"]:
                print("Awaiting adoption after save:", ", ".join(view["pending_actors"]))
            print("Confirm with: harness domains confirm --", payload["ticket"])
            print("Cancel with: harness domains cancel --", payload["ticket"])
        if "state" in payload:
            print(f"{payload['state']} · revision {payload['revision']}")
        return
    if "message" in payload:
        print(payload["message"], file=stream)
    if "files" in payload:
        for row in payload["files"]:
            print(f"{row['action']:>9}  .harness/{row['path']}", file=stream)
            for key in ("local_diff", "incoming_diff"):
                if row.get(key):
                    print(row[key], file=stream)
    if "affected_seats" in payload:
        affected = ", ".join(payload["affected_seats"]) or "none"
        print(f"Applies on the next launch. Affected seats: {affected}", file=stream)
    if "instructions" in payload:
        print(payload["instructions"], end="", file=stream)
    if "roles" in payload:
        for name, role in sorted(payload["roles"].items()):
            print(f"{name:<18} {role['kind']}", file=stream)
    if "teams" in payload:
        overview = payload["teams"]
        print(
            f"{len(overview['teams'])} registered teams · {overview['refreshed_at']}", file=stream
        )
        for team in overview["teams"]:
            print(f"{team['repository']}  {team['deployment']}  {team['coverage']}", file=stream)
            for seat in team["seats"]:
                print(
                    f"  {seat['alias']:<18} {seat['status']}  {seat['worktree'] or ''}", file=stream
                )
                if prefs := seat.get("terminal_preferences"):
                    print(prefs["summary"], file=stream)
                if builds := seat.get("connected_builds"):
                    print(f"    Codex: {builds['summary']}", file=stream)
    if "usage" in payload:
        usage_report = payload["usage"]
        enabled = usage_report.get("enabled") is True
        print(f"Native usage recording: {'enabled' if enabled else 'disabled'}", file=stream)
        print(f"Coverage mode: {usage_report.get('coverage_mode', 'observed-only')}", file=stream)
        coverage = usage_report.get("coverage") or {}
        threads = coverage.get("threads", 0)
        timing = usage_report.get("timing") or {}
        has_timing = bool(timing.get("connected_seconds") or timing.get("clock_gaps"))
        if threads:
            print(
                f"Observed {threads} native thread(s); "
                f"{coverage.get('baseline_intervals', 0)} baseline interval(s), "
                f"{coverage.get('counter_gaps', 0)} counter gap(s).",
                file=stream,
            )
        elif not has_timing:
            print("No usage coverage has been observed yet.", file=stream)
            if not enabled:
                print("Use `harness usage enable` to collect future native updates.", file=stream)
        if has_timing:
            rate = timing["tokens_per_hour"]
            rate_text = (
                f"{rate:,.1f} tokens per connected root hour"
                if rate is not None
                else "rate unavailable"
            )
            print(
                f"Observed root time {timing['connected_seconds']:,.2f}s connected, "
                f"{timing['active_seconds']:,.2f}s active, {rate_text}; "
                f"{timing['clock_gaps']} clock gap(s).",
                file=stream,
            )
        totals = usage_report.get("totals") or {}
        for kind in ("root", "child"):
            counts = totals.get(kind) or {}
            if counts:
                print(
                    f"{kind.capitalize()} tokens: "
                    f"input {counts.get('inputTokens', 0)}, "
                    f"cached {counts.get('cachedInputTokens', 0)}, "
                    f"cache-write {counts.get('cacheWriteInputTokens', 0)}, "
                    f"output {counts.get('outputTokens', 0)}, "
                    f"reasoning {counts.get('reasoningOutputTokens', 0)}, "
                    f"total {counts.get('totalTokens', 0)}",
                    file=stream,
                )
        for alias, seat_usage in sorted((usage_report.get("seats") or {}).items()):
            print(
                f"{alias}: {seat_usage.get('threads', 0)} tracked thread(s), "
                f"{seat_usage.get('baseline_intervals', 0)} baseline interval(s), "
                f"{seat_usage.get('counter_gaps', 0)} counter gap(s)",
                file=stream,
            )
            seat_time = seat_usage.get("timing") or {}
            if seat_time.get("connected_seconds") or seat_time.get("clock_gaps"):
                rate = seat_time["tokens_per_hour"]
                rate_text = f"{rate:,.1f} tokens/h" if rate is not None else "rate unavailable"
                print(
                    f"  observed {seat_time['connected_seconds']:,.2f}s connected, "
                    f"{seat_time['active_seconds']:,.2f}s active, {rate_text}",
                    file=stream,
                )
            for kind in ("root", "child"):
                counts = seat_usage.get(kind) or {}
                if counts:
                    print(
                        f"  {kind}: input {counts.get('inputTokens', 0)}, "
                        f"output {counts.get('outputTokens', 0)}, "
                        f"total {counts.get('totalTokens', 0)}",
                        file=stream,
                    )
        print(
            "Counts reflect native updates observed while recording was enabled; "
            "they are not an account-spend total.",
            file=stream,
        )
    if "dashboard" in payload:
        dashboard = payload["dashboard"]
        print(f"Saved offline usage dashboard: {dashboard['path']}", file=stream)
        print(
            f"Scope: {dashboard['scope']}   Explicit comparisons: {dashboard['comparison_count']}",
            file=stream,
        )
        print(
            "Browser: opened on request" if dashboard["opened"] else "Browser: not opened",
            file=stream,
        )
        if dashboard["no_coverage_worktrees"]:
            print(
                "No usage coverage: " + ", ".join(dashboard["no_coverage_worktrees"]),
                file=stream,
            )
    if "graph" in payload:
        graph_report = payload["graph"] or {}
        current = (
            graph_report.get("current")
            if "schema" in graph_report
            else graph_report
            if graph_report.get("occurrence") is not None
            else None
        )
        print(f"Graph revision: {graph_report.get('revision') or 'not applied'}", file=stream)
        if current:
            print(
                f"Current: {current['node']['id']} ({current['node']['kind']}) for "
                f"{current['seat']} — {current['phase']}",
                file=stream,
            )
            if current.get("token"):
                print(f"Occurrence token: {current['token']}", file=stream)
        else:
            print(
                "Graph complete."
                if graph_report.get("complete")
                else "No graph work is currently queued.",
                file=stream,
            )
        if graph_report.get("paused"):
            print("Graph is paused.", file=stream)
        if graph_report.get("blocked"):
            print(f"Graph is held: {graph_report['blocked']}", file=stream)
        if graph_report.get("history"):
            print(f"Recent graph receipts: {len(graph_report['history'])}", file=stream)
    if "graph_preview" in payload:
        print(json.dumps(payload["graph_preview"], indent=2), file=stream)
    if "graph_draft" in payload:
        draft = payload["graph_draft"]
        print(f"Private graph draft: {draft['path']}", file=stream)
        print(f"Base revision: {draft['expected_revision'] or 'none (initial plan)'}", file=stream)
        print(draft["message"], file=stream)
    if payload["command"] == "root list":
        for field, visibility in (("retired", "visible"), ("archived", "archived")):
            if field in payload:
                if not payload[field]:
                    print(f"No {visibility} retired lineages.", file=stream)
                for row in payload[field]:
                    _render_retired_lineage(row, stream)
    if "lineage" in payload and payload["command"] in {
        "root show",
        "root archive",
        "root unarchive",
    }:
        _render_retired_lineage(payload["lineage"], stream)
    if "roots" in payload:
        if payload.get("configuration_error"):
            print(
                f"Configuration requires attention: {payload['configuration_error']}", file=stream
            )
        for name, root in payload["roots"].items():
            print(
                f"{name:<12} {root['role']}  {root['phase']}  binding {root['binding']}",
                file=stream,
            )
            if wait := root.get("wait_policy"):
                print(wait["summary"], file=stream)
            if prefs := root.get("terminal_preferences"):
                print(prefs["summary"], file=stream)
            if builds := root.get("connected_builds"):
                print(f"  Codex: {builds['summary']}", file=stream)
            if "workspace_access" in root:
                print(
                    f"  Workspace access: {root['workspace_access']} ({root['workspace_policy']})",
                    file=stream,
                )
        print(f"Return: {payload['wake_mode']}   Jobs: {payload['job_mode']}", file=stream)
    if payload["command"] == "status" and "seat" in payload:
        row = payload["seat"]
        print(
            f"{row['alias']}  {row['role']}  {row['phase']}  binding {row['binding']}", file=stream
        )
        print(f"Worktree: {row['worktree']}", file=stream)
        print(f"Provider: {row['provider']} ({row['provider_source']})", file=stream)
        if wait := row.get("wait_policy"):
            print(wait["summary"], file=stream)
        if prefs := row.get("terminal_preferences"):
            print(prefs["summary"], file=stream)
        if builds := row.get("connected_builds"):
            print(f"Codex: {builds['summary']}", file=stream)
        if row["epoch"] is not None:
            print(f"Generation: {row['epoch']}   Lineage: {row['lineage']}", file=stream)
        if row["model"] or row["effort"]:
            print(
                f"Model: {row['model']}   Effort: {row['effort']} ({row['settings_source']})",
                file=stream,
            )
        if pin := row.get("graph_enrollment"):
            print(
                f"Graph mode: {pin['mode']} (requested {pin['requested']}, admission revision {pin['revision'] or 'none'})",
                file=stream,
            )
        if fork := row.get("fork"):
            print(
                f"Fork {fork['state']} from {fork['source']} through turn {fork['turn']}.",
                file=stream,
            )
        if "mail_channel" in row:
            print(f"Managed mail channel: {row['mail_channel']}", file=stream)
        if "workspace_access" in row:
            print(
                f"Workspace access: {row['workspace_access']} ({row['workspace_policy']})",
                file=stream,
            )
        for name, slot in row["startup_slots"].items():
            print(
                f"{name} ({slot['role']}): {slot['ready']} ({slot['observed']}/{slot['count']} recorded)",
                file=stream,
            )
        print(
            f"Actors: {payload['actor_mode']}   Return: {payload['wake_mode']}   Jobs: {payload['job_mode']}",
            file=stream,
        )
        if row["next_action"]:
            print(row["next_action"], file=stream)
        if payload["configuration_error"]:
            print(
                f"Configuration requires attention: {payload['configuration_error']}", file=stream
            )
    for item in payload.get("held", []):
        print(f"{item['kind']} {item['id']} ({item['state']}): {item['next_action']}", file=stream)
    if "result" in payload:
        print(json.dumps(payload["result"], sort_keys=True), file=stream)
    if "link" in payload or "links" in payload:
        links = payload["links"] if "links" in payload else [payload["link"]]
        if not links:
            print("No cross-team grants.", file=stream)
        for link in links:
            source, target = link["source"], link["target"]
            print(
                f"{link['id']}  {link['status']}  "
                f"{source['deployment']}/{source['lineage']}@{source['epoch']} -> "
                f"{target['deployment']}/{target['lineage']}@{target['epoch']}",
                file=stream,
            )
    for lineage in payload.get("lineages", []) if "history" in payload else []:
        for row in lineage["generations"]:
            print(
                f"{lineage['alias']} epoch {row['epoch']} · {row['phase']} · {row['role']} · {row['worktree']} · owner {row['owner']}",
                file=stream,
            )
        print(
            f"{len(lineage['jobs'])} jobs · {len(lineage['waits'])} waits · {len(lineage['capacity'])} slot records · {len(lineage['effects'])} effects. Use --json for details and retained seat usage.",
            file=stream,
        )
    for group in ("jobs", "history"):
        if group in payload:
            if not payload[group]:
                print(f"No {group} records.", file=stream)
            for row in payload[group]:
                print(json.dumps(row, sort_keys=True), file=stream)
    for group in ("peers", "messages"):
        if group in payload:
            if not payload[group]:
                print(f"No {group}.", file=stream)
            for row in payload[group]:
                print(
                    "  ".join(
                        str(row[k])
                        for k in (
                            ("alias", "lineage", "availability")
                            if group == "peers"
                            else ("id", "kind", "sender", "recipient", "status")
                        )
                    ),
                    file=stream,
                )
    if "argv" in payload:
        print(f"{payload['alias']} in {payload['worktree']}", file=stream)
        spec = payload["resolved"]
        print(
            f"Model: {spec['model']} ({spec['provenance']['model']})   Effort: {spec['effort']} ({spec['provenance']['effort']})",
            file=stream,
        )
        print(
            f"Children: {spec['native_slot_cap']} requested   Policy: {payload['policy_source']}   Return: {payload['wake_mode']}",
            file=stream,
        )
        if "service_tier" in spec:
            print(
                f"Service tier: {spec['service_tier']} ({spec['provenance']['service_tier']})",
                file=stream,
            )
        if wait := payload.get("wait_policy"):
            print(wait["summary"], file=stream)
        if payload.get("workspace_mode"):
            print(f"Workspace access: {payload['workspace_mode']}", file=stream)
            if payload.get("managed"):
                print(
                    "Workspace-write opt-in: "
                    + ("available" if payload["workspace_write_available"] else "unavailable"),
                    file=stream,
                )
        if pin := spec.get("graph_enrollment"):
            print(f"Graph mode: {pin['mode']} (requested {pin['requested']})", file=stream)
        if payload.get("launch_problem"):
            print(payload["launch_problem"], file=stream)
        print(f"Arguments: {json.dumps(payload['argv'])}", file=stream)
    for cycle in payload.get("pending_returns", []):
        print(
            f"Pending return {cycle['id']}: inspect original {cycle['job_kind']} {cycle['job']} in its owning terminal ({cycle['phase']}).",
            file=stream,
        )
    if "host" in payload:
        report = payload["host"]
        if report.get("provider") in launch.OPERATOR_ADAPTERS:
            print(
                f"{report['provider'].capitalize()}: {report['cli_version'] or report['launch_problem']}",
                file=stream,
            )
            for operation in report["operations"]:
                scope = f" [{operation['transport']}]" if "transport" in operation else ""
                print(
                    f"{operation['operation']}{scope}: {operation['status']} ({operation['reason']})",
                    file=stream,
                )
            return
        print(f"Codex: {report.get('cli_version') or 'unavailable'}", file=stream)
        print(f"Bundled models: {len(report.get('models') or {})}", file=stream)
        print("Runtime actors: operator-only   Return: manual   Jobs: session-local", file=stream)
    if "self_test" in payload:
        print(
            "CLI self-test passed. Engine and review used separate fixture terminals.", file=stream
        )
        print(
            "Verified linked worktrees, pinned instructions, duplicate-launch refusal and preserved state.",
            file=stream,
        )


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    command = None
    try:
        # Only an unambiguous top-level status can skip building unrelated commands.
        # Keep the full parser for global help, invalid prefixes and nested status actions.
        status_only = argv[:1] == ["status"] or argv[:2] == ["--json", "status"]
        args = parser(status_only=status_only).parse_args(argv)
        if args.command == "teams" and args.teams_action == "control":
            from . import control_stdio

            return control_stdio.serve(sys.stdin.buffer, sys.stdout.buffer)
        command = " ".join(
            part
            for part in (
                args.command,
                getattr(args, "action", None),
                getattr(args, "graph_action", None),
                getattr(args, "usage_action", None),
            )
            if part
        )
        data = dispatch(args)
        category = "ok"
        if (
            args.command in ("open", "team")
            and getattr(args, "foreground", False)
            and data.get("exit_code")
        ):
            category = "unavailable"
    except InstallConflict as error:
        category, data = "conflict", {"message": str(error), "files": error.files}
    except (DiscoveryConflict, store.StateConflict, library.LibraryConflict) as error:
        category, data = "conflict", {"message": str(error)}
    except (
        ActorUnavailable,
        launch.LaunchUnavailable,
        JobUnavailable,
        teams.UsageUnavailable,
    ) as error:
        category, data = "unavailable", {"message": str(error)}
    except (ValueError, FileNotFoundError) as error:
        category, data = "validation", {"message": str(error)}
    except (OSError, sqlite3.Error, store.UnresolvedEffect) as error:
        category, data = "unresolved", {"message": str(error)}
    render(
        {"schema": 1, "command": command, "ok": category == "ok", "category": category, **data},
        "--json" in argv,
    )
    return EXIT[category]


if __name__ == "__main__":
    raise SystemExit(main())
