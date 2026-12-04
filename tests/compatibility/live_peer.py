"""A cooperative, synthetic-only two-seat mailbox for the S00 experiment."""

import argparse
import json
import math
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from time import monotonic, monotonic_ns, sleep, time_ns

REQUEST = "Choose blue or green for this disposable fixture. Reply with one word."
CHOICES = ("blue", "green")
SEAT_ACTIONS = {
    "engine": {"join", "publish", "progress", "consume"},
    "review": {"join", "claim", "reply"},
}
POLL_ACTIONS = {"publish", "claim", "consume"}
SCHEMA = """
CREATE TABLE fixture (intent TEXT PRIMARY KEY, version INTEGER NOT NULL);
CREATE TABLE seats (seat TEXT PRIMARY KEY, root_id TEXT NOT NULL UNIQUE);
CREATE TABLE events (
    seq INTEGER PRIMARY KEY,
    step TEXT NOT NULL,
    step_id TEXT NOT NULL UNIQUE,
    seat TEXT NOT NULL REFERENCES seats(seat),
    root_id_hint TEXT NOT NULL,
    turn_id_hint TEXT,
    wall_ns INTEGER NOT NULL,
    monotonic_ns INTEGER NOT NULL,
    message_id TEXT,
    request_id TEXT,
    choice TEXT,
    progress_sum INTEGER,
    UNIQUE (seat, step)
);
"""


class FixtureError(ValueError):
    """The cooperative fixture cannot safely take the requested step."""


def private_path(path: Path, *, directory: bool = False) -> None:
    info = path.lstat()
    matches_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not matches_type or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise FixtureError(f"fixture {'directory' if directory else 'file'} must be owner-only")


def open_fixture(path: Path, *, read_only: bool = False) -> sqlite3.Connection:
    private_path(path.parent, directory=True)
    private_path(path)
    connection = sqlite3.connect(
        path.absolute().as_uri() + ("?mode=ro" if read_only else "?mode=rw"),
        uri=True,
        timeout=0,
        isolation_level=None,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def nonempty(value: str, label: str) -> str:
    if not value or value.strip() != value:
        raise FixtureError(f"{label} must be nonempty without surrounding whitespace")
    return value


def initialize(path: Path, intent: str, engine_root: str, review_root: str) -> dict:
    nonempty(intent, "intent")
    nonempty(engine_root, "engine root")
    nonempty(review_root, "review root")
    if engine_root == review_root:
        raise FixtureError("the two seats require distinct root IDs")
    private_path(path.parent, directory=True)
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with closing(open_fixture(path)) as connection:
        connection.executescript(SCHEMA)
        connection.execute("BEGIN IMMEDIATE")
        with connection:
            connection.execute("INSERT INTO fixture VALUES (?, 1)", (intent,))
            connection.executemany(
                "INSERT INTO seats VALUES (?, ?)",
                [("engine", engine_root), ("review", review_root)],
            )
    return {"state": "initialized", "intent_id": intent, "schema": 1}


def intent_id(connection: sqlite3.Connection) -> str:
    fixture = connection.execute("SELECT intent, version FROM fixture").fetchone()
    if fixture is None or fixture["version"] != 1:
        raise FixtureError("fixture initialization is incomplete or unsupported")
    return fixture["intent"]


def recorded(connection: sqlite3.Connection, seat: str, step: str) -> sqlite3.Row | None:
    return connection.execute(
        "SELECT * FROM events WHERE seat = ? AND step = ?", (seat, step)
    ).fetchone()


def verify_seat(
    connection: sqlite3.Connection, seat: str, root_hint: str | None, turn_hint: str | None
) -> str:
    binding = connection.execute("SELECT root_id FROM seats WHERE seat = ?", (seat,)).fetchone()
    if binding is None or root_hint != binding["root_id"]:
        raise FixtureError("CODEX_THREAD_ID is missing or differs from the registered seat")
    if turn_hint is not None:
        nonempty(turn_hint, "turn ID hint")
        conflict = connection.execute(
            "SELECT 1 FROM events WHERE seat = ? AND turn_id_hint <> ?", (seat, turn_hint)
        ).fetchone()
        if conflict is not None:
            raise FixtureError("supplied turn ID differs from the seat's prior hint")
    return binding["root_id"]


def append_step(
    connection: sqlite3.Connection,
    intent: str,
    seat: str,
    step: str,
    root_hint: str,
    turn_hint: str | None,
    *,
    message_id: str | None = None,
    request_id: str | None = None,
    choice: str | None = None,
    progress_sum: int | None = None,
) -> dict:
    connection.execute(
        """
        INSERT INTO events (step, step_id, seat, root_id_hint, turn_id_hint, wall_ns, monotonic_ns,
                            message_id, request_id, choice, progress_sum)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            step,
            f"{intent}:{seat}:{step}",
            seat,
            root_hint,
            turn_hint,
            time_ns(),
            monotonic_ns(),
            message_id,
            request_id,
            choice,
            progress_sum,
        ),
    )
    return dict(recorded(connection, seat, step))


def take_step(
    connection: sqlite3.Connection,
    intent: str,
    seat: str,
    step: str,
    root_hint: str | None,
    turn_hint: str | None,
    choice: str | None,
) -> dict:
    root = verify_seat(connection, seat, root_hint, turn_hint)
    existing = recorded(connection, seat, step)
    if existing is not None:
        if step == "reply" and existing["choice"] != choice:
            raise FixtureError("a different reply is already recorded")
        return {"state": "already-recorded", "step_id": existing["step_id"]}
    if step != "join" and recorded(connection, seat, "join") is None:
        raise FixtureError(f"{seat} must join before {step}")

    request_id = f"{intent}:request"
    reply_id = f"{intent}:reply"

    def append(name: str, **fields) -> dict:
        return append_step(connection, intent, seat, name, root, turn_hint, **fields)

    if step == "join":
        event = append(step)
    elif step == "publish":
        if recorded(connection, "review", "join") is None:
            return {"state": "pending", "reason": "review has not joined"}
        event = append(step, message_id=request_id)
    elif step == "progress":
        if recorded(connection, "engine", "publish") is None:
            raise FixtureError("engine must publish before recording independent progress")
        event = append(step, progress_sum=sum(range(1, 8)))
    elif step == "claim":
        if recorded(connection, "engine", "publish") is None:
            return {"state": "pending", "reason": "request has not been published"}
        event = append(step, message_id=request_id)
        return {"state": "recorded", "event": event, "request": REQUEST}
    elif step == "reply":
        if recorded(connection, "review", "claim") is None:
            raise FixtureError("review must claim before using its decision in a reply")
        decision = append("decision", message_id=request_id, choice=choice)
        event = append(step, message_id=reply_id, request_id=request_id, choice=choice)
        return {"state": "recorded", "event": event, "decision_event": decision}
    else:
        if recorded(connection, "engine", "progress") is None:
            raise FixtureError("engine must record independent progress before consuming")
        reply = recorded(connection, "review", "reply")
        if reply is None:
            return {"state": "pending", "reason": "reply has not been published"}
        event = append(step, message_id=reply_id, request_id=request_id, choice=reply["choice"])
    return {"state": "recorded", "event": event}


def operate(
    path: Path,
    seat: str,
    step: str,
    *,
    turn_hint: str | None = None,
    choice: str | None = None,
    wait: float = 0,
) -> dict:
    if step not in SEAT_ACTIONS[seat]:
        raise FixtureError(f"{seat} cannot perform {step}")
    if not math.isfinite(wait) or not 0 <= wait <= 5 or (wait and step not in POLL_ACTIONS):
        raise FixtureError("publish, claim and consume accept a wait from 0 to 5 seconds")
    if step == "reply" and choice not in CHOICES:
        raise FixtureError("reply requires the fixed choice blue or green")
    deadline = monotonic() + wait
    root_hint = os.environ.get("CODEX_THREAD_ID")
    with closing(open_fixture(path)) as connection:
        while True:
            try:
                connection.execute("BEGIN IMMEDIATE")
                with connection:
                    result = take_step(
                        connection, intent_id(connection), seat, step, root_hint, turn_hint, choice
                    )
            except sqlite3.OperationalError as error:
                if getattr(error, "sqlite_errorcode", 0) & 0xFF not in {
                    sqlite3.SQLITE_BUSY,
                    sqlite3.SQLITE_LOCKED,
                }:
                    raise
                result = {"state": "pending", "reason": "fixture database busy"}
            remaining = deadline - monotonic()
            if result["state"] != "pending" or remaining <= 0:
                return result
            sleep(min(0.05, remaining))
            if monotonic() >= deadline:
                return result


def inspect(path: Path) -> dict:
    with closing(open_fixture(path, read_only=True)) as connection:
        connection.execute("BEGIN")
        with connection:
            return {
                "schema": 1,
                "intent_id": intent_id(connection),
                "scope": "cooperative-synthetic-mailbox",
                "bindings": dict(connection.execute("SELECT seat, root_id FROM seats")),
                "events": [
                    dict(event) for event in connection.execute("SELECT * FROM events ORDER BY seq")
                ],
            }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init")
    init.add_argument("--intent", required=True)
    init.add_argument("--engine-root", required=True)
    init.add_argument("--review-root", required=True)
    commands.add_parser("inspect")
    for step in sorted(set.union(*SEAT_ACTIONS.values())):
        command = commands.add_parser(step)
        command.add_argument("--seat", required=True, choices=SEAT_ACTIONS)
        command.add_argument("--turn-id", help="optional turn ID hint, corroborated separately")
        if step in POLL_ACTIONS:
            command.add_argument("--wait", type=float, default=0)
        if step == "reply":
            command.add_argument("--choice", choices=CHOICES, required=True)
    args = parser.parse_args()
    try:
        if args.command == "init":
            result = initialize(args.db, args.intent, args.engine_root, args.review_root)
        elif args.command == "inspect":
            result = inspect(args.db)
        else:
            result = operate(
                args.db,
                args.seat,
                args.command,
                turn_hint=args.turn_id,
                choice=getattr(args, "choice", None),
                wait=getattr(args, "wait", 0),
            )
    except (OSError, sqlite3.Error, ValueError) as error:
        print(json.dumps({"state": "error", "error": str(error)}))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
