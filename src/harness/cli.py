"""Command-line interface for Harness."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from . import __version__, host, launch, store
from .actor import ACTOR_MODE, ActorUnavailable
from .config import compile_config, read_config
from .discovery import DiscoveryConflict, deployment_for, discover, rebind_deployment
from .install import InstallConflict, install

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


def parser() -> argparse.ArgumentParser:
    cli = CommandParser(
        prog="harness", description="Manage a local team of interactive Codex sessions."
    )
    cli.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    output_flag(cli)
    commands = cli.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="preview or install portable team configuration")
    init.add_argument("--template", default="small-team", help="bundled team template")
    init.add_argument(
        "--dry-run", action="store_true", help="show planned changes without writing files"
    )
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
    roots = commands.add_parser("root", help="inspect team seats")
    output_flag(roots)
    root_list = roots.add_subparsers(dest="action", required=True).add_parser(
        "list", help="list the configured seats"
    )
    output_flag(root_list)
    start = commands.add_parser("launch", help="start a seat in this interactive terminal")
    start.add_argument("alias")
    start.add_argument("--dry-run", action="store_true", help="preview resolved settings and argv")
    start.add_argument("--model")
    start.add_argument("--effort")
    output_flag(start)
    status = commands.add_parser("status", help="read the local deployment and reservation state")
    output_flag(status)
    doctor = commands.add_parser("doctor", help="inspect local Codex capabilities")
    doctor.add_argument(
        "--host", action="store_true", help="inspect the local host and installed binary"
    )
    output_flag(doctor)
    return cli


def dispatch(args: argparse.Namespace) -> dict:
    if args.command == "doctor":
        return {"host": host.host_report()}
    repo = discover(Path.cwd())
    project = repo.worktree
    if args.command in {"status", "root"}:
        return launch.roster(repo, recover_status=args.command == "status")
    if args.command == "launch":
        return launch.launch(
            repo, args.alias, dry_run=args.dry_run, model=args.model, effort=args.effort
        )
    if args.command == "rebind":
        deploy = rebind_deployment(
            repo, previous_common_dir=args.previous_common_dir, expected_id=args.deployment
        )
        return {"deployment": deploy.id, "message": "Verified the moved Git common directory."}
    if args.command == "init":
        deploy = deployment_for(repo)
        result = install(project, args.template, dry_run=args.dry_run)
        if not args.dry_run:
            deploy = deployment_for(repo, create=True)
            store.initialize(deploy.directory, deploy.id)
        return {
            **result,
            "deployment": deploy.id if deploy else None,
            "revision": {"algorithm": repo.object_format, "commit": repo.commit},
            "actor_mode": ACTOR_MODE,
        }
    compiled = compile_config(read_config(project / ".harness"))
    return {
        "team": compiled["team"],
        "digest": compiled["digest"],
        "roles": compiled["roles"],
        "role_revisions": compiled["role_revisions"],
    }


def render(payload: dict, machine: bool) -> None:
    if machine:
        print(json.dumps(payload, sort_keys=True, ensure_ascii=False))
        return
    stream = sys.stdout if payload["ok"] else sys.stderr
    if "message" in payload:
        print(payload["message"], file=stream)
    if "files" in payload:
        for row in payload["files"]:
            print(f"{row['action']:>9}  .harness/{row['path']}", file=stream)
            for key in ("local_diff", "incoming_diff"):
                if row.get(key):
                    print(row[key], file=stream)
    if "roles" in payload:
        for name, role in sorted(payload["roles"].items()):
            print(f"{name:<18} {role['kind']}", file=stream)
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
        print(f"Return: {payload['wake_mode']}   Jobs: {payload['job_mode']}", file=stream)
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
        print(f"Arguments: {json.dumps(payload['argv'])}", file=stream)
    if "host" in payload:
        report = payload["host"]
        print(f"Codex: {report.get('cli_version') or 'unavailable'}", file=stream)
        print(f"Bundled models: {len(report.get('models') or {})}", file=stream)
        print("Runtime actors: operator-only   Return: manual   Jobs: session-local", file=stream)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    command = None
    try:
        args = parser().parse_args(argv)
        command = " ".join(part for part in (args.command, getattr(args, "action", None)) if part)
        data = dispatch(args)
        category = "ok"
    except InstallConflict as error:
        category, data = "conflict", {"message": str(error), "files": error.files}
    except (DiscoveryConflict, store.StateConflict) as error:
        category, data = "conflict", {"message": str(error)}
    except (ActorUnavailable, launch.LaunchUnavailable) as error:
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
