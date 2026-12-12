"""Explicit, generation-bound development permissions for a managed writable seat."""

import json
from contextlib import nullcontext

from . import domains, host, mail, store, terminal_settings
from .discovery import deployment_for
from .managed_policy import RootPermissions, runtime_controls

EVENT = "managed-permissions-requested"


def prepare_scratch(worktree):
    directory = worktree
    for part in (".harness-scratch", "tmp"):
        directory /= part
        directory.mkdir(mode=0o700, exist_ok=True)
        store.private_dir(directory)


def require_host(report):
    from .managed import availability

    if problem := availability(report):
        raise store.StateConflict(problem)


def latest(db, lineage, epoch):
    row = db.execute(
        "SELECT detail FROM events WHERE lineage=? AND epoch=? AND kind=? ORDER BY seq DESC LIMIT 1",
        (lineage, epoch, EVENT),
    ).fetchone()
    return json.loads(row["detail"]) if row else None


def target_identity(repo):
    stat = repo.worktree.stat()
    return [str(repo.worktree), stat.st_dev, stat.st_ino, repo.device, repo.inode]


def configure(repo, alias, mode):
    from .discovery import for_seat, shared
    from .managed import DISCONNECTED, seat_lock

    repo = for_seat(repo, alias)
    deployment = deployment_for(repo)
    if mode == "development" and shared(deployment):
        raise store.StateConflict("Shared registrations require protected Git metadata.")
    if deployment is None:
        raise store.StateConflict("Register the deployment first.")
    with store.connect(deployment.directory, deployment.id, readonly=True) as db:
        seat = next((row for row in store.seats(db) if row["alias"] == alias), None)
    if not (
        seat
        and seat["phase"] == "active"
        and seat["launch_state"] == "adopted"
        and seat["native_thread"]
        and seat["worktree"] == str(repo.worktree)
        and (seat["spec"] or {}).get("managed_workspace_write") is True
    ):
        raise store.StateConflict("Select a verified managed writable seat from its own worktree.")
    lineage, epoch = seat["lineage"], seat["epoch"]
    if mode != "status" and seat["endpoint"] != DISCONNECTED:
        raise store.StateConflict("Exit the original managed terminal before changing permissions.")

    reading = mode == "status"
    guard = nullcontext() if reading else seat_lock(deployment.directory, lineage)
    with guard, store.connect(deployment.directory, deployment.id, readonly=reading) as db:
        with nullcontext() if reading else store.transaction(db):
            row = db.execute(
                """SELECT g.policy,g.endpoint FROM lineages l JOIN generations g
                ON g.lineage=l.id AND g.epoch=l.epoch WHERE l.id=? AND l.retired=0
                AND g.epoch=? AND g.phase='active' AND g.native_thread=?""",
                (lineage, epoch, seat["native_thread"]),
            ).fetchone()
            if row is None or not (row["endpoint"] or "").startswith("managed-mail:"):
                raise store.StateConflict("The selected managed generation changed.")
            policy = json.loads(row["policy"])
            effective = "development" if policy.get("development") else "workspace-write"
            requested = latest(db, lineage, epoch)
            current = requested["mode"] if requested else effective
            root = mail.Root(lineage, epoch, seat["native_thread"])
            selection = terminal_settings.latest(db, lineage, epoch, root.thread, "permission")
            family_mode = current
            last_profile = selection.get("effective", policy.get("profile"))
            if not reading and mode == "read-only":
                if row["endpoint"] != DISCONNECTED:
                    raise store.StateConflict(
                        "Disconnect the original writer before saving permissions."
                    )
                if selection.get("mode") != "read-only":
                    terminal_settings.record(
                        db,
                        root,
                        "permission",
                        {
                            "mode": "read-only",
                            "scope": "root",
                            "state": "pending",
                            "requested": ":read-only",
                            "effective": last_profile,
                            "domain_revision": domains.desired(db)["revision"],
                        },
                    )
                selection = terminal_settings.latest(db, lineage, epoch, root.thread, "permission")
            elif not reading:
                if row["endpoint"] != DISCONNECTED or mode not in {
                    "workspace-write",
                    "development",
                }:
                    raise store.StateConflict(
                        "Changing permissions requires a disconnected writer."
                    )
                report = host.host_report()
                if mode == "development":
                    require_host(report)
                    if deployment.directory.resolve().is_relative_to(repo.worktree):
                        raise store.StateConflict(
                            "Keep private deployment state outside the development checkout."
                        )
                    prepare_scratch(repo.worktree)
                controls = runtime_controls(repo.worktree, report["cli_path"], repo.common_dir)
                if effective == "workspace-write":
                    original = RootPermissions.for_generation(
                        repo.worktree, seat, seat["spec"], control_dirs=controls
                    ).binding()
                    if not _includes(policy, original):
                        raise store.StateConflict(
                            "The saved workspace permission profile has changed."
                        )
                enrolled_access = (requested or {}).get(
                    "repository_access", (seat["spec"] or {}).get("repository_access")
                )
                if (
                    enrolled_access
                    and enrolled_access["mode"] in ("git-sync", "development")
                    and mode != "development"
                ):
                    raise store.StateConflict(
                        "Changing the enrolled Git envelope requires a separately verified family transition. Read Only remains available for this root."
                    )
                target = (
                    RootPermissions.for_generation(
                        repo.worktree,
                        seat,
                        seat["spec"],
                        control_dirs=controls,
                        development=mode == "development",
                    )
                    .for_seat(enrolled_access)
                    .binding()
                )
                detail = {
                    **({"repository_access": enrolled_access} if enrolled_access else {}),
                    "mode": mode,
                    "thread": seat["native_thread"],
                    "worktree": target_identity(repo),
                    "from": policy,
                    "to": target,
                }
                if requested and current == mode and requested["to"] != target:
                    raise store.StateConflict(
                        "The previously authorized development scope changed."
                    )
                if current != mode or (not requested and not _includes(policy, target)):
                    store.event(db, EVENT, lineage, epoch, detail)
                current = mode
                if selection:
                    terminal_settings.record(
                        db,
                        root,
                        "permission",
                        {
                            "mode": "enrolled",
                            "scope": "root",
                            "state": "pending",
                            "requested": target["profile"],
                            "effective": last_profile,
                            "domain_revision": domains.desired(db)["revision"],
                        },
                    )
                    selection = terminal_settings.latest(
                        db, lineage, epoch, root.thread, "permission"
                    )
            if selection:
                if selection.get("effective") == ":read-only":
                    effective = "read-only"
                current = (
                    "read-only"
                    if selection["mode"] == "read-only"
                    else (family_mode if reading else mode)
                )
            return {
                "alias": alias,
                "lineage": lineage,
                "epoch": epoch,
                "effective": effective,
                "requested": current,
                "pending": effective != current or selection.get("state") == "pending",
                **({"root_selection": selection} if selection else {}),
            }


def _includes(policy, binding):
    return isinstance(policy, dict) and all(policy.get(k) == v for k, v in binding.items())
