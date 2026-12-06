"""Private, compare-and-swap graph plan commands for the operator CLI."""

import json
import os
import secrets
import stat
from pathlib import Path

_DRAFT_FORMAT = "harness-graph-draft-v1"


def register(commands, output_flag):
    parser = commands.add_parser("graph", help="edit and inspect a private workflow graph")
    actions = parser.add_subparsers(dest="graph_action", required=True)
    status = actions.add_parser("status", help="inspect the private graph cursor and history")
    output_flag(status)
    draft = actions.add_parser("draft", help="create a private editable plan draft")
    draft.add_argument(
        "--to", type=Path, help="new private draft path; defaults to deployment state"
    )
    output_flag(draft)
    apply_parser = actions.add_parser("apply", help="validate and compare-and-swap a private plan")
    apply_parser.add_argument(
        "plan", type=Path, help="owner-only JSON plan or draft file outside Git"
    )
    apply_parser.add_argument(
        "--expected-revision",
        help="required for a plain plan replacing an existing revision; drafts carry their base",
    )
    output_flag(apply_parser)
    reserve = actions.add_parser("reserve", help="reserve the current node for operator work")
    reserve.add_argument("--seat", required=True)
    output_flag(reserve)
    delivery = actions.add_parser("delivery", help="record the reserved operator delivery")
    delivery.add_argument("token")
    delivery.add_argument("disposition", choices=("delivered", "denied", "unknown"))
    output_flag(delivery)
    complete = actions.add_parser("complete", help="record an explicit operator node outcome")
    complete.add_argument("token")
    complete.add_argument("outcome", choices=("done", "repeat", "block", "approve", "changes"))
    complete.add_argument("--evidence", required=True, help="bounded private evidence or rationale")
    output_flag(complete)
    pause = actions.add_parser("pause", help="pause graph dispatch with an evidence note")
    pause.add_argument("--evidence", required=True)
    output_flag(pause)
    resume = actions.add_parser("resume", help="resume after reconciling held work")
    resume.add_argument("--evidence", required=True)
    output_flag(resume)
    reconcile = actions.add_parser("reconcile", help="resolve one held occurrence explicitly")
    reconcile.add_argument("token")
    reconcile.add_argument(
        "disposition", choices=("delivered", "not-delivered", "advance", "retry")
    )
    reconcile.add_argument("--evidence", required=True)
    reconcile.add_argument(
        "--native-turn", help="exact observed native delivery turn when reconciling a managed send"
    )
    output_flag(reconcile)
    return parser


def _private_input(path):
    from . import graph

    fd = None
    try:
        supplied = Path(os.path.abspath(Path(path).expanduser()))
        graph.require_private_path(supplied)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(supplied, flags)
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
            or info.st_size > 512 * 1024
        ):
            os.close(fd)
            fd = None
            raise ValueError(
                "The plan must be a single-link owner-only regular file outside Git workspaces."
            )
        current = supplied.lstat()
        if (
            not stat.S_ISREG(current.st_mode)
            or current.st_nlink != 1
            or (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)
        ):
            os.close(fd)
            fd = None
            raise ValueError("The private plan changed while it was being opened.")
        with os.fdopen(fd, "rb") as stream:
            fd = None
            raw = stream.read(512 * 1024 + 1)
    except OSError as error:
        if fd is not None:
            os.close(fd)
        raise ValueError("Cannot read the private graph plan.") from error
    if len(raw) > 512 * 1024:
        raise ValueError("A graph plan may use up to 512 KiB.")
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("The private graph plan must be valid UTF-8 JSON.") from error
    return value


def _write_draft(path, value):
    from . import graph

    try:
        graph.require_private_path(path)
        parent = path.parent.resolve(strict=True)
        target = parent / path.name
        flags = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY
        fd = os.open(target, flags, 0o600)
    except FileExistsError as error:
        raise ValueError("The draft already exists; choose another --to path.") from error
    except OSError as error:
        raise ValueError("Cannot create the private draft at that path.") from error
    encoded = (json.dumps(value, sort_keys=True, indent=2) + "\n").encode("utf-8")
    if len(encoded) > 512 * 1024:
        os.close(fd)
        target.unlink(missing_ok=True)
        raise ValueError("The graph draft may use up to 512 KiB.")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return target


def _template(directory, repo):
    from . import graph

    current = graph.draft(directory)
    if current["plan"] is not None:
        return current
    from .config import compile_portable, read_config

    config, _ = compile_portable(read_config(repo.worktree / ".harness"))
    seats = sorted(config["roots"])
    if not seats:
        raise ValueError("Configure at least one seat before drafting a graph.")
    work = {
        "id": "work-1",
        "kind": "work",
        "seat": seats[0],
        "task": "Replace with a bounded task.",
    }
    nodes = [work]
    if len(seats) > 1:
        nodes.append(
            {
                "id": "review-1",
                "kind": "review",
                "seat": seats[1],
                "task": "Review work-1 and record approve, changes or block.",
                "on_changes": {"target": "work-1", "limit": 2},
            }
        )
    return {**current, "plan": {"schema": 1, "slices": [{"id": "slice-1", "nodes": nodes}]}}


def _configured_seats(repo):
    from .config import compile_portable, read_config

    config, _ = compile_portable(read_config(repo.worktree / ".harness"))
    return set(config["roots"])


def dispatch(args, repo, directory):
    from . import graph

    try:
        return _dispatch(args, repo, directory, graph)
    except graph.GraphConflict as error:
        from .store import StateConflict

        raise StateConflict(str(error)) from error


def _dispatch(args, repo, directory, graph):
    action = args.graph_action
    if action == "status":
        return {"graph": graph.report(directory)}
    if action == "draft":
        if directory is None:
            raise ValueError("Register the deployment before creating a private graph draft.")
        state = _template(directory, repo)
        destination = args.to or (Path(directory) / f"graph-plan-{secrets.token_hex(6)}.json")
        envelope = {
            "format": _DRAFT_FORMAT,
            "expected_revision": state["revision"],
            "plan": state["plan"],
        }
        target = _write_draft(Path(destination).expanduser().absolute(), envelope)
        return {
            "graph_draft": {
                "path": str(target),
                "expected_revision": state["revision"],
                "plan": state["plan"],
                "message": "Edit the plan, then run harness graph apply with this file.",
            }
        }
    if action == "apply":
        if directory is None:
            raise ValueError("Register the deployment before applying a private graph.")
        value = _private_input(args.plan)
        expected = args.expected_revision
        if isinstance(value, dict) and value.get("format") == _DRAFT_FORMAT:
            if set(value) != {"format", "expected_revision", "plan"}:
                raise ValueError("The graph draft has an unsupported shape.")
            if expected is not None and expected != value["expected_revision"]:
                raise ValueError("--expected-revision conflicts with the draft's saved base.")
            expected = value["expected_revision"]
            plan = value["plan"]
        else:
            plan = value
            if expected is None:
                current_revision = graph.cursor(directory)["revision"]
                if current_revision is not None:
                    raise ValueError(
                        "A plain plan needs --expected-revision; use graph draft to save a guarded base."
                    )
        clean = graph.validate(plan)
        unknown_seats = sorted(
            {node["seat"] for group in clean["slices"] for node in group["nodes"]}
            - _configured_seats(repo)
        )
        if unknown_seats:
            raise ValueError(
                "The plan refers to seat(s) not configured in this deployment: "
                + ", ".join(unknown_seats)
            )
        return {"graph": graph.apply(directory, plan, expected_revision=expected)}
    if action == "reserve":
        if directory is None:
            raise ValueError("Register a deployment and apply a graph before reserving work.")
        return {"graph": graph.reserve(directory, seat=args.seat, operator=True)}
    if action == "delivery":
        return {"graph": graph.delivery(directory, token=args.token, disposition=args.disposition)}
    if action == "complete":
        return {
            "graph": graph.complete(
                directory,
                token=args.token,
                outcome=args.outcome,
                evidence=args.evidence,
                operator=True,
            )
        }
    if action == "pause":
        return {"graph": graph.pause(directory, evidence=args.evidence)}
    if action == "resume":
        return {"graph": graph.resume(directory, evidence=args.evidence)}
    if action == "reconcile":
        return {
            "graph": graph.reconcile(
                directory,
                token=args.token,
                disposition=args.disposition,
                evidence=args.evidence,
                native_turn=args.native_turn,
            )
        }
    raise ValueError("Unsupported graph command.")
