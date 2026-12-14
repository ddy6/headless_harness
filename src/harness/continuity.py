"""Private lineage readback and invariants at a generation boundary."""

import json

from . import family, store, terminal_settings


def inventory(db, lineage):
    def rows(table, fields):
        return [
            dict(r)
            for r in db.execute(
                f"SELECT {fields} FROM {table} WHERE lineage=? ORDER BY rowid", (lineage,)
            )
        ]

    children = rows("child_bindings", "epoch,parent,child,slot,ordinal,role,model,effort")
    for child in children:
        child["duties"] = [
            r[0]
            for r in db.execute(
                "SELECT duty FROM child_duties WHERE child=? ORDER BY duty", (child["child"],)
            )
        ]
    jobs = rows(
        "jobs",
        "id,epoch,owner,mode,state,controller,session_handle,limits,needs_inspection,grant_digest,request_digest,revision",
    )
    for job in jobs:
        handle = job.pop("session_handle")
        job["handle_digest"] = store.fingerprint(handle) if handle else None
        job["limits"] = json.loads(job["limits"])
        job["operations"] = [
            dict(r)
            for r in db.execute(
                "SELECT id,epoch,kind,outcome FROM job_operations WHERE job=? ORDER BY rowid",
                (job["id"],),
            )
        ]
    result = dict(
        children=children,
        jobs=jobs,
        capacity=rows("child_slots", "id,epoch,parent,slot,ordinal,state,child,receipt"),
        effects=rows("effects", "id,epoch,kind,request_hash,status"),
        waits=rows(
            "waits",
            "id,epoch,parent,original_child,owner,clock,deadline,expires,phase,checked,pushed,disposition,transfer_target",
        ),
    )

    from . import service_scope

    services = service_scope.inventory(db, lineage)
    if services:
        result["service_ledger"] = services
    return result


def report(db, alias):
    out = []
    for seat in db.execute(
        "SELECT * FROM lineages WHERE alias=? OR id=? ORDER BY rowid", (alias, alias)
    ):
        lineage = seat["id"]
        generations = []
        for row in db.execute(
            """SELECT g.*,s.spec FROM generations g LEFT JOIN launch_intents i USING(lineage,epoch)
             LEFT JOIN launch_specs s ON s.intent=i.id WHERE g.lineage=? ORDER BY g.epoch""",
            (lineage,),
        ):
            spec = json.loads(row["spec"] or "{}")
            epoch = row["epoch"]
            generations.append(
                dict(
                    epoch=epoch,
                    phase=row["phase"],
                    owner=row["native_thread"],
                    worktree=row["worktree"],
                    role=spec.get("role"),
                    role_revision=row["role_revision"],
                    policy_digest=store.fingerprint(row["policy"]) if row["policy"] else None,
                    launch={
                        k: spec.get(k)
                        for k in ("model", "effort", "service_tier", "native_slot_cap", "provider")
                    },
                    observed=terminal_settings.report(db, lineage, epoch, row["native_thread"]),
                    family=family.view(db, lineage, epoch),
                )
            )
        links = [
            dict(r)
            for r in db.execute(
                "SELECT id,previous,epoch,handoff,phase FROM transitions WHERE lineage=? ORDER BY rowid",
                (lineage,),
            )
        ]
        handoffs = [
            dict(
                id=r["id"],
                epoch=r["epoch"],
                details=json.loads(r["summary"]),
                inventory_digest=store.fingerprint(r["inventory"]),
            )
            for r in db.execute("SELECT * FROM handoffs WHERE lineage=? ORDER BY rowid", (lineage,))
        ]
        out.append(
            dict(
                alias=seat["alias"],
                lineage=lineage,
                retired=bool(seat["retired"]),
                generations=generations,
                links=links,
                handoffs=handoffs,
                **inventory(db, lineage),
            )
        )
    return out


def verify(db, root, handoff, spec, worktree, *, children=None, policy=None, permissions=None):
    prior = db.execute(
        """SELECT g.worktree,g.policy,s.spec,h.inventory FROM generations g
        JOIN launch_intents i USING(lineage,epoch) JOIN launch_specs s ON i.id=s.intent
        JOIN handoffs h USING(lineage,epoch) WHERE g.lineage=? AND g.epoch=? AND h.id=?""",
        (root.lineage, root.epoch, handoff),
    ).fetchone()
    if not prior:
        raise store.StateConflict("Missing predecessor launch or handoff.")
    original = json.loads(prior["spec"] or "{}")
    if not (
        original.get("family")
        or spec.get("family")
        or original.get("managed_startup_roles")
        or spec.get("managed_startup_roles")
    ):
        return
    fields = (
        "role",
        "role_revision",
        "provider",
        "slots",
        "family",
        "native_slot_cap",
        "sibling_wait_transfer",
        "peer_mail_handlers",
        "managed_startup_roles",
        "managed_workspace_write",
        "graph_enrollment",
        "managed_wait_reviewer",
    )
    if worktree != prior["worktree"] or any(original.get(k) != spec.get(k) for k in fields):
        raise store.StateConflict(
            "Family approval, target or fixed roles changed. Keep the original writer."
        )
    snapshot = json.loads(prior["inventory"]).get("continuity")
    if (
        not snapshot
        or snapshot != inventory(db, root.lineage)
        or any(e["status"] == "unknown" for e in snapshot["effects"])
    ):
        raise store.UnresolvedEffect(
            "Reconcile original work and capacity before replacing this family."
        )
    if children is None:
        return
    original_policy = json.loads(prior["policy"])
    actual = dict(policy)
    if (
        permissions is not None
        and original.get("managed_startup_roles")
        and "profile" in original_policy
    ):
        from dataclasses import replace

        from .managed_policy import RootPermissions

        if not isinstance(permissions, RootPermissions):
            raise store.StateConflict("Require the receiving writer's loaded permission profile.")
        envelope = {k: actual.get(k) for k in ("approval", "actor_mode")}
        if actual != {**permissions.binding(), **envelope}:
            raise store.StateConflict("Writer policy does not match the receiving profile.")
        # Workspace hashes include the epoch-specific profile name. Rebuild
        # the same restriction set under the former name before comparing.
        actual = {
            **replace(permissions, name=original_policy["profile"], base_name=None).binding(),
            **envelope,
        }
    duties = {
        (c["slot"], c["ordinal"]): c["duties"]
        for c in snapshot["children"]
        if c["epoch"] == root.epoch
    }
    if actual != original_policy or any(
        sorted(c.get("duties", [])) != duties.get((c["slot"], c["ordinal"])) for c in children
    ):
        raise store.StateConflict("Successor attempted to change the loaded family grants.")
