"""Resolve a seat and hand its original terminal to the installed Codex executable."""

import hashlib
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import host, maintenance, store
from .actor import ACTOR_MODE
from .config import ConfigError, compile_config, compile_portable, read_config
from .discovery import Repository, deployment_for, discover


class LaunchUnavailable(RuntimeError):
    """The operator's host cannot perform this launch."""


def _materialize(directory: Path, assets: dict[Path, str]) -> None:
    store.private_dir(directory)
    snapshots = directory / "role-snapshots"
    snapshots.mkdir(mode=0o700, exist_ok=True)
    store.private_dir(snapshots)
    for path, contents in assets.items():
        path.parent.mkdir(mode=0o700, exist_ok=True)
        store.private_dir(path.parent)
        # Link a complete temporary file to an immutable name, even under concurrent launches.
        with NamedTemporaryFile(dir=path.parent, prefix=".role-", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(contents.encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise
        try:
            try:
                os.link(temporary, path)
            except FileExistsError:
                if (
                    path.is_symlink()
                    or not path.is_file()
                    or path.read_bytes() != contents.encode("utf-8")
                ):
                    raise store.StateConflict(
                        "A pinned role instruction differs from its recorded revision."
                    )
        finally:
            temporary.unlink(missing_ok=True)


def launch(
    repo: Repository,
    alias: str,
    *,
    dry_run: bool,
    model: str | None = None,
    effort: str | None = None,
) -> dict:
    files = read_config(repo.worktree / ".harness")
    report = host.host_report()
    overrides = {
        key: value for key, value in {"model": model, "effort": effort}.items() if value is not None
    }
    models = report.get("models")
    catalog = {"source": "codex-bundled", "models": models} if models else None
    resolved = compile_config(files, overrides={alias: overrides}, catalog=catalog)
    spec = resolved["roots"][alias]
    path = (repo.worktree / spec["worktree"]).resolve(strict=True)
    selected = discover(path)
    if selected.worktree != path or (selected.common_dir, selected.device, selected.inode) != (
        repo.common_dir,
        repo.device,
        repo.inode,
    ):
        raise store.StateConflict(
            "The seat must select an existing worktree of this Git deployment."
        )
    deployment = deployment_for(repo)
    directory = deployment.directory if deployment else Path("/<unregistered-state>")
    names = {spec["role"], *(slot["role"] for slot in spec["slots"].values())}
    role_paths = {
        role: directory / "role-snapshots" / resolved["role_revisions"][role] / f"{role}.md"
        for role in sorted(names)
    }
    spec = {
        **spec,
        "instruction_digests": {
            name: store.fingerprint(files[resolved["roles"][name]["instructions"]])
            for name in names
        },
    }
    argv = host.launch_argv(report.get("cli_path") or "/codex", path, spec, role_paths, alias=alias)
    existing = None
    if deployment:
        with store.connect(deployment.directory, deployment.id, readonly=True) as db:
            existing = next((row for row in store.seats(db) if row["alias"] == alias), None)
    if dry_run:
        preview = host.preview_argv(argv)
        if not report.get("cli_path"):
            preview[0] = "codex"
        return {
            "alias": alias,
            "worktree": str(path),
            "deployment": deployment.id if deployment else None,
            "config_digest": resolved["digest"],
            "role_revision": spec["role_revision"],
            "resolved": spec,
            "catalog_source": resolved["catalog_source"],
            "argv": preview,
            "actor_mode": ACTOR_MODE,
            "wake_mode": "manual",
            "policy_source": "inherited from Codex",
            "cli_version": report.get("cli_version"),
            "cli_available": report["native_launch_available"],
            "launch_problem": report.get("launch_problem"),
            "reservation": existing["launch_state"] if existing else None,
            "dry_run": True,
        }
    if not deployment:
        raise LaunchUnavailable("Run harness init in this deployment before launching a seat.")
    if existing and existing["launch_state"] != "failed":
        raise store.StateConflict(
            f"Seat {alias} is occupied or has an unresolved launch. Inspect harness status."
        )
    if not report["native_launch_available"]:
        raise LaunchUnavailable(
            f"Interactive Codex is unavailable ({report.get('launch_problem')}). Run harness doctor --host."
        )
    if not os.isatty(0) or not os.isatty(1):
        raise LaunchUnavailable("Launch this seat at its own interactive terminal.")
    assets = {
        path: files[resolved["roles"][role]["instructions"]] for role, path in role_paths.items()
    }
    with store.connect(deployment.directory, deployment.id) as db:
        _materialize(deployment.directory, assets)
        reservation = store.reserve_launch(
            db,
            alias,
            expected_epoch=existing["epoch"] if existing else 0,
            config_digest=resolved["digest"],
            role_revision=spec["role_revision"],
            worktree=str(path),
            spec=spec,
            cli_version=report.get("cli_version"),
        )
        store.launch_attempt(db, reservation)
    try:
        os.chdir(path)
        os.execv(argv[0], argv)
    except OSError as error:
        with store.connect(deployment.directory, deployment.id) as db:
            store.record_exec_failure(db, reservation, error)
        raise LaunchUnavailable(f"Codex could not start: {error}") from error
    raise RuntimeError("Interactive exec returned unexpectedly.")


def roster(repo: Repository, *, recover_status: bool = False, seat: str | None = None) -> dict:
    deploy = deployment_for(repo)
    config_error = None
    try:
        compiled = compile_portable(read_config(repo.worktree / ".harness"))[0]
    except ConfigError as error:
        if not recover_status or deploy is None:
            raise
        config_error = str(error)
        compiled = {"roots": {}, "team": None, "digest": None}
    rows = {}
    children = {}
    uncertain = {}
    pending_waits = []
    transitions = []
    held = []
    settings = {}
    if deploy:
        with store.connect(deploy.directory, deploy.id, readonly=True) as db:
            if seat is None:
                held = maintenance.holds(db) if recover_status else []
                pending_waits = store.pending_returns(db)
                transitions = store.pending_transitions(db)
            settings = {
                (r["lineage"], r["epoch"]): dict(r)
                for r in db.execute("SELECT * FROM observed_settings")
            }
            rows = {r["alias"]: r for r in store.seats(db)}
            for child in db.execute(
                "SELECT * FROM child_bindings ORDER BY lineage,epoch,slot,ordinal"
            ):
                children.setdefault((child["lineage"], child["epoch"], child["slot"]), []).append(
                    dict(child)
                )
            for effect in db.execute(
                "SELECT lineage,COUNT(*) AS n FROM effects WHERE status='unknown' GROUP BY lineage"
            ):
                uncertain[effect["lineage"]] = effect["n"]
    roots = {}
    aliases = compiled["roots"].keys() | rows.keys()
    if seat is not None and seat not in aliases:
        if config_error:
            raise ConfigError(config_error)
        raise ValueError(f"Unknown seat {seat!r}. Run harness status to list the seats.")
    selected = [seat] if seat is not None else sorted(aliases)
    for alias in selected:
        current = rows.get(alias)
        requested = (current["spec"] or {}) if current else compiled["roots"][alias]
        slots = requested.get("slots", {})
        startup = {}
        for name, slot in slots.items():
            if slot["activation"] != "startup":
                continue
            actual = (
                children.get((current["lineage"], current["epoch"], name), []) if current else []
            )
            verified = len(actual) == slot["count"] and all(
                all(child[key] == slot[key] for key in ("role", "model", "effort"))
                for child in actual
            )
            startup[name] = {
                "role": slot["role"],
                "count": slot["count"],
                "ready": "verified" if verified else "unverified",
                "observed": len(actual),
            }
        state = current["launch_state"] if current else None
        next_action = {
            "reserved": "Inspect the original launch reservation before starting another generation.",
            "attempted": "Inspect the original Codex terminal for startup results.",
            "failed": "The exec call failed. Correct the host problem and launch this seat again.",
        }.get(state)
        observed = settings.get((current["lineage"], current["epoch"]), {}) if current else {}
        if current and current["phase"] == "parked":
            next_action = (
                "Inspect the parked handoff and any pending successor before reconnecting."
            )
        roots[alias] = {
            "alias": alias,
            "role": requested.get("role"),
            "model": observed.get("model", requested.get("model")),
            "effort": observed.get("effort", requested.get("effort")),
            "settings_source": "observed" if observed else "launch-spec",
            "worktree": current["worktree"] if current else requested["worktree"],
            "role_revision": current["role_revision"]
            if current
            else requested.get("role_revision"),
            "phase": current["phase"] if current else "unlaunched",
            "launch_state": current["launch_state"] if current else None,
            "epoch": current["epoch"] if current else None,
            "lineage": current["lineage"] if current else None,
            "native_thread": current["native_thread"] if current else None,
            "binding": "verified" if current and current["native_thread"] else "unverified",
            "config_digest": current["config_digest"] if current else compiled["digest"],
            "startup_slots": startup,
            "unresolved_effect_count": uncertain.get(current["lineage"], 0) if current else 0,
            "next_action": next_action,
        }
    summary = {
        "deployment": deploy.id if deploy else None,
        "configuration_error": config_error,
        "actor_mode": ACTOR_MODE,
        "wake_mode": "manual",
        "job_mode": "session-local",
    }
    if seat is not None:
        row = roots[seat]
        if row["epoch"] is None:
            row["settings_source"] = "configuration"
        elif row["model"] is None and row["effort"] is None:
            row["settings_source"] = "unavailable"
        return {**summary, "seat": row}
    return {
        **summary,
        "held": held,
        "pending_returns": pending_waits,
        "pending_transitions": transitions,
        "team": compiled["team"],
        "roots": roots,
    }


def child_instructions(repo, alias, slot_name):
    """Read only a configured slot's immutable launch-time assignment for its parent."""
    deploy = deployment_for(repo)
    if not deploy:
        raise store.StateConflict(
            "Register and launch this seat before requesting its pinned assignment."
        )
    with store.connect(deploy.directory, deploy.id, readonly=True) as db:
        seat = next((r for r in store.seats(db) if r["alias"] == alias), None)
    if not seat or not seat["spec"] or seat["phase"] not in {"active", "reserved"}:
        raise store.StateConflict("The seat needs a current launch specification.")
    spec = seat["spec"]
    slot = spec["slots"].get(slot_name)
    if not slot:
        raise ValueError("Unknown child slot in this launch.")
    role, revision = slot["role"], slot["role_revision"]
    assets = deploy.directory / "role-snapshots"
    store.private_dir(assets)
    folder = assets / revision
    if (
        folder.parent != assets
        or len(revision) != 64
        or any(ch not in "0123456789abcdef" for ch in revision)
    ):
        raise store.StateConflict("Invalid pinned role revision.")
    store.private_dir(folder)
    path = folder / f"{role}.md"
    if path.parent != folder or path.is_symlink() or not path.is_file():
        raise store.StateConflict("The pinned instruction snapshot requires reconciliation.")
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    expected = spec.get("instruction_digests", {}).get(role)
    if expected is None:
        # Earlier launch records retain the role revision. Corroborate the bytes against
        # the matching portable role before supplying them as an existing child's assignment.
        files = read_config(repo.worktree / ".harness")
        compiled = compile_portable(files)[0]
        if compiled["role_revisions"].get(role) != revision:
            raise store.StateConflict(
                "Restore the original portable role revision to verify this legacy snapshot."
            )
        expected = store.fingerprint(files[compiled["roles"][role]["instructions"]])
    if digest != expected:
        raise store.StateConflict("The instruction snapshot differs from its launch-time pin.")
    return {
        "seat": alias,
        "slot": slot_name,
        "role": role,
        "role_revision": revision,
        "sha256": digest,
        "instructions": raw.decode("utf-8"),
        "model": slot["model"],
        "effort": slot["effort"],
    }
