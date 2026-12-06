"""Private workflow plans, guarded task occurrences and explicit review decisions."""

import json
import os
import re
import secrets
import sqlite3
import stat
from contextlib import closing, contextmanager
from pathlib import Path

from . import store

DATABASE = "graph.sqlite3"
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_OUTCOMES = {"work": {"done", "repeat", "block"}, "review": {"approve", "changes", "block"}}
_SCHEMA = (
    "CREATE TABLE revisions (id TEXT PRIMARY KEY, plan TEXT NOT NULL)",
    """CREATE TABLE occurrences (
        id INTEGER PRIMARY KEY AUTOINCREMENT, revision TEXT NOT NULL REFERENCES revisions(id),
        slice TEXT NOT NULL, node TEXT NOT NULL, seat TEXT NOT NULL, phase TEXT NOT NULL,
        token TEXT UNIQUE, lineage TEXT, epoch INTEGER, boundary TEXT, native_turn TEXT,
        operator INTEGER NOT NULL DEFAULT 0, outcome TEXT, handoff TEXT,
        UNIQUE(seat,lineage,epoch,boundary))""",
    """CREATE TABLE state (
        id INTEGER PRIMARY KEY CHECK(id=1), revision TEXT NOT NULL REFERENCES revisions(id),
        current INTEGER REFERENCES occurrences(id), paused INTEGER NOT NULL, blocked TEXT)""",
    """CREATE TABLE events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, occurrence INTEGER REFERENCES occurrences(id),
        kind TEXT NOT NULL, detail TEXT NOT NULL)""",
    "CREATE TABLE loops (node TEXT PRIMARY KEY, used INTEGER NOT NULL)",
    "CREATE INDEX events_occurrence ON events(occurrence)",
)


class GraphError(ValueError):
    """The requested plan or operation is invalid."""


class GraphConflict(GraphError):
    """A revision, occurrence or delivery requires reconciliation."""


def _name(value, label):
    if not isinstance(value, str) or _NAME.fullmatch(value) is None:
        raise GraphError(f"Choose a valid {label}.")
    return value


def _token(value, label):
    if (
        not isinstance(value, str)
        or not 0 < len(value) <= 256
        or any(ord(character) < 33 for character in value)
    ):
        raise GraphError(f"Supply the exact {label}.")
    return value


def _text(value, label, maximum):
    if not isinstance(value, str) or not value.strip():
        raise GraphError(f"Supply bounded, nonempty {label}.")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError:
        raise GraphError(f"Supply UTF-8 {label}.") from None
    if size > maximum:
        raise GraphError(f"Supply bounded, nonempty {label}.")
    return value


def _evidence(value):
    if isinstance(value, str):
        return _text(value, "evidence", 16_384)
    if isinstance(value, dict) and value:
        try:
            clean = store.encoded(value)
        except (ValueError, TypeError, RecursionError):
            raise GraphError("Evidence must be serializable JSON.") from None
        if len(clean.encode("utf-8")) <= 16_384:
            return json.loads(clean)
    raise GraphError("Supply bounded, nonempty evidence.")


def validate(plan):
    """Return the canonical independent plan after validating the forward order and loops."""
    if (
        not isinstance(plan, dict)
        or set(plan) != {"schema", "slices"}
        or type(plan["schema"]) is not int
        or plan["schema"] != 1
        or not isinstance(plan["slices"], list)
        or not plan["slices"]
    ):
        raise GraphError("A graph plan requires schema 1 and ordered slices.")
    slices = set()
    known = {}
    count = 0
    for group in plan["slices"]:
        if (
            not isinstance(group, dict)
            or set(group) != {"id", "nodes"}
            or not isinstance(group["nodes"], list)
            or not group["nodes"]
        ):
            raise GraphError("Each slice requires an ID and ordered nodes.")
        name = _name(group["id"], "slice ID")
        if name in slices:
            raise GraphError("Graph slice IDs must be unique.")
        slices.add(name)
        for node in group["nodes"]:
            count += 1
            if count > 1024:
                raise GraphError("A plan can contain at most 1024 nodes.")
            _validate_node(node, known)
    try:
        serialized = store.encoded(plan)
    except (ValueError, TypeError, RecursionError):
        raise GraphError("A graph plan must be serializable JSON.") from None
    if len(serialized.encode("utf-8")) > 512 * 1024:
        raise GraphError("A graph plan may use up to 512 KiB.")
    return json.loads(serialized)


def _validate_node(node, known):
    fields = {"id", "kind", "seat", "task"}
    if not isinstance(node, dict) or not fields <= node.keys() <= fields | {
        "on_changes",
        "on_repeat",
    }:
        raise GraphError("Each node requires an ID, kind, seat and task.")
    name = _name(node["id"], "node ID")
    kind = node["kind"]
    if name in known or not isinstance(kind, str) or kind not in _OUTCOMES:
        raise GraphError("Use a unique node ID and the work or review kind.")
    _name(node["seat"], "seat")
    _text(node["task"], "task instructions", 16_384)
    for field, owner in (("on_changes", "review"), ("on_repeat", "work")):
        if field not in node:
            continue
        edge = node[field]
        if (
            kind != owner
            or not isinstance(edge, dict)
            or set(edge) != {"target", "limit"}
            or not isinstance(edge["target"], str)
            or not (
                known.get(edge["target"]) == "work"
                or (field == "on_repeat" and edge["target"] == name)
            )
            or type(edge["limit"]) is not int
            or not 1 <= edge["limit"] <= 100
        ):
            raise GraphError("Loop edges need an eligible work node and a budget of 1–100.")
    known[name] = kind


def _nodes(plan):
    return [(group["id"], node) for group in plan["slices"] for node in group["nodes"]]


def require_private_path(path):
    """Reject authoring paths inside a checkout or a Git metadata directory."""
    try:
        supplied = Path(os.path.abspath(Path(path).expanduser()))
        resolved = supplied.resolve()
        pending = [supplied, resolved]
        seen = set()
        while pending:
            target = pending.pop()
            for directory in (target, *target.parents):
                if directory in seen:
                    continue
                seen.add(directory)
                if directory.is_symlink():
                    linked = Path(os.path.abspath(directory.parent / directory.readlink()))
                    pending.extend((linked, directory.resolve()))
                if (
                    directory.name == ".git"
                    or os.path.lexists(directory / ".git")
                    or ((directory / "HEAD").is_file() and (directory / "objects").is_dir())
                    or ((directory / "commondir").is_file() and (directory / "gitdir").is_file())
                ):
                    raise GraphError("Keep private graph plans and state outside Git workspaces.")
    except (OSError, RuntimeError):
        raise GraphError("Cannot verify the private graph path.") from None
    return resolved


@contextmanager
def _connection(directory, *, write=False, create=False):
    if directory is None:
        yield None
        return
    path = Path(directory) / DATABASE
    try:
        if write and os.path.lexists(path.parent / "recovery.json"):
            raise GraphConflict("An isolated recovery directory is read-only.")
        try:
            info = path.lstat()
        except FileNotFoundError:
            if not create:
                yield None
                return
            store.private_dir(path.parent)
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
            info = path.lstat()
        store.private_dir(path.parent)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            raise GraphConflict("Graph state requires an owner-only regular file.")
        uri = path.absolute().as_uri() + ("?mode=rw" if write else "?mode=ro")
        with closing(sqlite3.connect(uri, uri=True, timeout=3, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            yield db
    except (OSError, sqlite3.Error, store.StateConflict):
        raise GraphConflict("The private graph store is unavailable.") from None


def _state(db, *, initialize=False):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version == 0 and not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
        if initialize:
            for statement in _SCHEMA:
                db.execute(statement)
            db.execute("PRAGMA user_version=1")
        return None
    if version != 1:
        raise GraphConflict("The private graph store has an unsupported schema.")
    return db.execute("SELECT * FROM state WHERE id=1").fetchone()


def _plan(db, state):
    return json.loads(
        db.execute("SELECT plan FROM revisions WHERE id=?", (state["revision"],)).fetchone()[0]
    )


def _current(db, state):
    return db.execute("SELECT * FROM occurrences WHERE id=?", (state["current"],)).fetchone()


def _project(row):
    if row is None:
        return None
    return {
        "occurrence": row["id"],
        "revision": row["revision"],
        "slice": row["slice"],
        "node": json.loads(row["node"]),
        "seat": row["seat"],
        "phase": row["phase"],
        "token": row["token"],
        "native_turn": row["native_turn"],
        "operator": bool(row["operator"]),
        "outcome": row["outcome"],
        "handoff": json.loads(row["handoff"]) if row["handoff"] is not None else None,
    }


def _cursor(db, state):
    return {
        "revision": state["revision"] if state is not None else None,
        "current": _project(_current(db, state)) if state is not None else None,
        "paused": bool(state["paused"]) if state is not None else False,
        "blocked": state["blocked"] if state is not None else None,
        "complete": state is not None and state["current"] is None,
    }


def _report(db, state):
    plan = _plan(db, state) if state is not None else None
    return {
        "schema": 1,
        **_cursor(db, state),
        "plan": plan,
        "seats": sorted({node["seat"] for _, node in _nodes(plan)}) if plan is not None else [],
        "history": [
            {**dict(row), "detail": json.loads(row["detail"])}
            for row in db.execute(
                """SELECT * FROM (SELECT seq,occurrence,kind,detail FROM events
                ORDER BY seq DESC LIMIT 100) ORDER BY seq"""
            )
        ]
        if state is not None
        else [],
    }


def report(directory):
    """Inspect the current plan, occurrence and latest private receipts without creating state."""
    with _connection(directory) as db:
        if db is None:
            return _report(None, None)
        db.execute("BEGIN")
        return _report(db, _state(db))


def cursor(directory):
    """Inspect the eligible occurrence without reading the plan or history."""
    with _connection(directory) as db:
        if db is None:
            return _cursor(None, None)
        db.execute("BEGIN")
        return _cursor(db, _state(db))


def draft(directory):
    """Read the editable plan and the exact revision required to apply it."""
    if directory is not None:
        require_private_path(directory)
    return report(directory)


def _event(db, occurrence, kind, detail):
    db.execute(
        "INSERT INTO events(occurrence,kind,detail) VALUES(?,?,?)",
        (occurrence, kind, store.encoded(detail)),
    )


def _queue(db, revision, slot, handoff=None):
    position = None
    if slot is not None:
        group, node = slot
        position = db.execute(
            """INSERT INTO occurrences(revision,slice,node,seat,phase,handoff)
            VALUES(?,?,?,?,'queued',?)""",
            (
                revision,
                group,
                store.encoded(node),
                node["seat"],
                store.encoded(handoff) if handoff is not None else None,
            ),
        ).lastrowid
    db.execute("UPDATE state SET current=? WHERE id=1", (position,))
    return position


def _last_handoff(db):
    found = db.execute(
        """SELECT o.node,e.detail FROM events e JOIN occurrences o ON o.id=e.occurrence
        WHERE e.kind='node-completed' ORDER BY e.seq DESC LIMIT 1"""
    ).fetchone()
    if found is None:
        return None
    previous = json.loads(found["detail"])
    return {
        "node": json.loads(found["node"])["id"],
        "outcome": previous["outcome"],
        "evidence": previous["evidence"],
    }


def _after_apply(db, state, old_nodes, new_nodes, revision):
    indexes = {node["id"]: index for index, (_, node) in enumerate(old_nodes)}
    attempted = db.execute("SELECT node FROM occurrences WHERE token IS NOT NULL")
    frozen = max((indexes[json.loads(row[0])["id"]] + 1 for row in attempted), default=0)

    def owners(prefix):
        return [(group, node["id"], node["kind"], node["seat"]) for group, node in prefix[:frozen]]

    if owners(old_nodes) != owners(new_nodes):
        raise GraphConflict("Keep the order, IDs, kinds and seats of attempted nodes.")
    current = _current(db, state)
    index = frozen
    if current is not None:
        index = indexes[json.loads(current["node"])["id"]]
        if current["phase"] != "queued":
            return
        handoff = json.loads(current["handoff"]) if current["handoff"] is not None else None
        db.execute("UPDATE occurrences SET phase='superseded' WHERE id=?", (current["id"],))
    else:
        handoff = _last_handoff(db)
    _queue(db, revision, new_nodes[index] if len(new_nodes) > index else None, handoff)


def apply(directory, plan, *, expected_revision):
    """Compare and apply a private plan while freezing all attempted work."""
    clean = validate(plan)
    if directory is None:
        raise GraphError("Register the deployment before applying a graph plan.")
    require_private_path(directory)
    canonical = store.encoded(clean)
    with _connection(directory, write=True, create=expected_revision is None) as db:
        if db is None:
            raise GraphConflict("The graph revision changed. Read a fresh draft.")
        with store.transaction(db):
            state = _state(db, initialize=expected_revision is None)
            previous = state["revision"] if state is not None else None
            if previous != expected_revision:
                raise GraphConflict("The graph revision changed. Read a fresh draft.")
            previous_plan = _plan(db, state) if state is not None else None
            if clean == previous_plan:
                return _report(db, state)
            revision = store.fingerprint((previous or "") + "\n" + canonical)
            db.execute(
                "INSERT INTO revisions VALUES(?,?) ON CONFLICT(id) DO NOTHING",
                (revision, canonical),
            )
            new_nodes = _nodes(clean)
            if state is None:
                db.execute("INSERT INTO state VALUES(1,?,NULL,0,NULL)", (revision,))
                _queue(db, revision, new_nodes[0])
            else:
                old_nodes = _nodes(previous_plan)
                db.execute("UPDATE state SET revision=? WHERE id=1", (revision,))
                _after_apply(db, state, old_nodes, new_nodes, revision)
            _event(db, None, "plan-applied", {"previous_revision": previous, "revision": revision})
            return _report(db, _state(db))


@contextmanager
def _write(directory):
    with _connection(directory, write=True) as db:
        if db is None:
            raise GraphError("Apply a graph plan first.")
        with store.transaction(db):
            state = _state(db)
            if state is None:
                raise GraphError("Apply a graph plan first.")
            yield db, state


def _scope(seat, lineage, epoch):
    _name(seat, "seat")
    _token(lineage, "lineage")
    if type(epoch) is not int or not 1 <= epoch < 2**63:
        raise GraphError("Supply the exact generation epoch.")


def reserve(directory, *, seat, lineage=None, epoch=None, boundary=None, operator=False):
    """Claim the next occurrence exactly once before any prompt delivery."""
    _name(seat, "seat")
    if operator:
        if lineage is not None or epoch is not None or boundary is not None:
            raise GraphError("An operator reservation cannot claim a native turn.")
    else:
        _scope(seat, lineage, epoch)
        _token(boundary, "native turn boundary")
    with _write(directory) as (db, state):
        current = _current(db, state)
        if state["paused"] or state["blocked"] or current is None:
            return None
        if current["phase"] != "queued" or current["seat"] != seat:
            return None
        if (
            not operator
            and db.execute(
                "SELECT 1 FROM occurrences WHERE seat=? AND lineage=? AND epoch=? AND boundary=?",
                (seat, lineage, epoch, boundary),
            ).fetchone()
        ):
            return None
        token = "g_" + secrets.token_urlsafe(24)
        db.execute(
            """UPDATE occurrences SET phase='reserved',token=?,lineage=?,epoch=?,boundary=?,
            operator=? WHERE id=?""",
            (token, lineage, epoch, boundary, operator, current["id"]),
        )
        _event(db, current["id"], "delivery-reserved", {"seat": seat, "operator": operator})
        return _project(_current(db, state))


def _claim(db, state, token):
    _token(token, "graph occurrence token")
    row = _current(db, state)
    if row is None or row["token"] != token:
        raise GraphConflict("The token does not name the current graph occurrence.")
    return row


def _set_delivery(db, row, disposition, native_turn, kind, **detail):
    if native_turn is not None:
        _token(native_turn, "native delivery turn")
    if disposition == "delivered" and not row["operator"] and native_turn is None:
        raise GraphError("Managed delivery requires the exact native turn.")
    if disposition != "delivered" and native_turn is not None:
        raise GraphError("A held delivery cannot claim a native turn.")
    db.execute(
        "UPDATE occurrences SET phase=?,native_turn=? WHERE id=?",
        (disposition, native_turn, row["id"]),
    )
    blocked = None if disposition == "delivered" else "delivery-" + disposition
    db.execute("UPDATE state SET blocked=? WHERE id=1", (blocked,))
    _event(db, row["id"], kind, {"disposition": disposition, **detail})


def delivery(directory, *, token, disposition, native_turn=None, compact=False):
    """Record the one native or operator dispatch outcome for a reserved occurrence."""
    if not isinstance(disposition, str) or disposition not in {"delivered", "denied", "unknown"}:
        raise GraphError("Choose a supported delivery disposition.")
    with _write(directory) as (db, state):
        row = _claim(db, state, token)
        if row["phase"] != "reserved":
            raise GraphConflict("The original delivery already has a disposition.")
        _set_delivery(db, row, disposition, native_turn, "delivery-recorded")
        return (_cursor if compact else _report)(db, _state(db))


def defer_unsubmitted(directory, *, token):
    """Yield a reserved graph step when competing native input won before any write."""
    with _write(directory) as (db, state):
        row = _claim(db, state, token)
        if row["phase"] != "reserved" or row["operator"]:
            raise GraphConflict("Only an unsubmitted managed reservation can yield its turn.")
        db.execute("UPDATE occurrences SET phase='not-submitted' WHERE id=?", (row["id"],))
        _event(db, row["id"], "operator-turn-won", {})
        handoff = json.loads(row["handoff"]) if row["handoff"] is not None else None
        _queue(db, state["revision"], (row["slice"], json.loads(row["node"])), handoff)


def _finish(db, state, row, outcome, proof, operator, native_turn):
    node = json.loads(row["node"])
    if not isinstance(outcome, str) or outcome not in _OUTCOMES[node["kind"]]:
        raise GraphError("Choose an outcome supported by this node kind.")
    slots = _nodes(_plan(db, state))
    index = next(i for i, (_, item) in enumerate(slots) if item["id"] == node["id"])
    next_slot = slots[index + 1] if index + 1 < len(slots) else None
    db.execute(
        "UPDATE occurrences SET phase='completed',outcome=? WHERE id=?", (outcome, row["id"])
    )
    _event(
        db,
        row["id"],
        "node-completed",
        {"outcome": outcome, "evidence": proof, "operator": operator, "native_turn": native_turn},
    )
    handoff = {"node": node["id"], "outcome": outcome, "evidence": proof}
    if outcome == "block":
        db.execute("UPDATE state SET paused=1,blocked='node-blocked' WHERE id=1")
    elif outcome in {"changes", "repeat"}:
        _loop(db, state, row, node, slots, handoff, outcome)
    else:
        _queue(db, state["revision"], next_slot, handoff)


def _loop(db, state, row, node, slots, handoff, outcome):
    review = outcome == "changes"
    edge = node.get("on_changes" if review else "on_repeat")
    if edge is None:
        db.execute(
            "UPDATE state SET paused=1,blocked=? WHERE id=1",
            ("change-edge-missing" if review else "repeat-edge-missing",),
        )
        return
    count = db.execute("SELECT used FROM loops WHERE node=?", (node["id"],)).fetchone()
    used = count["used"] if count is not None else 0
    if used >= edge["limit"]:
        db.execute("UPDATE state SET paused=1,blocked='loop-budget-exhausted' WHERE id=1")
        return
    target = next(slot for slot in slots if slot[1]["id"] == edge["target"])
    db.execute(
        """INSERT INTO loops VALUES(?,1) ON CONFLICT(node) DO UPDATE SET used=used+1""",
        (node["id"],),
    )
    _event(
        db,
        row["id"],
        "review-loop" if review else "work-loop",
        {"node": node["id"], "target": edge["target"], "used": used + 1},
    )
    _queue(db, state["revision"], target, handoff)


def complete(
    directory,
    *,
    token,
    outcome,
    evidence,
    seat=None,
    lineage=None,
    epoch=None,
    native_turn=None,
    operator=False,
    compact=False,
):
    """Complete or review the exact delivered occurrence with private evidence."""
    proof = _evidence(evidence)
    if not operator:
        _scope(seat, lineage, epoch)
        _token(native_turn, "native completion turn")
    with _write(directory) as (db, state):
        row = _claim(db, state, token)
        manual_resolution = operator and row["phase"] in ("awaiting-turn", "interrupted")
        if row["phase"] != "delivered" and not manual_resolution:
            raise GraphConflict("Reconcile the original delivery before completing this node.")
        if operator and seat is not None and seat != row["seat"]:
            raise GraphConflict("This occurrence belongs to its assigned seat.")
        if not operator and (
            row["operator"]
            or (seat, lineage, epoch) != (row["seat"], row["lineage"], row["epoch"])
            or native_turn != row["native_turn"]
        ):
            raise GraphConflict(
                "Only the assigned native seat and delivery turn own this occurrence."
            )
        if not operator:
            if (
                not isinstance(outcome, str)
                or outcome not in _OUTCOMES[json.loads(row["node"])["kind"]]
            ):
                raise GraphError("Choose an outcome supported by this node kind.")
            db.execute(
                "UPDATE occurrences SET phase='awaiting-turn',outcome=? WHERE id=?",
                (outcome, row["id"]),
            )
            _event(db, row["id"], "outcome-reported", {"outcome": outcome, "evidence": proof})
        else:
            if manual_resolution:
                db.execute("UPDATE state SET blocked=NULL WHERE id=1")
            _finish(db, state, row, outcome, proof, operator, native_turn)
        return (_cursor if compact else _report)(db, _state(db))


def end_turn(directory, *, token, native_turn, lineage, epoch, status):
    """Commit the reported decision only at the matching native completion."""
    with _write(directory) as (db, state):
        row = _claim(db, state, token)
        if row["phase"] != "awaiting-turn" or (
            row["native_turn"],
            row["lineage"],
            row["epoch"],
        ) != (native_turn, lineage, epoch):
            raise GraphConflict("The native boundary does not own this reported outcome.")
        if status == "completed":
            decision = db.execute(
                "SELECT detail FROM events WHERE occurrence=? AND kind='outcome-reported' ORDER BY seq DESC LIMIT 1",
                (row["id"],),
            ).fetchone()
            _finish(
                db,
                state,
                row,
                row["outcome"],
                json.loads(decision[0])["evidence"],
                False,
                native_turn,
            )
        else:
            db.execute("UPDATE occurrences SET phase='interrupted' WHERE id=?", (row["id"],))
            db.execute("UPDATE state SET paused=1,blocked='native-turn-interrupted' WHERE id=1")
            _event(db, row["id"], "native-turn-interrupted", {"turn": native_turn})
        return _cursor(db, _state(db))


def pause(directory, *, evidence):
    proof = _evidence(evidence)
    with _write(directory) as (db, state):
        if not state["paused"]:
            db.execute("UPDATE state SET paused=1 WHERE id=1")
            _event(db, state["current"], "paused", {"evidence": proof})
        return _report(db, _state(db))


def resume(directory, *, evidence):
    proof = _evidence(evidence)
    with _write(directory) as (db, state):
        row = _current(db, state)
        if state["blocked"] or (row is not None and row["phase"] == "reserved"):
            raise GraphConflict("Reconcile the held graph occurrence before resuming.")
        if state["paused"]:
            db.execute("UPDATE state SET paused=0 WHERE id=1")
            _event(db, state["current"], "resumed", {"evidence": proof})
        return _report(db, _state(db))


def reconcile(directory, *, token, disposition, evidence, native_turn=None):
    """Resolve one held occurrence using an explicit operator observation."""
    proof = _evidence(evidence)
    with _write(directory) as (db, state):
        row = _claim(db, state, token)
        node = json.loads(row["node"])
        if disposition in ("advance", "retry") and row["phase"] == "completed" and state["blocked"]:
            if native_turn is not None:
                raise GraphError("An operator decision cannot supply a new native turn.")
            slots = _nodes(_plan(db, state))
            index = next(i for i, (_, item) in enumerate(slots) if item["id"] == node["id"])
            index += int(disposition == "advance")
            handoff = _last_handoff(db)
            handoff["operator_decision"] = {"disposition": disposition, "evidence": proof}
            _queue(db, state["revision"], slots[index] if index < len(slots) else None, handoff)
        elif row["phase"] in {"reserved", "denied", "unknown"} and disposition == "delivered":
            _set_delivery(db, row, "delivered", native_turn, "delivery-reconciled", evidence=proof)
        elif row["phase"] in {"reserved", "denied", "unknown"} and disposition == "not-delivered":
            if native_turn is not None:
                raise GraphError("A refused delivery cannot supply a native turn.")
            db.execute("UPDATE occurrences SET phase='not-delivered' WHERE id=?", (row["id"],))
            handoff = json.loads(row["handoff"]) if row["handoff"] is not None else None
            _queue(db, state["revision"], (row["slice"], node), handoff)
        else:
            raise GraphConflict("The selected reconciliation does not match the held occurrence.")
        db.execute("UPDATE state SET paused=1,blocked=NULL WHERE id=1")
        _event(
            db, row["id"], "operator-reconciled", {"disposition": disposition, "evidence": proof}
        )
        return _report(db, _state(db))
