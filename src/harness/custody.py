"""In-place custody for a cooperating, single-gateway Codex owner.

Only the original authority installs and serves this registry. Neither a report
from a CLI client nor a stock app-server connection can establish exclusivity.
"""

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import UUID, uuid4

from . import discovery, graph, launch, named, store


def require(ok, reason):
    if not ok:
        raise store.StateConflict(reason)


def digest(value):
    return store.fingerprint(
        json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))
    )


def _uuid(value):
    return isinstance(value, str) and str(UUID(value)) == value and UUID(value).int != 0


@dataclass(frozen=True)
class Actor:
    thread: str
    parent: str | None
    slot: str
    lifecycle: str
    created: int
    source: object
    profile: str
    history: tuple[str, ...]
    archived: bool = False


@dataclass(frozen=True)
class Family:
    name: str
    generation: int
    authority: str
    provider: str
    checkout: str
    common: tuple
    worktree: tuple
    actors: tuple[Actor, ...]

    @property
    def root(self):
        return self.actors[0].thread


@dataclass(frozen=True)
class Observation:
    """Trusted readback inside the original launcher's exclusive boundary."""

    family: Family
    server_pid: int
    server_instance: str
    client_build: str
    server_build: str
    effective_profiles: dict[str, str]
    exclusive: bool
    complete: bool
    settled: bool
    supported: bool
    preferences: dict
    reconciled_attempt: str | None = None


def workspace(path):
    repo = discovery.discover(Path(path))
    require(repo.worktree == Path(path).resolve(strict=True), "Select the exact worktree root.")
    return tuple(launch.open_target(repo.common_dir)), tuple(launch.open_target(repo.worktree))


def _validate(family):
    require(
        isinstance(family, Family)
        and family.name == named.normalize(family.name)
        and type(family.generation) is int
        and family.generation > 0
        and family.actors
        and all(
            isinstance(k, str) and k.strip()
            for k in (family.authority, family.provider, family.checkout)
        ),
        "Require an original authority, provider and generation.",
    )
    require(
        Path(family.checkout).is_absolute()
        and (family.common, family.worktree) == workspace(family.checkout),
        "Original Git identity changed.",
    )
    ids = set()
    slots = set()
    for i, a in enumerate(family.actors):
        require(
            isinstance(a, Actor)
            and _uuid(a.thread)
            and a.thread not in ids
            and a.slot == named.normalize(a.slot)
            and a.slot not in slots
            and a.lifecycle in {"active", "optional", "historical", "retired"}
            and type(a.archived) is bool
            and (not a.archived or a.lifecycle in {"historical", "retired"})
            and type(a.created) is int
            and a.created > 0
            and a.source
            and isinstance(a.profile, str)
            and a.profile.strip()
            and a.history
            and all(
                isinstance(d, str) and len(d) == 64 and bytes.fromhex(d).hex() == d
                for d in a.history
            ),
            "Require unique original actors, creation times, profiles and history.",
        )
        if i == 0:
            require(
                a.parent is None and a.slot == "root" and a.lifecycle == "active",
                "Original root required.",
            )
        elif a.lifecycle in ("active", "optional"):
            require(a.parent == family.root, "Wrong native child parent.")
        else:
            require(a.parent is None or a.parent in ids, "Unresolved historical parent.")
        slots.add(a.slot)
        ids.add(a.thread)


def turn_digest(turn):
    """Hash native content without returning or storing it."""
    require(
        turn["status"] == "completed"
        and turn.get("error") is None
        and turn.get("itemsView") == "full"
        and isinstance(turn["items"], list)
        and turn["items"],
        "Incomplete or unsettled native history.",
    )
    return digest([turn["id"], turn["items"]])


def _pages(rpc, method, params):
    cursor = None
    seen = set()
    for _ in range(128):
        page = rpc(method, {**params, "limit": 64, **({"cursor": cursor} if cursor else {})})
        require(
            isinstance(page["data"], list) and len(page["data"]) <= 64, "Incomplete native page."
        )
        yield from page["data"]
        cursor = page["nextCursor"]
        if cursor is None:
            return
        require(
            isinstance(cursor, str) and cursor.strip() and cursor not in seen,
            "Invalid native cursor.",
        )
        seen.add(cursor)
    raise store.StateConflict("Native pagination exceeds verification limit.")


def history(rpc, thread):
    rows = list(_pages(rpc, "thread/turns/list", dict(threadId=thread, itemsView="full")))
    require(
        rows and all(_uuid(t["id"]) for t in rows) and len({t["id"] for t in rows}) == len(rows),
        "Missing or ambiguous native turns.",
    )
    return tuple(turn_digest(row) for row in reversed(rows))


def _pin(s):
    return digest(
        {
            k: v
            for k, v in asdict(s).items()
            if k not in ("preferences", "supported", "reconciled_attempt")
        }
    )


def _check_owner(s):
    require(
        s.exclusive is True, "Host cannot fence every launcher and client. Keep original custody."
    )
    require(s.complete is True, "Incomplete original inventory or authority.")
    require(
        s.settled is True,
        "Resolve clients, jobs, grants, pending effects and queue activity first.",
    )
    require(
        type(s.server_pid) is int
        and s.server_pid > 0
        and s.server_instance
        and s.client_build
        and s.server_build
        and s.client_build == s.server_build,
        "Unverified native endpoint or incompatible client and server.",
    )
    _validate(s.family)
    require(
        s.effective_profiles == {a.thread: a.profile for a in s.family.actors},
        "Effective authority differs from the registered family.",
    )
    require(
        isinstance(s.preferences, dict)
        and set(s.preferences) == {"model", "effort", "tier"}
        and all(v is None or isinstance(v, str) and len(v) <= 200 for v in s.preferences.values()),
        "Unsupported preference readback.",
    )


def _check_context(data, family):
    cwd = data.get("cwd")
    require(
        data.get("modelProvider") == family.provider
        and isinstance(cwd, str)
        and Path(cwd).is_absolute()
        and Path(cwd).resolve(strict=True) == Path(family.worktree[0]),
        "Wrong native provider or checkout.",
    )


def _check_thread(row, actor, family):
    """Check each native observation independently, before trusting a later read."""
    require(
        isinstance(row, dict)
        and row.get("id") == actor.thread
        and "parentThreadId" in row
        and row["parentThreadId"] == actor.parent
        and digest(row.get("source")) == digest(actor.source)
        and row.get("ephemeral") is False
        and "forkedFromId" in row
        and row["forkedFromId"] is None
        and "attachedToThreadId" in row
        and row["attachedToThreadId"] is None,
        "Incomplete or conflicting native identity. Reconcile with the original owner.",
    )
    require(
        type(row.get("createdAt")) is int and row["createdAt"] == actor.created,
        "Native creation time differs. Reconcile with the original owner.",
    )
    _check_context(row, family)


def _inventory(rpc, family):
    # Direct metadata reads alone cannot detect an omitted child. Query both
    # partitions and include subagents across providers, beyond default filters.
    kinds = [
        "cli",
        "vscode",
        "exec",
        "appServer",
        "subAgent",
        "subAgentReview",
        "subAgentCompact",
        "subAgentThreadSpawn",
        "subAgentOther",
        "unknown",
    ]
    actors = {a.thread: a for a in family.actors}
    for archived in (False, True):
        filters = dict(archived=archived, sourceKinds=kinds, modelProviders=[])
        expected = {a.thread for a in family.actors if a.archived == archived}
        # ID search can omit subagents without a standalone user turn.
        # Use it only for roots, then require the exact descendant set.
        ids = [a.thread for a in family.actors if a.parent is None]
        require(len(family.actors) <= 100, "Family exceeds native inventory limit.")

        def match(target, **query):
            rows = list(_pages(rpc, "thread/list", {**filters, **query}))
            require(
                len(rows) == len(target) and {r["id"] for r in rows} == target,
                "Native roster or archive state differs from the registration.",
            )
            for row in rows:
                _check_thread(row, actors[row["id"]], family)

        match(expected.intersection(ids), includedThreadIds=ids)
        for root in (a for a in family.actors if a.parent is None):
            descendants = {root.thread}
            for a in family.actors:
                if a.parent in descendants:
                    descendants.add(a.thread)
            match((descendants - {root.thread}) & expected, ancestorThreadId=root.thread)


def _inspect(host, name, expected, watermark):
    s = host.observe(name)
    _check_owner(s)
    family = s.family
    require(
        family.name == name and digest(asdict(family)) == expected,
        "Original generation, family, checkout or authority changed.",
    )
    _inventory(host.rpc, family)
    loaded = list(_pages(host.rpc, "thread/loaded/list", {}))
    require(
        all(_uuid(k) for k in loaded) and len(loaded) == len(set(loaded)), "Ambiguous loaded set."
    )
    turns = {}
    inventory = []
    for a in family.actors:
        t = a.thread
        row = host.rpc("thread/read", dict(threadId=t, includeTurns=False))["thread"]
        _check_thread(row, a, family)
        state = "idle" if t in loaded else "notLoaded"
        require(
            row["status"]["type"] == state
            and (t not in loaded or not a.archived)
            and host.owners(t) == ({s.server_pid} if t in loaded else set()),
            "Busy actor or conflicting native writer.",
        )
        records = history(host.rpc, t)
        count, anchor = watermark[t]
        require(
            records[: len(a.history)] == a.history
            and len(records) >= count
            and digest(records[:count]) == anchor,
            "Prior native history changed.",
        )
        turns[t] = [len(records), digest(records)]
        inventory.append(
            dict(
                slot=a.slot,
                lifecycle=a.lifecycle,
                archived=a.archived,
                thread=digest(t),
                parent=digest(a.parent) if a.parent else None,
                created=a.created,
                source=digest(a.source),
                profile=digest(a.profile),
                status=state,
                turns=len(records),
            )
        )
    after = host.observe(name)
    _check_owner(after)
    require(_pin(after) == _pin(s), "Authority changed during native inspection.")
    return after, turns, inventory


_SCHEMA = """
CREATE TABLE actors (thread TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE receipts (name TEXT, seq INTEGER, body TEXT NOT NULL,
                       checksum TEXT UNIQUE NOT NULL, PRIMARY KEY(name, seq));
CREATE TRIGGER immutable BEFORE UPDATE ON receipts
BEGIN SELECT RAISE(ABORT, 'Immutable transfer receipt'); END;
CREATE TRIGGER retained BEFORE DELETE ON receipts
BEGIN SELECT RAISE(ABORT, 'Retain transfer receipt'); END;
"""


def _file(path):
    require(
        path.is_absolute()
        and graph.require_private_path(path) == path
        and discovery._private_node(path.parent, directory=True)
        and discovery._private_node(path, directory=False)
        and path.stat().st_nlink == 1,
        "Require the original private custody ledger outside Git.",
    )
    return launch.open_target(path)


def _append(db, old, action, phase, owner, **fields):
    record = {
        **old,
        "seq": old["seq"] + 1,
        "previous": old.get("receipt"),
        "action": action,
        "phase": phase,
        "owner": owner,
        **fields,
    }
    record.pop("receipt", None)
    checksum = digest(record)
    db.execute(
        "INSERT INTO receipts VALUES (?,?,?,?)",
        (record["name"], record["seq"], json.dumps(record), checksum),
    )
    return {**record, "receipt": checksum}


def _latest(db, name, identity):
    head = None
    for seq, body, checksum in db.execute(
        "SELECT seq,body,checksum FROM receipts WHERE name=? ORDER BY seq", (name,)
    ):
        event = json.loads(body)
        require(
            event["name"] == name
            and event["ledger"] == identity
            and event["seq"] == seq
            and seq == (head["seq"] + 1 if head else 1)
            and event["previous"] == (head["receipt"] if head else None)
            and digest(event) == checksum,
            "Invalid custody chain. Preserve the original ledger.",
        )
        head = {**event, "receipt": checksum}
    require(head, "Unknown original family. Never fall back to a fresh launch.")
    return head


def _review(record, pin):
    return digest([record["receipt"], pin, record["marks"]])


def _public(record):
    return {
        k: record[k]
        for k in (
            "name",
            "generation",
            "binding",
            "seq",
            "owner",
            "phase",
            "action",
            "previous",
            "receipt",
        )
    }


class Registry:
    """Single durable route selector embedded in the *original* launcher.

    Every open, including the old launcher's, enters the same owner boundary.
    The owner supplies a connected, authenticated RPC, never a client-provided
    executable, history, service address or authority assertion.
    """

    @classmethod
    def provision(cls, home, families):
        """One-time installation by the original owner during exclusive setup."""
        path = Path(home) / "native-custody.sqlite"
        require(
            path.is_absolute()
            and graph.require_private_path(path) == path
            and discovery._private_node(path.parent, directory=True),
            "Private authority home required.",
        )
        families = tuple(families)
        for f in families:
            _validate(f)
        require(
            families
            and len({f.name for f in families}) == len(families)
            and len({a.thread for f in families for a in f.actors})
            == sum(len(f.actors) for f in families),
            "Ambiguous family or actor registration.",
        )
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        registry = cls(home)
        with closing(sqlite3.connect(path)) as db:
            db.executescript(_SCHEMA)
            with db:
                for f in families:
                    marks = {a.thread: [len(a.history), digest(a.history)] for a in f.actors}
                    initial = dict(
                        name=f.name,
                        generation=f.generation,
                        binding=digest(asdict(f)),
                        seq=0,
                        ledger=registry.identity,
                        nonce=str(uuid4()),
                        marks=marks,
                    )
                    db.executemany("INSERT INTO actors VALUES (?,?)", [(t, f.name) for t in marks])
                    _append(db, initial, "register", "available", "original")
        return registry

    def __init__(self, home):
        self.path = Path(home) / "native-custody.sqlite"
        self.identity = _file(self.path)

    @contextmanager
    def _tx(self, name, *, write=False):
        require(_file(self.path) == self.identity, "Custody ledger replaced.")
        uri = self.path.as_uri() + ("?mode=rw" if write else "?mode=ro")
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                head = _latest(db, name, self.identity)
                require(
                    set(head["marks"])
                    == {
                        r[0] for r in db.execute("SELECT thread FROM actors WHERE name=?", (name,))
                    },
                    "Original actor index changed.",
                )
                yield db, head
                require(
                    _file(self.path) == self.identity, "Custody ledger replaced during operation."
                )

    def status(self, name):
        with self._tx(named.normalize(name)) as (_, head):
            return _public(head)

    def original(self, host, name, review):
        """Only the existing launcher calls this entry point."""
        return self._run(host, name, "original", review)

    def request(self, host, name, action="preview", ticket=None):
        require(
            action
            in {"preview", "status", "prepare", "adopt", "cancel", "restore", "resume", "recover"},
            "Unknown custody request.",
        )
        if action == "status":
            return self.status(name)
        return self._run(host, name, action, ticket)

    def _run(self, host, name, action, ticket):
        key = named.normalize(name)
        try:
            require(host.registry.identity == self.identity, "Wrong original authority ledger.")
            with host.boundary(key):
                with self._tx(key, write=action != "preview") as (db, h):
                    phase = h["phase"]
                    owner = h["owner"]
                    if action == "cancel":
                        require(
                            phase == "prepared" and ticket == h["receipt"],
                            "Cancel only the exact preparation.",
                        )
                        return _public(_append(db, h, action, "available", "original"))
                    require(
                        phase != "opening" or action == "recover",
                        "Uncertain open. Inspect status and reconcile with its owner.",
                    )
                    s, marks, inventory = _inspect(host, key, h["binding"], h["marks"])
                    require(
                        phase == "opening" or marks == h["marks"],
                        "Unaccounted native activity. Reconcile with the original owner.",
                    )
                    pin = _pin(s)
                    review = _review(h, pin)
                    if action == "preview":
                        return dict(
                            **_public(h),
                            review=review,
                            actors=inventory,
                            checkout=s.family.checkout,
                            authority=digest(s.family.authority),
                            common=s.family.common[0],
                            provider=s.family.provider,
                            preferences=s.preferences,
                            supported=s.supported is True,
                            selection_help=None
                            if s.supported is True
                            else (
                                "Choose an available selection on the same root with its original owner."
                            ),
                            server_build=s.server_build,
                        )
                    if action == "recover":
                        require(
                            phase == "opening" and ticket == h["receipt"] == s.reconciled_attempt,
                            "Require independent original-owner reconciliation of this exact open.",
                        )
                        return _public(_append(db, h, action, "available", owner, marks=marks))
                    if action == "restore":
                        require(
                            phase == "transferred"
                            and ticket == h["receipt"]
                            and marks == h["marks"],
                            "Restore only the unused transfer before the first effect.",
                        )
                        return _public(_append(db, h, action, "available", "original"))
                    require(
                        s.supported is True,
                        "Choose a supported selection on the original root and review again.",
                    )
                    if action == "prepare":
                        require(
                            phase == "available" and owner == "original" and ticket == review,
                            "Review this original generation again before preparing.",
                        )
                        return _public(
                            _append(db, h, action, "prepared", owner, marks=marks, pin=pin)
                        )
                    if action == "adopt":
                        require(
                            phase == "prepared"
                            and ticket == h["receipt"]
                            and pin == h["pin"]
                            and marks == h["marks"],
                            "Stale transfer. Cancel the exact preparation and review again.",
                        )
                        transfer = _append(db, h, action, "transferred", "harness")
                        return dict(_public(transfer), next_review=_review(transfer, pin))
                    route = "original" if action == "original" else "harness"
                    require(
                        phase in {"available", "transferred"}
                        and owner == route
                        and ticket == review,
                        "Route occupied, transferred or stale. Inspect custody status.",
                    )
                    # Commit the irreversible barrier before the first possible native effect.
                    intent = _append(db, h, action, "opening", route, marks=marks, pin=pin)
                return self._open(host, key, intent)
        except store.StateConflict:
            raise
        except Exception:
            # No RPC payload or private provider diagnostic crosses the gateway.
            raise store.StateConflict(
                "Unverified native authority or receipt. Inspect custody status. Do not replay."
            ) from None

    def _open(self, host, key, intent):
        def verify(*, attached=False):
            state, marks, roster = _inspect(host, key, intent["binding"], intent["marks"])
            require(
                _pin(state) == intent["pin"]
                and state.supported is True
                and (not attached or roster[0]["status"] == "idle"),
                "Writer or authority changed. Reconcile the recorded attempt.",
            )
            return state, marks

        s, marks = verify()
        require(marks == intent["marks"], "History advanced before attachment.")
        root = s.family.root
        reply = host.rpc("thread/resume", {"threadId": root, "excludeTurns": True})
        _check_thread(reply["thread"], s.family.actors[0], s.family)
        # The resume envelope also describes the active provider and workspace.
        _check_context(reply, s.family)
        require(
            host.owners(root) == {s.server_pid},
            "Unverified resumed writer. Reconcile without replay.",
        )
        attached, marks = verify(attached=True)
        require(marks == intent["marks"], "Unexpected activity during exact resume.")
        # The original owner authenticates the terminal and joins its detach.
        # It never receives an arbitrary command or payload from a socket request.
        require(
            host.interact(key, root, intent["receipt"]) is True,
            "Unconfirmed detach. Reconcile the open.",
        )
        final, marks = verify()
        with self._tx(key, write=True) as (db, h):
            require(h == intent, "Open receipt changed during attachment.")
            done = _append(db, h, "detached", "available", h["owner"], marks=marks)
            result = dict(
                **_public(done), at_resume=attached.preferences, preferences=final.preferences
            )
            # An ordinary return still goes through the full inspection. Bind it to
            # the new history watermark and this writer, never to old preferences.
            if done["owner"] == "harness":
                result["next_review"] = _review(done, _pin(final))
            return result
