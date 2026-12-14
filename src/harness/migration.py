"""Owner-reviewed references for a fresh cutover. Never import native state or run a route."""

import hashlib
import json
import os
from pathlib import Path

from . import config, discovery, named, store, terminal_open
from .batches import _private
from .lanes import DIGEST, digest, exact, require, token


def sidecar(alias, confirm):
    """Give one unused alias its own private ledger and bind its canonical checkout."""
    repo = discovery.discover(Path.cwd())
    parent = discovery.deployment_for(repo)
    require(parent, "Initialize the primary checkout first.")

    def review():
        selected = discovery.for_seat(repo, alias)
        require(not selected.partition, "Independent seat already registered. Use team name.")
        compiled = config.compile_portable(
            config.read_config(repo.worktree / ".harness"), project=repo.worktree
        )[0]
        identity = named._identity(repo, compiled, alias, accept=True)
        require(
            identity["target"][0] == str(repo.worktree) and identity["provider"] == "codex",
            "Select a local managed Codex seat in this checkout.",
        )
        entries = named.links(parent.id)
        require(all(r["alias"] != alias for r in entries), "Choose a fresh unnamed seat.")
        return dict(
            identity=identity,
            configuration=compiled["digest"],
            name_revision=named.index()["revision"],
        )

    def unused(db):
        from . import family, repository_access

        require(
            not db.execute("SELECT 1 FROM lineages WHERE alias=?", (alias,)).fetchone()
            and not any((s["spec"] or {}).get("managed_development") for s in store.seats(db))
            and not family.selected(db, alias)
            and not repository_access.selected(db, repo.worktree, alias)["revision"]
            and not latest(db, alias)
            and not os.path.lexists(parent.directory / "terminal-open" / alias),
            "Use an unused seat before configuring access, naming or opening it.",
        )

    if confirm is None:
        view = review()
        with store.connect(parent.directory, parent.id, readonly=True) as db:
            unused(db)
        return dict(
            **view,
            review=digest(view),
            action="Review the independent ledger before confirming. No name or peer grant yet.",
        )
    with named.lock(repo), store.connect(parent.directory, parent.id) as db:
        view = review()
        require(digest(view) == confirm, "Registration review changed.")
        unused(db)
        identifier = discovery.register_independent(repo, parent, alias)
    return dict(
        **view,
        independent=identifier,
        action="Name this seat, then review its own access and family.",
    )


EVENT = "migration-decision"
REQUIRED = {
    "assignment",
    "authority",
    "history",
    "effects",
    "budget",
    "gates",
    "jobs",
    "claims",
    "timers",
    "route",
}
OPTIONAL = {
    "comparison",
    "study",
    "checkpoint",
    "acceptance",
    "lane",
    "artifacts",
    "controller",
    "release",
}


def _decision(db, seat):
    row = db.execute(
        "SELECT seq,detail FROM events WHERE kind=? AND json_extract(detail,'$.seat')=? ORDER BY seq DESC LIMIT 1",
        (EVENT, seat),
    ).fetchone()
    return (row[0], json.loads(row[1])) if row else (None, None)


def latest(db, seat):
    return _decision(db, seat)[1]


def _unique(items):
    obj = dict(items)
    require(len(items) == len(obj), "Duplicate private mapping field.")
    return obj


def _read(path):
    request = json.loads(_private(str(path)), object_pairs_hook=_unique)
    exact(request, "schema target predecessor route pending references")
    require(type(request["schema"]) is int and request["schema"] == 1, "Unknown handoff schema.")
    predecessor = request["predecessor"]
    require(
        isinstance(request["target"], str) and DIGEST.fullmatch(request["target"]),
        "Require the reviewed target digest.",
    )
    if predecessor is not None:
        token(predecessor)
    require(
        request["route"] in ("initial", "released", "live", "import")
        and (predecessor is None) == (request["route"] == "initial"),
        "Review the original route and owner.",
    )
    pending = request["pending"]
    require(isinstance(pending, list) and len(pending) <= 64, "List pending owner decisions.")
    for value in pending:
        token(value)
    refs = request["references"]
    require(
        isinstance(refs, dict) and REQUIRED <= refs.keys() <= REQUIRED | OPTIONAL,
        "Provide every required private handoff reference.",
    )
    seen = set()
    for ref in refs.values():
        exact(ref, "id sha256")
        key = token(ref["id"])
        require(
            key not in seen
            and key not in (".", "..")
            and Path(key).name == key
            and isinstance(ref["sha256"], str)
            and DIGEST.fullmatch(ref["sha256"]),
            "Use distinct private reference IDs and SHA-256 digests.",
        )
        seen.add(key)
        raw = _private(str(path.parent / (key + ".json")))
        require(
            hashlib.sha256(raw).hexdigest() == ref["sha256"],
            "Private evidence changed. Review the owner handoff.",
        )
    return request


def _target(db, repo, proof):
    from . import domains, family, repository_access

    seat = proof["identity"]["alias"]
    files = config.read_config(repo.worktree / ".harness")
    manifest = config.compile_portable(files, project=repo.worktree)[0]
    # Retain older full-manifest seals. New packets bind the authority
    # separately so a supported root preference cannot transfer a grant.
    old = latest(db, seat)
    legacy = old and old["phase"] != "withdrawn" and not old.get("authority_pin")
    return dict(
        binding=proof["id"],
        identity=proof["identity"],
        configuration=manifest["digest"] if legacy else family.authority(files),
        family=family.selected(db, seat),
        access=repository_access.selected(db, repo.worktree, seat),
        domains=domains.desired(db),
    )


def _project(row):
    if not row:
        return {"phase": "unmapped"}
    return {
        k: row[k]
        for k in ("seat", "phase", "review", "handoff", "ticket", "supersedes")
        if k in row
    }


def _prior_policy(db, seq, target):
    """Prove the old binding from the ledger, including pre-recovery activations."""
    from . import domains, repository_access

    identity = target["identity"]
    return dict(
        access=repository_access.selected(db, identity["checkout"], identity["alias"], before=seq),
        domains=domains.desired(db, before=seq),
    )


def _recovery_blocker(dep, old, target, path, data, policy):
    if old["handoff"]["target"] == data["target"]:
        return "already-activated"
    original = Path(old["file"])
    if original == path or original.parent != path.parent:
        return "use-a-new-adjacent-mapping"
    if data != {**old["handoff"], "target": data["target"]} or _read(original) != old["handoff"]:
        return "preserve-original-handoff"
    directory = terminal_open._paths(dep, old["seat"], create=False)
    if directory and os.path.lexists(directory / "current.json"):
        return "inspect-original-opening"

    # Only substitute the two revisioned settings. The original digest must
    # still prove this exact shortcut, worktree, configuration and family.
    prior = {**target, **policy}
    if (
        digest(prior) != old["handoff"]["target"]
        or digest([old["handoff"], old["file"], prior]) != old["review"]
    ):
        return "restore-original-binding-and-configuration"

    saved = target["access"]["default"]
    previous = prior["access"]["default"]
    if not set(target["domains"]["domains"]) <= set(prior["domains"]["domains"]):
        return "expanded-team-domains"
    if (
        saved
        and saved["mode"] != "read-only"
        and (
            not previous
            or saved["mode"] != previous["mode"]
            or not set(saved["domains"]) <= set(previous["domains"])
        )
    ):
        return "changed-seat-grant"
    return None


def inspect(name, path=None, action=None, ticket=None):
    """Compare in place. Changed decisions never reuse an earlier confirmation."""
    repo, proof = named.resolve(name)
    dep = discovery.deployment_for(repo)
    seat = proof["identity"]["alias"]

    def check(db):
        seq, old = _decision(db, seat)
        target = _target(db, repo, proof)
        current = _project(old)
        if path is None and action is None:
            return dict(
                current=current,
                target=target,
                target_sha256=digest(target),
                generation=proof["generation"],
            )
        if action == "withdraw":
            require(
                old and old["phase"] == "prepared" and old["ticket"] == ticket,
                "Withdraw only the original preparation before activation.",
            )
            record = {**old, "phase": "withdrawn", "ticket": store.new_id()}
        else:
            require(path is not None, "Provide the private mapping file.")
            path_abs = Path(path).absolute()
            data = _read(path_abs)
            blockers = list(data["pending"])
            if data["target"] != digest(target):
                blockers.append("stale-target")
            if data["route"] in ("live", "import"):
                blockers.append(
                    "original-owner-required"
                    if data["route"] == "live"
                    else "native-import-unsupported"
                )
            if data["route"] == "released" and "release" not in data["references"]:
                blockers.append("missing-release-evidence")
            if (
                proof["generation"]
                or db.execute("SELECT 1 FROM lineages WHERE alias=?", (seat,)).fetchone()
            ):
                blockers.append("existing-lineage")
            if proof["identity"]["provider"] != "codex":
                blockers.append("unsupported-provider")
            activated = old and old["phase"] == "activated"
            if activated and not blockers:
                policy = _prior_policy(db, seq, target)
                reason = _recovery_blocker(dep, old, target, path_abs, data, policy)
                if reason:
                    blockers.append(reason)
            review = digest([data, str(path_abs), target])
            preparation = digest([review, current.get("ticket")])
            if activated and not blockers:
                confirmation = digest(["reconcile", old["ticket"], old["review"], review])
                if action is None:
                    return dict(
                        current=current,
                        target=target,
                        handoff=data,
                        blockers=[],
                        prior_policy=policy,
                        reconcile_review=confirmation,
                        action="Verify the unchanged release and current grants with the owner. Confirm with --reconcile.",
                    )
                require(
                    action == "reconcile" and ticket == confirmation,
                    "Review this exact recovery against the latest activation.",
                )
                record = dict(
                    seat=seat,
                    phase="activated",
                    review=review,
                    ticket=store.new_id(),
                    handoff=data,
                    file=str(path_abs),
                    authority_pin=old.get("authority_pin", False),
                    supersedes=dict(ticket=old["ticket"], review=old["review"]),
                )
                store.event(db, EVENT, None, None, record)
                return dict(
                    current=_project(record),
                    action="Reconciled. Preview the named launch before opening.",
                )
            if action is None:
                return dict(
                    current=current,
                    target=target,
                    review=preparation,
                    blockers=blockers,
                    handoff=data,
                    action="Resolve with the original owner."
                    if blockers
                    else "Verify release and prepare. No automatic adoption or authority transfer.",
                )
            require(not blockers, "Resolve the pending handoff decisions first.")
            if action == "prepare":
                require(
                    (not old or old["phase"] == "withdrawn") and ticket == preparation,
                    "Review this exact fresh mapping before preparation.",
                )
                record = dict(
                    seat=seat,
                    phase="prepared",
                    authority_pin=True,
                    review=review,
                    handoff=data,
                    ticket=store.new_id(),
                    file=str(path_abs),
                )
            else:
                require(
                    action == "activate"
                    and old
                    and old["phase"] == "prepared"
                    and old["ticket"] == ticket
                    and old["review"] == review,
                    "Activation needs the original unchanged preparation.",
                )
                record = {**old, "phase": "activated", "ticket": store.new_id()}
        store.event(db, EVENT, None, None, record)
        return dict(
            current=_project(record), action="Inspect team status. No writer or job was started."
        )

    if action is None:
        with store.connect(dep.directory, dep.id, readonly=True) as db:
            return check(db)
    with named.lock(repo):
        require(named.resolve(name) == (repo, proof), "The named seat changed.")
        if action == "reconcile":
            directory = terminal_open._paths(dep, seat)
            with terminal_open._operation(directory / "operation.lock"):
                with store.connect(dep.directory, dep.id) as db, store.transaction(db):
                    return check(db)
        with store.connect(dep.directory, dep.id) as db, store.transaction(db):
            return check(db)


def guard(db, seat, repo=None):
    record = latest(db, seat)
    if not record:
        return
    require(
        record["phase"] != "withdrawn",
        "Cutover withdrawn. Review the original route and prepare a fresh mapping.",
    )
    require(
        not db.execute("SELECT 1 FROM lineages WHERE alias=? AND retired=1", (seat,)).fetchone(),
        "Do not reuse a consumed migration on a retired name.",
    )
    require(
        record["phase"] == "activated", "Finish or withdraw the prepared migration before opening."
    )
    if repo is None:
        raise store.StateConflict("Keep the mapped seat on its original launch path.")
    entry = next(
        (
            v
            for v in named.index()["entries"].values()
            if v["identity"]["deployment"] == db.execute("SELECT id FROM deployment").fetchone()[0]
            and v["identity"]["alias"] == seat
        ),
        None,
    )
    require(entry, "Keep the original mapped shortcut until launch.")
    identity = entry["identity"]
    target = _target(db, repo, entry)
    require(
        identity["checkout"] == str(repo.worktree)
        and identity
        == named._identity(
            repo,
            config.compile_portable(
                config.read_config(repo.worktree / ".harness"), project=repo.worktree
            )[0],
            seat,
            accept=True,
        )
        and digest(target) == record["handoff"]["target"]
        and _read(Path(record["file"])) == record["handoff"],
        "The activated mapping changed. Restore evidence or review a new adjacent packet "
        "with harness team migration NAME --file FILE before --reconcile.",
    )
    return record["review"]
