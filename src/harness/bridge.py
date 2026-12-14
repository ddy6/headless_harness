"""One private outbox and inbox for cooperating original and managed launchers.

The embedding owner authenticates each port off-wire. It serializes membership,
current permissions, first-handle inspection, launch, and every delivery route
under the same boundary. A public socket or an alias is never an actor proof.
"""

import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from . import discovery, graph, named, store
from .custody import _file, digest, require
from .lanes import exact, token

PEER = {"request", "reply", "blocker", "handoff", "status"}
NOTICE = {"progress", "decision", "stopped", "completion"}


@dataclass(frozen=True)
class Binding:
    name: str
    protocol: str
    deployment: str
    lineage: str
    generation: int
    thread: str
    writer: str
    authority: str  # loaded rights, workspace and policy revision
    communicator: str | None = None
    sidecar: bool = False


@dataclass(frozen=True)
class Caller:
    binding: Binding
    thread: str
    operator: bool = False


@dataclass(frozen=True)
class Grant:
    allowance: str
    route: str
    expires: int
    # Exact instruction approved by the original owner, including assignment and endpoints.
    instruction: str


class _Window:
    """Carry one exclusive cutoff through callbacks, ancestry and transaction boundaries."""

    def __init__(self):
        self.last = time.time()
        self.expires = None

    def bind(self, doc):
        require(self.last < doc["expires"] < 2**63, "Expired bridge operation.")
        self.expires = doc["expires"]
        self.check()

    def check(self, floor=None):
        now = time.time()
        require(now >= self.last and (floor is None or now >= floor), "Clock moved backwards.")
        require(self.expires is None or now < self.expires, "Expired bridge operation.")
        self.last = now
        return now

    def release(self, result, handoff=None):
        # Closing a transaction or releasing the owner's fence may itself block.
        if isinstance(result, dict) and "claim" in result:
            self.check()
            # An enclosing encoder must check the same clock and cutoff again
            # once the protected bytes are ready for the caller.
            if handoff is not None:
                handoff.callback(self.check)
        return result


def _permission(host, doc):
    instruction = {k: v for k, v in doc.items() if k not in ("grant", "permission")}
    proof = host.grant(json.loads(store.encoded(instruction)))
    src = doc["source"]
    if doc["op"] != "peer":
        route = doc["op"]
    elif doc["actor"] != src["thread"]:
        route = "assigned"
    elif src["sidecar"]:
        route = "on-demand"
    elif src["communicator"]:
        route = "unattempted-fallback"
    else:
        route = "direct"
    require(
        isinstance(proof, Grant)
        and proof.route == route
        and proof.instruction == digest(instruction)
        and type(proof.expires) is int
        and proof.expires >= doc["expires"],
        "Verify the original assignment, route and allowance.",
    )
    return token(proof.allowance), digest(asdict(proof))


_SCHEMA = """
CREATE TABLE roster(name TEXT PRIMARY KEY,pin TEXT UNIQUE,root TEXT UNIQUE);
CREATE TABLE envelopes(
 id TEXT PRIMARY KEY,ticket TEXT UNIQUE,document TEXT NOT NULL,
 sender TEXT NOT NULL,recipient TEXT NOT NULL,reply_to TEXT UNIQUE,
 prepared REAL NOT NULL,intent REAL,result TEXT,claim TEXT UNIQUE,acked REAL,
 consumed_turn TEXT UNIQUE,claimed_at REAL,
 CHECK ((claim IS NULL) = (claimed_at IS NULL)));
CREATE TRIGGER immutable BEFORE UPDATE OF id,ticket,document,sender,recipient,reply_to,prepared
 ON envelopes BEGIN SELECT RAISE(ABORT,'immutable preparation'); END;
CREATE TRIGGER retained BEFORE DELETE ON envelopes BEGIN SELECT RAISE(ABORT,'spent ID'); END;
CREATE TABLE identity(pin TEXT);
CREATE UNIQUE INDEX allowance ON envelopes(json_extract(document,'$.grant'));
PRAGMA user_version=2;
"""


class Bridge:
    @classmethod
    def provision(cls, home, bindings):
        path = Path(home) / "bridge.sqlite"
        require(
            path.is_absolute()
            and graph.require_private_path(path) == path
            and discovery._private_node(path.parent, directory=True),
            "Private owner home required.",
        )
        actors = set()
        pins = {}
        for b in bindings:
            require(
                isinstance(b, Binding)
                and b.name == named.normalize(b.name)
                and b.protocol in ("legacy", "managed")
                and type(b.generation) is int
                and b.generation > 0
                and type(b.sidecar) is bool
                and not (b.sidecar and b.communicator)
                and b.name not in pins,
                "Ambiguous bridge roster.",
            )
            for value in (b.deployment, b.lineage, b.writer, b.authority, b.thread):
                token(value)
            for actor in (b.thread,) if b.communicator is None else (b.thread, b.communicator):
                require(token(actor) not in actors, "Repeated native identity.")
                actors.add(actor)
            pins[b.name] = b
        require(pins, "Missing bridge roster.")
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(_SCHEMA)
            db.execute("INSERT INTO identity VALUES (?)", (digest(_file(path)),))
            db.executemany(
                "INSERT INTO roster VALUES (?,?,?)",
                [(n, store.encoded(asdict(b)), b.thread) for n, b in pins.items()],
            )
        return cls(home)

    def __init__(self, home):
        self.path = Path(home) / "bridge.sqlite"
        self.identity = _file(self.path)

    @contextmanager
    def _tx(self, write=False, window=None):
        require(_file(self.path) == self.identity, "Bridge ledger replaced.")
        uri = self.path.as_uri() + ("?mode=rw" if write else "?mode=ro")
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                require(
                    (version == 2 or (version == 1 and not write and window is None))
                    and db.execute("SELECT pin FROM identity").fetchone()[0]
                    == digest(self.identity),
                    "Use the original bridge and compatible reader.",
                )
                yield db
                require(_file(self.path) == self.identity, "Bridge ledger changed.")
                if window is not None and window.expires is not None:
                    window.check()

    def request(self, host, caller, request, *, handoff=None):
        """The same entry for native callbacks, compatible inboxes and operator ports."""
        window = _Window()
        with host.boundary():
            result = self._request(host, caller, request, window)
        return window.release(result, handoff)

    def _request(self, host, caller, req, window):
        require(isinstance(req, dict), "Require one bridge request.")
        op = req.get("op")
        origin = caller.binding
        require(
            type(caller.operator) is bool
            and caller.thread is not None
            and caller.thread in (origin.thread, origin.communicator),
            "Wrong original caller.",
        )
        child = caller.thread != origin.thread
        if caller.operator and not child and op == "status":
            exact(req, "op id")
            with self._tx() as db:
                row = _get(db, req["id"])
                doc = json.loads(row["document"])
                require(
                    doc["op"] == "resume"
                    and doc["target"] == asdict(origin)
                    and _current(db, host, origin.name)[0] == origin,
                    "Wrong original resume.",
                )
                return _receipt(row)
        if op in ("list", "status", "pickup", "ack"):
            require(not child and not caller.operator, "Original recipient or sender required.")
            mutate = op in ("pickup", "ack")
            with self._tx(mutate, window if mutate else None) as db:
                return _read(db, host, origin, req, window)
        require(
            op in ("peer", "resume", "notify")
            and (op == "resume") == caller.operator
            and (not child or op == "peer"),
            "Wrong actor for this channel.",
        )
        exact(req, "op id to kind body expires", "reply_to confirm")
        key = token(req["id"])
        kind = token(req["kind"])
        if op == "notify" and kind == "complete":
            kind = "completion"
            req = dict(req, kind=kind)
        body = req["body"]
        require(
            isinstance(body, str)
            and body.strip()
            and len(body.encode()) <= 4096
            and "\x00" not in body
            and type(req["expires"]) is int,
            "Invalid body or expiry.",
        )
        reply = token(req["reply_to"]) if "reply_to" in req else None
        require((kind == "reply") == bool(reply), "Use a correlated reply.")
        require(named.normalize(req["to"]) == req["to"], "Use the enrolled destination.")
        if op == "peer":
            require(
                kind in PEER and origin.name != req["to"], "Use native collaboration within a tree."
            )
        else:
            require(
                req["to"] == origin.name
                and (
                    op == "resume"
                    and kind == "input"
                    or op == "notify"
                    and kind in NOTICE
                    and len(body) <= 400
                    and body.isprintable()
                ),
                "Invalid original resume or human notification.",
            )
        confirm = req.get("confirm")
        with self._tx(confirm is not None, window) as db:
            src, _ = _current(db, host, origin.name)
            window.check()
            dest, state = _current(db, host, req["to"])
            window.check()
            require(src == origin, "Stale sender.")
            doc = {k: v for k, v in req.items() if k != "confirm"}
            doc.update(
                source=asdict(src),
                target=asdict(dest),
                actor=caller.thread,
                ledger=digest(self.identity),
                body_hash=store.fingerprint(body),
            )
            # Both the class and this exact assignment must be approved off-wire.
            doc["grant"], doc["permission"] = _permission(host, doc)
            ticket = digest(doc)
            prior = db.execute("SELECT * FROM envelopes WHERE id=?", (key,)).fetchone()
            if prior:
                require(prior["ticket"] == ticket and confirm == ticket, "ID already reserved.")
                if prior["intent"] is not None:
                    return _receipt(prior)
            window.bind(doc)
            if prior:
                window.check(prior["prepared"])
            _eligible(db, host, doc, window)
            if confirm is None:
                return dict(
                    id=key,
                    ticket=ticket,
                    kind=kind,
                    target=dest.thread,
                    generation=dest.generation,
                    expires=req["expires"],
                    state=state,
                    body_hash=doc["body_hash"],
                )
            require(confirm == ticket, "Review the original route, generation and message.")
            if not prior:
                require(
                    not db.execute(
                        "SELECT 1 FROM envelopes WHERE json_extract(document,'$.grant')=?",
                        (doc["grant"],),
                    ).fetchone(),
                    "This assignment already reserved its route.",
                )
                encoded = store.encoded(doc)
                db.execute(
                    """INSERT INTO envelopes(id,ticket,document,sender,recipient,reply_to,prepared)
                             VALUES(?,?,?,?,?,?,?)""",
                    (key, ticket, encoded, src.name, dest.name, reply, window.check()),
                )
        # An interrupted preparation has no permission to submit a different body.
        with self._tx(True, window) as db:
            row = _get(db, key)
            require(row["ticket"] == ticket, "Changed preparation.")
            if row["intent"] is not None:
                return _receipt(row)
            window.check(row["prepared"])
            state = _eligible(db, host, doc, window)
            deferred = op == "peer" and state in ("busy", "waiting")
            if op == "notify" and kind == "progress":
                require(
                    not db.execute(
                        """SELECT 1 FROM envelopes WHERE sender=? AND intent>?
                         AND json_extract(document,'$.kind')='progress'""",
                        (src.name, window.check() - 900),
                    ).fetchone(),
                    "Progress notification quiet period.",
                )
            result = store.encoded({"status": "inbox"}) if deferred else None
            db.execute(
                "UPDATE envelopes SET intent=?,result=? WHERE id=?",
                (window.check(), result, key),
            )
            if deferred:
                return _receipt(_get(db, key))
        # Intent survives even a process exit inside submit. A peer hint carries no body.
        pin = dict(id=key, ticket=ticket, thread=dest.thread, generation=dest.generation, op=op)
        packet = dict(**pin, kind=kind, expires=doc["expires"])
        if op != "peer":
            packet["body"] = body
        window.check()
        result = host.submit(packet)
        require(
            isinstance(result, dict)
            and result.keys() == pin.keys() | {"status"}
            and result["status"] in ("denied", "queued" if op != "notify" else "sent")
            and store.encoded(result) == store.encoded(dict(**pin, status=result["status"])),
            "Delivery uncertain. Inspect the spent intent.",
        )
        with self._tx(True, window) as db:
            window.check()
            require(
                db.execute(
                    """UPDATE envelopes SET result=? WHERE id=? AND ticket=?
                    AND intent IS NOT NULL AND result IS NULL""",
                    (store.encoded(result), key, ticket),
                ).rowcount
                == 1,
                "Inspect original receipt.",
            )
            return _receipt(_get(db, key))


def _get(db, key):
    row = db.execute("SELECT * FROM envelopes WHERE id=?", (token(key),)).fetchone()
    require(
        row and digest(json.loads(row["document"])) == row["ticket"], "Unknown or changed envelope."
    )
    return row


def _current(db, host, name):
    row = db.execute("SELECT pin FROM roster WHERE name=?", (name,)).fetchone()
    require(row, "Unknown original recipient.")
    binding, state = host.observe(name)
    require(
        row
        and isinstance(binding, Binding)
        and binding.name == name
        and row["pin"] == store.encoded(asdict(binding))
        and state in ("idle", "busy", "waiting", "ready"),
        "Unverified original owner.",
    )
    return binding, state


def _eligible(db, host, doc, window, *, reading=False):
    src, source_state = _current(db, host, doc["source"]["name"])
    window.check()
    dest, state = _current(db, host, doc["to"])
    window.check()
    require(
        asdict(src) == doc["source"]
        and asdict(dest) == doc["target"]
        and _permission(host, doc) == (doc["grant"], doc["permission"]),
        "Expired, revoked or changed direction.",
    )
    window.check()
    if reading:
        require(state in ("busy", "idle"), "Inspect the original return first.")
    elif doc["op"] == "resume":
        require(state == "ready", "Exact READY resume required.")
    else:
        require(
            source_state in ("busy", "idle") and state != "ready", "Inspect original work first."
        )
    if doc.get("reply_to"):
        row = _get(db, doc["reply_to"])
        original = json.loads(row["document"])
        require(
            row["acked"] is not None
            and original["op"] == "peer"
            and not original.get("reply_to")
            and original["target"] == doc["source"]
            and original["source"] == doc["target"]
            and doc["expires"] <= original["expires"]
            and not db.execute(
                "SELECT 1 FROM envelopes WHERE reply_to=? AND id!=?", (row["id"], doc["id"])
            ).fetchone(),
            "No matching open reply grant.",
        )
        window.check(row["acked"])
        _eligible(db, host, original, window, reading=True)
    return state


def _receipt(row):
    doc = json.loads(row["document"])
    return dict(
        id=row["id"],
        ticket=row["ticket"],
        kind=doc["kind"],
        sender=row["sender"],
        to=row["recipient"],
        reply_to=row["reply_to"],
        expires=doc["expires"],
        state=json.loads(row["result"])["status"]
        if row["result"]
        else ("unknown" if row["intent"] is not None else "prepared"),
        claimed=row["claim"] is not None,
        acknowledged=row["acked"] is not None,
    )


def _read(db, host, origin, req, window):
    op = req["op"]
    exact(req, {"list": "op", "status": "op id", "pickup": "op id", "ack": "op id claim"}[op])
    binding, state = _current(db, host, origin.name)
    require(
        binding == origin and state in ("idle", "busy"),
        "Verify the original reader and work first.",
    )
    if op == "list":
        rows = db.execute(
            """SELECT id FROM envelopes WHERE recipient=? AND intent IS NOT NULL
                        AND acked IS NULL AND json_extract(document,'$.op')='peer'
                        AND json_extract(document,'$.expires')>? ORDER BY intent,id LIMIT 100""",
            (origin.name, time.time()),
        )
        return [_receipt(_get(db, row[0])) for row in rows]
    row = _get(db, req["id"])
    if op == "status":
        require(origin.name in (row["sender"], row["recipient"]), "Foreign receipt.")
        return _receipt(row)
    doc = json.loads(row["document"])
    window.check()
    require(
        row["intent"] is not None
        and row["recipient"] == origin.name
        and doc["op"] in ("peer", "resume"),
        "Wrong inbox or unpublished item.",
    )
    window.bind(doc)
    for field in ("prepared", "intent", "claimed_at", "acked"):
        window.check(row[field])
    _eligible(db, host, doc, window, reading=True)
    if doc["op"] == "resume":
        proof = host.consumed(origin, row["id"], row["ticket"], doc["body_hash"])
        window.check()
        require(
            _receipt(row)["state"] == "queued"
            and isinstance(proof, dict)
            and token(proof.get("turn"))
            and store.encoded(proof)
            == store.encoded(
                dict(
                    id=row["id"],
                    ticket=row["ticket"],
                    thread=origin.thread,
                    generation=origin.generation,
                    body_hash=doc["body_hash"],
                    turn=proof["turn"],
                )
            )
            and row["consumed_turn"] in (None, proof["turn"]),
            "Verify the original queued input on the resumed turn.",
        )
        if not row["consumed_turn"]:
            require(
                not db.execute(
                    "SELECT 1 FROM envelopes WHERE consumed_turn=?", (proof["turn"],)
                ).fetchone(),
                "Turn already consumed.",
            )
            window.check()
            db.execute(
                "UPDATE envelopes SET consumed_turn=? WHERE id=?", (proof["turn"], row["id"])
            )
    if op == "pickup":
        require(row["acked"] is None, "Already acknowledged.")
        if not row["claim"]:
            db.execute(
                "UPDATE envelopes SET claim=?,claimed_at=? WHERE id=?",
                (store.new_id(), window.check(), row["id"]),
            )
        row = _get(db, row["id"])
        result = dict(**_receipt(row), claim=row["claim"])
        # Queued input is already on the native turn. Never replay it as inbox text.
        if doc["op"] == "peer":
            window.check()
            result["body"] = doc["body"]
            result["actor"] = doc["actor"]
        return result
    require(row["claim"] and row["claim"] == req["claim"], "Wrong claim.")
    if row["acked"] is None:
        db.execute("UPDATE envelopes SET acked=? WHERE id=?", (window.check(), row["id"]))
    return _receipt(_get(db, row["id"]))
