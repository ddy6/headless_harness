"""Operator-enrolled service rights and immutable predecessor notice history.

The private host adapter supplies effective evidence independently of the grant.
Only digests of the effective profile are needed. No alias selects a root or a destination.
"""

import json
import math

from . import batches, store
from .lanes import DIGEST, digest, exact, require, token

CATEGORIES = {"progress", "decision", "stopped", "completion"}


def category(value):
    value = "completion" if value == "complete" else value
    require(isinstance(value, str) and value in CATEGORIES, "Unknown notification category.")
    return value


def _hash(value):
    require(isinstance(value, str) and DIGEST.fullmatch(value), "Expected a private evidence pin.")
    return value


def private_json(path):
    from .migration import _unique

    try:
        return json.loads(batches._private(path), object_pairs_hook=_unique)
    except (OSError, ValueError, RecursionError, TypeError):
        raise store.StateConflict("Verify the private service evidence.") from None


def binding(db, lineage):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='service_ledgers'").fetchone():
        return db.execute("SELECT * FROM service_ledgers WHERE lineage=?", (lineage,)).fetchone()


def _schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS service_ledgers(
        lineage TEXT PRIMARY KEY,ledger TEXT UNIQUE,recipient TEXT UNIQUE,origin TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS service_aliases(
        name TEXT PRIMARY KEY,lineage TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS service_claims(
        id TEXT PRIMARY KEY,lineage TEXT,work TEXT,category TEXT,created REAL,state TEXT,
        UNIQUE(lineage,work,category))""")
    db.execute("""CREATE TABLE IF NOT EXISTS service_allowances(
        allowance TEXT PRIMARY KEY,scope TEXT UNIQUE)""")
    # A pre-protocol client cannot silently create a parallel grant after enrollment.
    db.execute("""CREATE TRIGGER IF NOT EXISTS service_protocol BEFORE INSERT ON service_grants
        WHEN json_extract(NEW.body,'$.grant.protocol') IS NOT 2
        BEGIN SELECT RAISE(ABORT,'Use the current service writer'); END""")


def enroll(db, pin, g, now):
    origin = g["custody"]["origin"]
    exact(origin, "ledger aliases recipient prior")
    ledger = token(origin["ledger"])
    recipient = _hash(origin["recipient"])
    names = origin["aliases"]
    require(
        isinstance(names, list)
        and g["seat"] in names
        and all(token(n) for n in names)
        and names == sorted(set(names))
        and isinstance(origin["prior"], list),
        "Review the complete ledger and sorted unique names.",
    )
    lineage = pin["lineage"]
    _schema(db)
    existing = binding(db, lineage)
    if existing:
        require(existing["origin"] == digest(origin), "Keep the original notification ledger.")
        return
    require(
        not db.execute(
            "SELECT 1 FROM service_grants WHERE json_extract(body,'$.owner.lineage')=?",
            (lineage,),
        ).fetchone()
        and not db.execute("SELECT 1 FROM service_events WHERE lineage=?", (lineage,)).fetchone(),
        "Keep existing fixture history isolated. Reconcile before enrollment.",
    )
    require(
        not db.execute(
            "SELECT 1 FROM service_ledgers WHERE ledger=? OR recipient=?", (ledger, recipient)
        ).fetchone(),
        "Ledger or recipient already assigned.",
    )
    db.execute(
        "INSERT INTO service_ledgers VALUES(?,?,?,?)", (lineage, ledger, recipient, digest(origin))
    )
    for name in names:
        require(
            not db.execute("SELECT 1 FROM service_aliases WHERE name=?", (name,)).fetchone()
            and not db.execute(
                "SELECT 1 FROM lineages WHERE alias=? AND id<>?", (name, lineage)
            ).fetchone(),
            "Conflicting service alias.",
        )
        db.execute("INSERT INTO service_aliases VALUES(?,?)", (name, lineage))
    for row in origin["prior"]:
        exact(row, "id work category created state")
        stamp = row["created"]
        require(
            type(stamp) in (int, float)
            and 0 <= stamp <= now
            and math.isfinite(stamp)
            and row["state"] in ("unknown", "denied", "accepted", "acknowledged"),
            "Review original attempts and clock.",
        )
        claim(
            db,
            lineage,
            token(row["id"]),
            token(row["work"]),
            category(row["category"]),
            stamp,
            row["state"],
        )


def claim(db, lineage, key, work, kind, stamp, state="reserved"):
    require(
        not db.execute("SELECT 1 FROM service_events WHERE id=?", (key,)).fetchone(), "Spent event."
    )
    require(
        not db.execute(
            "SELECT 1 FROM service_claims WHERE id=? OR (lineage=? AND work=? AND category=?)",
            (key, lineage, work, kind),
        ).fetchone(),
        "Service event or work already spent.",
    )
    db.execute(
        "INSERT INTO service_claims VALUES(?,?,?,?,?,?)", (key, lineage, work, kind, stamp, state)
    )


def validate(db, pin, g, target, *, now, grant=None):
    """Match each private host readback to the same exact role, generation and action."""
    bound = binding(db, pin["lineage"])
    if (
        not bound
        and db.execute("SELECT 1 FROM sqlite_master WHERE name='service_aliases'").fetchone()
    ):
        require(
            not db.execute("SELECT 1 FROM service_aliases WHERE name=?", (g["seat"],)).fetchone(),
            "Preserve the predecessor alias.",
        )
    if "custody" not in g:
        require(not bound, "Use the enrolled service ledger.")
        return
    scope = g["custody"]
    exact(scope, "origin rights loaded capability work allowance request")
    for k in ("capability", "work", "allowance"):
        token(scope[k])
    _hash(scope["request"])
    rights = scope["rights"]
    exact(
        rights,
        "sandbox network protected environment sockets approval reviewer local_binding targets",
    )
    for k in ("sandbox", "network", "protected", "environment", "sockets"):
        _hash(rights[k])
    require(
        rights["approval"] == "on-request"
        and rights["reviewer"] == "auto_review"
        and type(rights["local_binding"]) is bool
        and isinstance(rights["targets"], dict)
        and all(token(k) and _hash(v) for k, v in rights["targets"].items()),
        "Review effective service restrictions.",
    )
    destination = {k: v for k, v in g.items() if k not in ("protocol", "seat", "expiry", "custody")}
    require(
        rights["targets"].get(scope["capability"]) == digest([destination, target]),
        "Target outside the approved role.",
    )
    deployment = db.execute("SELECT id FROM deployment").fetchone()[0]
    expected = dict(
        deployment=deployment,
        owner=digest(pin),
        rights=rights,
        origin=digest(scope["origin"]),
        expiry=g["expiry"],
    )
    require(
        isinstance(scope["loaded"], str)
        and digest(private_json(scope["loaded"])) == digest(expected),
        "Loaded service policy, ledger or owner changed.",
    )
    if grant is None:
        enroll(db, pin, g, now)
    else:
        require(
            bound
            and bound["origin"] == expected["origin"]
            and db.execute(
                "SELECT 1 FROM service_allowances WHERE allowance=? AND scope=?",
                (scope["allowance"], grant),
            ).fetchone(),
            "Missing original service authority.",
        )


def allowance(db, g, key):
    if "custody" in g:
        value = g["custody"]["allowance"]
        db.execute("INSERT OR IGNORE INTO service_allowances VALUES(?,?)", (value, key))
        require(
            db.execute(
                "SELECT 1 FROM service_allowances WHERE allowance=? AND scope=?", (value, key)
            ).fetchone(),
            "Allowance already assigned.",
        )


def reserve(db, owner, g, args, now):
    lineage = owner["lineage"]
    key = args["id"]
    kind = args.get("category", g["kind"])
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='service_claims'").fetchone():
        require(
            not db.execute("SELECT 1 FROM service_claims WHERE id=?", (key,)).fetchone(),
            "Keep predecessor event IDs spent.",
        )
    if "custody" in g:
        require(
            not db.execute(
                "SELECT 1 FROM service_claims WHERE lineage=? AND created>?", (lineage, now)
            ).fetchone(),
            "Review the predecessor clock.",
        )
        scope = g["custody"]
        name = args.get("alias", g["seat"])
        require(token(name) in scope["origin"]["aliases"], "Wrong ledger alias.")
        request = {k: v for k, v in args.items() if k not in ("grant", "alias")}
        require(scope["request"] == digest(request), "Only the exact approved request may run.")
        if kind == "progress":
            require(
                not db.execute(
                    """SELECT 1 FROM service_claims WHERE lineage=?
                    AND category='progress' AND created>?""",
                    (lineage, now - 900),
                ).fetchone(),
                "Progress cooldown active.",
            )
        claim(db, lineage, key, scope["work"], kind, now)
    else:
        require("alias" not in args, "A ledger alias needs enrollment.")


def inventory(db, lineage):
    row = binding(db, lineage)
    if not row:
        return None
    claims = [
        tuple(r)
        for r in db.execute(
            "SELECT id,work,category,created,state FROM service_claims WHERE lineage=? ORDER BY rowid",
            (lineage,),
        )
    ]
    events = [
        tuple(r)
        for r in db.execute(
            "SELECT id,scope,epoch,actor,request,state,receipt FROM service_events WHERE lineage=? ORDER BY rowid",
            (lineage,),
        )
    ]
    grants = [
        tuple(r)
        for r in db.execute(
            "SELECT id,revoked FROM service_grants WHERE json_extract(body,'$.owner.lineage')=? ORDER BY rowid",
            (lineage,),
        )
    ]
    return dict(
        origin=row["origin"],
        spent=len(claims),
        claims=digest(claims),
        records=digest([events, grants]),
        unknown=sum(r[-2] == "unknown" for r in events),
        prior_unknown=sum(r[-1] == "unknown" for r in claims),
    )
