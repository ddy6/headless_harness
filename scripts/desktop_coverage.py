"""Reconcile the imported desktop plan against the selected Python package, without dispatch."""

import argparse
import ast
import csv
import hashlib
import importlib.metadata
import json
import re
from pathlib import Path
from unittest.mock import patch

from harness import (
    cli,
    control_stdio,
    dashboard_config,
    managed,
    managed_family,
    managed_graph,
    managed_wait,
    mcp_server,
)

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"


def normalize(value):
    if isinstance(value, (set, frozenset)):
        return sorted(map(normalize, value))
    if isinstance(value, (tuple, list, range)):
        return list(map(normalize, value))
    if isinstance(value, dict):
        return {k: normalize(v) for k, v in value.items()}
    if value is Path:
        # The public class moved to pathlib._local on Python 3.13.
        return "pathlib.Path"
    if callable(value):
        name = value.__module__ + "." + value.__qualname__
        if name == "pathlib.Path":
            raise ValueError("Unexpected callable claiming the pathlib.Path identity")
        return name
    if isinstance(value, Path):
        return str(value)
    return value


def required_for_operation(route, item):
    # argparse disagrees across versions about REMAINDER.required. Both an
    # omitted tail and a bare separator leave jobs.start without a command.
    if (
        route == "cli/job/start"
        and item.dest == "argv"
        and not item.option_strings
        and item.nargs == argparse.REMAINDER
    ):
        return True
    return item.required


def surface():
    routes = {}

    def visit(parser, name):
        fields = {}
        route = routes[name] = dict(
            fields=fields,
            defaults=parser._defaults,
            exclusive=[
                (g.required, [a.dest for a in g._group_actions])
                for g in parser._mutually_exclusive_groups
            ],
            abbreviations=parser.allow_abbrev,
        )
        for item in parser._actions:
            if isinstance(item, argparse._SubParsersAction):
                route["dispatch"] = [item.dest, item.required, list(item.choices)]
                for token, child in item.choices.items():
                    visit(child, name + "/" + token if name != "cli/global" else "cli/" + token)
            else:
                if item.dest in fields:
                    raise ValueError(f"Ambiguous mapping at {name}/{item.dest}")
                fields[item.dest] = dict(
                    flags=item.option_strings,
                    required=required_for_operation(name, item),
                    default=item.default,
                    choices=item.choices,
                    action=type(item).__name__,
                    nargs=item.nargs,
                    type=item.type,
                    const=item.const,
                    metavar=item.metavar,
                )

    visit(cli.parser(), "cli/global")

    class Captured(Exception):
        pass

    def capture(parser, *args, **kwargs):
        visit(parser, "cli/harness-mcp")
        raise Captured

    with patch.object(argparse.ArgumentParser, "parse_args", capture):
        try:
            mcp_server.main()
        except Captured:
            pass

    native = set()
    tokens = set()
    for path in Path(cli.__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_bytes())):
            # Some owner-only actions have no registry. Require review of added
            # or removed protocol spellings, including URL segments and aliases.
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and re.fullmatch(r"/?[A-Za-z][A-Za-z0-9_./-]{0,95}", node.value)
            ):
                tokens.add((path.stem, node.value))
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and re.fullmatch(
                    r"(?:account|app|apps|collaborationMode|config|configRequirements|experimentalFeature|hooks|mcpServerStatus|model|modelProviderCapabilities|plugin|skills|thread|turn|item|permissionProfile|command|file)(?:/[A-Za-z]+)+",
                    node.value,
                )
            ):
                native.add(node.value)
    managed_specs = {
        module.TOOL_SPEC["name"]: module.TOOL_SPEC["inputSchema"]
        for module in (managed, managed_graph, managed_family, managed_wait)
    }
    return normalize(
        dict(
            routes=routes,
            stdio=control_stdio._FIELDS,
            envelope=(control_stdio._COMMON, control_stdio.MAX_LINE),
            native=native,
            protocol_vocabulary=digest(sorted(tokens)),
            mcp=mcp_server.TOOLS,
            forms=dashboard_config._FIELDS,
            mail=managed._FIELDS,
            tools=managed_specs,
        )
    )


def mapping(name, field):
    if name in ("json", "help", "version"):
        return {
            "json": "Transport only. Compare global and local placement, schema and exit.",
            "help": "Contextual help. Both spellings exit before dispatch.",
            "version": "Connection build and compatibility. Exit before dispatch.",
        }[name]
    if name in {
        "gateway",
        "owner_fd",
        "stdio",
        "ticket",
        "claim",
        "claim_id",
        "token",
        "confirm",
        "expected_revision",
        "source_epoch",
        "target_epoch",
        "epoch",
        "previous_epoch",
        "native_turn",
        "sha256",
    } or field["metavar"] in ("TICKET", "REVIEW", "RECEIPT"):
        return "Bound backend reference. Reject stale or foreign authority. No raw entry."
    if name == "argv":
        return "Preserve literal argument order and tail through the authorized workload owner."
    if name in ("dry_run", "preview"):
        return "Preview with no effect."
    if field["choices"]:
        return "Picker. Test every allowed value and reject unsupported values."
    if field["type"] == "pathlib.Path" or name in (
        "file",
        "snapshot",
        "worktree",
        "plan",
        "compare_worktree",
    ):
        return "Native path picker. Verify exact target."
    if field["action"] in ("_StoreTrueAction", "_StoreFalseAction"):
        return "Review explicit option and test disabled and enabled states."
    return "Typed field or scoped selector. Compare effective value and reject invalid input."


def cases(catalog, rules, live):
    result = {}
    with catalog.open(encoding="utf-8") as stream:
        for row in csv.DictReader(stream, delimiter="\t"):
            key = row["capability"]
            if (
                not all(row.values())
                or key in result
                or row["owner"]
                not in ("Workspace", "Teams", "Coordination", "Administration", "Acceptance")
            ):
                raise ValueError(f"Missing, invalid or duplicate entry {key}")
            case = {
                **row,
                **rules["contracts"][row["contract"]],
                "disposition": "Owning flow only"
                if key.startswith("internal/")
                else "Verify installed reader"
                if key.startswith("reader/")
                or key.startswith("app/")
                and row["owner"] == "Workspace"
                else "Planned parity",
                "exercise": "Compare disposable twins with keyboard, pointer and accessibility. Verify the original target and receipt.",
            }
            if key.startswith("internal/"):
                case["authority"] = rules["authority"][key.split("/")[1]]
                case["negative"] = "Substitute the binding. Require refusal without another effect."
            if key.startswith("mode/"):
                case["parent"] = "cli/" + key[5:].rsplit("/", 1)[0]
            result[key] = case

    def match(prefix, expected):
        found = {key.removeprefix(prefix) for key in result if key.startswith(prefix)}
        if found != set(expected):
            raise ValueError(
                f"Missing or stale {prefix} entries: {found.symmetric_difference(expected)}"
            )

    match("cli/", [key[4:] for key in live["routes"]])
    for kind in ("stdio", "mcp", "native"):
        match(f"internal/{kind}/", live[kind])
    match("internal/web-form/", set(live["forms"]) | {"archive", "unarchive"})
    for name, schema in live["tools"].items():
        props = schema["properties"]
        match(
            "internal/" + name + "/",
            live["mail"]
            if name == "harness_mail"
            else props.get("action", props.get("outcome"))["enum"],
        )
    for case in list(result.values()):
        if "parent" in case and case["parent"] not in result:
            raise ValueError("Missing parent command")
    for route, syntax in live["routes"].items():
        result[route]["syntax"] = syntax
        for dest, field in syntax["fields"].items():
            key = f"{route}/arg/{dest}"
            if key in result:
                raise ValueError(f"Duplicate case {key}")
            result[key] = {
                **result[route],
                "capability": key,
                "parent": route,
                "syntax": field,
                "mapping": mapping(dest, field),
                "checks": [
                    "Compare all spellings and repeated values in order.",
                    "Require omission refusal."
                    if field["required"]
                    else "Compare omitted default.",
                ],
            }
    return {"parity/" + key: value for key, value in result.items()}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def pins(live, matrix):
    # Pin the reviewed list independently of parser discovery, including non-parser UI obligations.
    return {
        **{key: digest(value) for key, value in live.items()},
        "cases": digest(matrix),
        "reader": digest(
            {p.name: p.read_text() for p in sorted((ROOT / "macos/HarnessReader").glob("*.swift"))}
        ),
    }


def check(current, expected):
    changed = [
        key for key in current.keys() | expected.keys() if current.get(key) != expected.get(key)
    ]
    if changed:
        raise ValueError(f"Review desktop coverage for {sorted(changed)} before updating the lock.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--export", action="store_true")
    parser.add_argument("--installed", action="store_true")
    parser.add_argument("--show-pins", action="store_true")
    args = parser.parse_args()
    if args.installed:
        dist = importlib.metadata.distribution("headless-harness")
        if Path(cli.__file__).resolve() != dist.locate_file("harness/cli.py").resolve() or {
            e.name: e.value for e in dist.entry_points if e.group == "console_scripts"
        } != {"harness": "harness.cli:main", "harness-mcp": "harness.mcp_server:main"}:
            raise ValueError("Unexpected installed package or console entry points.")
    live = surface()
    matrix = cases(
        DOCS / "desktop-actions.tsv",
        json.loads((DOCS / "desktop-contracts.json").read_bytes()),
        live,
    )
    current = pins(live, matrix)
    if args.show_pins:
        print(json.dumps(current, sort_keys=True, indent=2))
        return
    check(current, json.loads((DOCS / "desktop-lock.json").read_bytes()))
    if args.export:
        print(json.dumps({"cases": matrix, "interfaces": live}, sort_keys=True, indent=2))
    else:
        print(f"Desktop inventory verified: {len(matrix)} planned cases")


if __name__ == "__main__":
    main()
