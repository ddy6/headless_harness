"""Reserve an operator-selected Codex fork and adopt its separate managed seat."""

import json
import os
import secrets
import tomllib
from pathlib import Path

from . import fork_native, host, managed, portable_toml, store
from .config import compile_config, read_config
from .discovery import deployment_for, discover
from .managed_transport import ManagedTransport, ManagedTransportError


def _seat(db, alias):
    return next((row for row in store.seats(db) if row["alias"] == alias), None)


def _source(db, alias):
    row = _seat(db, alias)
    if (
        not row
        or row["phase"] != "active"
        or not row["native_thread"]
        or not (row["endpoint"] or "").startswith(managed.ENDPOINT_PREFIX)
        or row["endpoint"] == managed.DISCONNECTED
    ):
        raise store.StateConflict("Select a currently connected managed source seat.")
    return row


def _destination(repo, source, alias, role, worktree, report):
    files = read_config(repo.worktree / ".harness")
    manifest = tomllib.loads(files["team.toml"])
    roots = manifest["roots"]
    entry = dict(roots.get(alias, {"role": source["spec"]["role"], "worktree": source["worktree"]}))
    if role is not None:
        entry["role"] = role
    if worktree is not None:
        entry["worktree"] = worktree
    roots[alias] = entry
    # A branch has a deployment-local seat. The portable manifest is left on disk as authored.
    files["team.toml"] = portable_toml.dumps(manifest)
    catalog = (
        {"source": "codex-bundled", "models": report["models"]} if report.get("models") else None
    )
    config = compile_config(files, catalog=catalog)
    spec = config["roots"][alias]
    path = (repo.worktree / spec["worktree"]).resolve(strict=True)
    revisions = {spec["role"]: spec["role_revision"]}
    revisions.update({slot["role"]: slot["role_revision"] for slot in spec["slots"].values()})
    assets = {name: files[config["roles"][name]["instructions"]] for name in revisions}
    spec.update(
        worktree=str(path),
        managed_workspace_write=False,
        instruction_digests={name: store.fingerprint(value) for name, value in assets.items()},
    )
    return (
        config["digest"],
        spec,
        {Path("role-snapshots") / revisions[n] / (n + ".md"): v for n, v in assets.items()},
    )


def receipt(db, lineage, epoch):
    return db.execute(
        """SELECT i.id, i.phase, e.status, e.receipt FROM launch_intents i
           LEFT JOIN effects e ON e.id=i.id AND e.kind='native-fork'
           WHERE i.lineage=? AND i.epoch=?""",
        (lineage, epoch),
    ).fetchone()


def claim_adoption(db, row):
    """Called under the destination seat lock. A new owner can only adopt the confirmed fork."""
    with store.transaction(db):
        current = _seat(db, row["alias"])
        if not current or (current["lineage"], current["epoch"], current["phase"]) != (
            row["lineage"],
            row["epoch"],
            "reserved",
        ):
            raise store.StateConflict("The pending fork changed before adoption.")
        proof = receipt(db, row["lineage"], row["epoch"])
        if not proof or proof["status"] != "confirmed" or proof["phase"] != "attempted":
            raise store.UnresolvedEffect("Recover the original fork before adopting this seat.")
        thread = json.loads(proof["receipt"])["thread"]
        nonce = secrets.token_urlsafe(24)
        db.execute(
            "UPDATE launch_intents SET nonce_hash=? WHERE id=?",
            (store.fingerprint(nonce), proof["id"]),
        )
        return {**row, "intent": proof["id"], "nonce": nonce}, thread


def _info(alias, origin, thread, state):
    result = {
        "alias": alias,
        "source": origin["alias"],
        "source_thread": origin["thread"],
        "source_lineage": origin["lineage"],
        "source_epoch": origin["epoch"],
        "turn": origin["turn"],
        "thread": thread,
        "state": state,
    }
    message = f"{alias}: {state}. Source {origin['alias']} through turn {origin['turn']}."
    if state == "pending-adoption":
        message += f" Open the branch with harness resume {alias} --managed."
    return {"fork": result, "message": message}


def _arm_effect(db, origin, reservation, candidate):
    lineage, epoch = reservation["lineage"], reservation["epoch"]
    proof = receipt(db, lineage, epoch)
    if not proof or proof["phase"] not in {"reserved", "attempted"}:
        raise store.StateConflict("The branch is no longer pending.")
    if proof["status"] is not None:
        return proof
    if candidate is not None:
        raise store.StateConflict("There is no attempted native fork to match to this candidate.")
    if proof["phase"] == "reserved":
        if "nonce" not in reservation:
            nonce = secrets.token_urlsafe(24)
            with store.transaction(db):
                db.execute(
                    "UPDATE launch_intents SET nonce_hash=? WHERE id=? AND phase='reserved'",
                    (store.fingerprint(nonce), proof["id"]),
                )
            reservation = {**reservation, "intent": proof["id"], "nonce": nonce}
        store.launch_attempt(db, reservation)
    with store.transaction(db):
        current = _source(db, origin["alias"])
        if (current["lineage"], current["epoch"], current["native_thread"]) != (
            origin["lineage"],
            origin["epoch"],
            origin["thread"],
        ):
            raise store.StateConflict("The source generation changed before native fork.")
        store.reserve_effect_in_transaction(db, proof["id"], lineage, epoch, "native-fork", origin)
    return proof


def _resolve_fork(connect, transport, reservation, origin, spec, candidate):
    with connect() as db:
        proof = _arm_effect(db, origin, reservation, candidate)
    if proof["status"] == "confirmed":
        thread = json.loads(proof["receipt"])["thread"]
        if candidate is not None and candidate != thread:
            raise store.StateConflict("The candidate differs from the recorded fork.")
        return thread
    params = (transport, origin["thread"], origin["turn"], origin["tag"], spec)
    try:
        if proof["status"] == "unknown":
            thread = fork_native.reconcile(*params, candidate)
        elif proof["status"] is None:
            thread = fork_native.create(*params)
        else:
            raise store.StateConflict("The original fork has a terminal disposition.")
    except (fork_native.NativeForkError, ManagedTransportError) as error:
        raise store.UnresolvedEffect(
            f"The fork is unresolved. Inspect the destination and use --recover. {error}"
        ) from error
    with connect() as db:
        store.record_effect(
            db,
            proof["id"],
            reservation["lineage"],
            reservation["epoch"],
            "confirmed",
            {"thread": thread, "turn": origin["turn"]},
        )
    return thread


def branch(repo, args):
    from . import launch

    deployment = deployment_for(repo)
    if not deployment:
        raise store.StateConflict("Register the deployment before branching a seat.")
    alias = args.destination
    if alias == args.name:
        raise ValueError("The destination must have a separate seat name.")
    if args.candidate and not args.recover:
        raise ValueError("--candidate needs --recover.")
    if args.recover and (args.at or args.role or args.worktree or args.dry_run):
        raise ValueError("Recovery uses the saved worktree, role and turn.")
    report = host.host_report()
    if problem := managed.availability(report):
        raise launch.LaunchUnavailable(problem)
    directory = deployment.directory

    def connect():
        return store.connect(directory, deployment.id)

    with connect() as db:
        existing = _seat(db, alias)
        if args.recover:
            origin = (existing and existing["spec"] or {}).get("fork")
            if not origin or origin["alias"] != args.name or existing["phase"] != "reserved":
                raise store.StateConflict("No matching pending fork exists for this destination.")
            spec = existing["spec"]
            reservation = existing
        else:
            source = _source(db, args.name)
            if db.execute("SELECT 1 FROM lineages WHERE alias=?", (alias,)).fetchone():
                raise store.StateConflict(
                    "Destination already has a lineage. Inspect harness status."
                )
    if not args.recover:
        digest, spec, assets = _destination(repo, source, alias, args.role, args.worktree, report)
    path = Path(spec["worktree"])
    selected = discover(path)
    if selected.worktree != path or selected.common_dir != repo.common_dir:
        raise store.StateConflict("Choose an existing destination worktree in this deployment.")
    try:
        with ManagedTransport(report["cli_path"], path) as transport:
            if not args.recover:
                turn = fork_native.select_boundary(transport, source["native_thread"], args.at)
                origin = {
                    "alias": args.name,
                    "lineage": source["lineage"],
                    "epoch": source["epoch"],
                    "thread": source["native_thread"],
                    "turn": turn,
                    "tag": "harness-fork-" + store.new_id(),
                }
                fork_native.validate_inputs(origin["thread"], turn, origin["tag"], spec)
                if args.dry_run:
                    return _info(alias, origin, None, "preview")
                spec["fork"] = origin
                with connect() as db:
                    current = _source(db, args.name)
                    if any(current[k] != source[k] for k in ("lineage", "epoch", "native_thread")):
                        raise store.StateConflict(
                            "The source generation changed before reservation."
                        )
                    launch._materialize(directory, {directory / k: v for k, v in assets.items()})
                    from .discovery import for_seat

                    if deployment_for(for_seat(repo, alias)) != deployment:
                        raise store.StateConflict("Cannot fork across independent registrations.")
                    from . import migration

                    migration.guard(db, alias)
                    reservation = store.reserve_launch(
                        db,
                        alias,
                        expected_epoch=0,
                        config_digest=digest,
                        role_revision=spec["role_revision"],
                        worktree=str(path),
                        spec=spec,
                        cli_version=report["cli_version"],
                    )
            with managed.seat_lock(directory, reservation["lineage"]):
                fork_native.validate_inputs(origin["thread"], origin["turn"], origin["tag"], spec)
                thread = _resolve_fork(
                    connect, transport, reservation, origin, spec, args.candidate
                )
    except ManagedTransportError as error:
        raise store.UnresolvedEffect(
            f"Codex could not confirm the fork operation: {error}"
        ) from error
    if not args.no_launch and os.isatty(0) and os.isatty(1):
        launch.resume_managed(repo, alias)
        return _info(alias, origin, thread, "adopted")
    return _info(alias, origin, thread, "pending-adoption")
