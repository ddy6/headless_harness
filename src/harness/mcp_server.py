"""Local stdio inspection of one operator-selected deployment."""

import argparse
import asyncio
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path

from . import maintenance, store
from .actor import ACTOR_MODE
from .discovery import Deployment, DiscoveryConflict, deployment_for, discover


class InspectionError(ValueError):
    """A fixed error category safe to return to a client."""


@dataclass(frozen=True)
class Binding:
    worktree: Path
    common_dir: Path
    identities: tuple
    deployment: Deployment

    @classmethod
    def resolve(cls, path):
        try:
            repo = discover(path)
            deploy = deployment_for(repo)
            if deploy is None:
                raise InspectionError("unregistered")
            nodes = (repo.worktree.stat(), deploy.directory.stat())
            ids = tuple((node.st_dev, node.st_ino) for node in nodes)
            return cls(repo.worktree, repo.common_dir, (repo.device, repo.inode, *ids), deploy)
        except (DiscoveryConflict, OSError, RuntimeError):
            raise InspectionError("binding_unavailable") from None

    def inspect(self, name):
        if name not in TOOLS:
            raise InspectionError("unknown_tool")
        if self != self.resolve(self.worktree):
            raise InspectionError("binding_changed")
        try:
            with store.connect(self.deployment.directory, self.deployment.id, readonly=True) as db:
                if name == "harness_held_counts":
                    counts = maintenance.held_counts(db)
                    result = {"schema": 1, "total": sum(counts.values()), "counts": counts}
                else:
                    count = db.execute("SELECT COUNT(*) FROM lineages WHERE retired=0").fetchone()[
                        0
                    ]
                    result = {
                        "schema": 1,
                        "recorded_seats": count,
                        "actor_mode": ACTOR_MODE,
                        "return_mode": "manual",
                        "job_mode": "session-local",
                    }
        except store.UnresolvedEffect:
            raise InspectionError("checkpoint_required") from None
        except (store.StateConflict, ValueError, OSError, sqlite3.Error):
            raise InspectionError("ledger_unavailable") from None
        return result


def fields(properties):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


COUNT = {"type": "integer", "minimum": 0}
SCHEMA = {"type": "integer", "const": 1}
TOOLS = {
    "harness_status": (
        "Count non-retired seats recorded in the deployment ledger and report runtime modes.",
        fields(
            {
                "schema": SCHEMA,
                "recorded_seats": COUNT,
                "actor_mode": {"const": ACTOR_MODE},
                "return_mode": {"const": "manual"},
                "job_mode": {"const": "session-local"},
            }
        ),
    ),
    "harness_held_counts": (
        "Count held operations by recovery category across the deployment.",
        fields(
            {
                "schema": SCHEMA,
                "total": COUNT,
                "counts": fields({kind: COUNT for kind, _, _ in maintenance.HOLD_CHECKS}),
            }
        ),
    ),
}


async def serve(binding):
    from mcp import types
    from mcp.server import Server
    from mcp.server.stdio import stdio_server

    server = Server("headless-harness")

    @server.list_tools()
    async def list_tools():
        return [
            types.Tool(
                name=name,
                description=description,
                inputSchema=fields({}),
                outputSchema=schema,
                annotations=types.ToolAnnotations(
                    readOnlyHint=True, destructiveHint=False, openWorldHint=False
                ),
            )
            for name, (description, schema) in TOOLS.items()
        ]

    # Validate the empty argument object here so SDK diagnostics cannot echo client input.
    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        try:
            if arguments:
                raise InspectionError("invalid_arguments")
            return await asyncio.to_thread(binding.inspect, name)
        except InspectionError as error:
            return types.CallToolResult(
                isError=True, content=[types.TextContent(type="text", text=str(error))]
            )

    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worktree", type=Path, required=True, help="registered Git worktree")
    args = parser.parse_args()
    try:
        asyncio.run(serve(Binding.resolve(args.worktree)))
    except ModuleNotFoundError as error:
        if error.name != "mcp":
            raise
        print("Install headless-harness with the mcp extra to run this server.", file=sys.stderr)
        return 4
    except InspectionError as error:
        print(str(error), file=sys.stderr)
        return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
