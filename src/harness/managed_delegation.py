"""Bind scoped mail duties to verified native startup roles on a managed terminal."""

import json
import os
from pathlib import Path

from . import dispatch, mail, store, waits

_RECEIPT_IDS = ("spawn_turn", "spawn_item", "boot_turn")


def profile_names(spec, *, names=None):
    result = {}
    for name in spec.get("peer_mail_handlers", ()) if names is None else names:
        slot = spec["slots"][name]
        if slot["activation"] == "startup" and slot["count"] == 1:
            identity = [
                name,
                slot["role_revision"],
                slot["model"],
                slot["effort"],
                spec["instruction_digests"][slot["role"]],
            ]
            result[name] = "harness_mail_" + store.fingerprint(store.encoded(identity))[:32]
    if not result:
        raise ValueError("Delegated mail requires a single-occupant startup mail handler.")
    return result


def role_files(directory, scratch, spec):
    """Derive per-server role TOMLs from immutable launch snapshots, including on resume."""
    declared = dict(spec.get("managed_mail_handlers", {}))
    if declared and declared != profile_names(spec):
        raise store.StateConflict("Recorded native mail role names differ from their launch pins.")
    wait_profile = spec.get("managed_wait_reviewer")
    if wait_profile:
        names = profile_names(spec, names=("reviewer",))
        if names["reviewer"] != wait_profile:
            raise store.StateConflict("Recorded reviewer differs from its WAIT launch pin.")
        declared.update(names)
    startup = spec.get("managed_startup_roles")
    if startup:
        if startup != profile_names(spec, names=tuple(startup)):
            raise store.StateConflict("Recorded native startup roles differ from the launch pins.")
        declared.update(startup)
    if spec.get("family"):
        from . import family

        declared[spec["family"]["slot"]] = family.profile(spec)
    result = {}
    for name, profile in declared.items():
        slot = spec["slots"][name]
        role = slot["role"]
        snapshot = directory / "role-snapshots" / slot["role_revision"] / f"{role}.md"
        store.private_dir(snapshot.parent)
        if snapshot.is_symlink() or not snapshot.is_file():
            raise store.StateConflict("The pinned delegated role instructions are missing.")
        instructions = snapshot.read_bytes()
        text = instructions.decode("utf-8")
        if store.fingerprint(text) != spec["instruction_digests"][role]:
            raise store.StateConflict("The pinned delegated role instructions changed.")
        config = {
            "model": slot["model"],
            "model_reasoning_effort": slot["effort"],
            "sandbox_mode": "read-only",
            "approval_policy": "on-request",
            "developer_instructions": text,
        }
        if name == "reviewer" and spec.get("wait_policy") in {"auto", "open"}:
            from .hybrid import REVIEWER

            config["developer_instructions"] += "\n\n" + REVIEWER
        if startup and name == "copilot" and not spec.get("family", {}).get("transfer"):
            # This child inherits the verified writable root profile on the later turn.
            del config["sandbox_mode"]
        path = Path(scratch).resolve(strict=True) / (profile + ".toml")
        with os.fdopen(
            os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8"
        ) as stream:
            for key, value in config.items():
                stream.write(f"{key} = {json.dumps(value, ensure_ascii=False)}\n")
        result[profile] = path
    return result


def binding(root, spec, participant, *, wait_reviewer=False):
    """Translate host-proven facts through this generation's configured duty."""
    profiles = (
        {"reviewer": spec["managed_wait_reviewer"]}
        if wait_reviewer
        else spec.get("managed_mail_handlers", {})
    )
    for name, profile in profiles.items():
        slot = spec["slots"][name]
        if (
            participant.get("parent") == root.thread
            and participant.get("child") != root.thread
            and participant.get("child")
            and participant.get("profile") == profile
            and participant.get("task_path") in (name, "/root/" + name)
            and participant.get("model") == slot["model"]
            and participant.get("effort") == slot["effort"]
            and participant.get("permission_profile") == ":read-only"
            and participant.get("approval_policy") == "on-request"
        ):
            return dispatch.ChildBinding(
                participant["child"],
                root.thread,
                root.epoch,
                name,
                slot["role"],
                frozenset({"wait-owner"} if wait_reviewer else {"peer-mail"}),
                dispatch.ChildState.READY,
            )
    raise store.StateConflict("The native child does not match its pinned slot and policy.")


def _bind_ready(db, root, spec, observations):
    verified = [binding(root, spec, participant) for participant in observations]
    if len({child.slot for child in verified}) != len(verified):
        raise store.StateConflict("Multiple native children match one declared mail slot.")
    with store.transaction(db):
        actor = mail._actor(db, root)
        if json.loads(actor["spec"]).get("managed_mail_handlers") != spec.get(
            "managed_mail_handlers"
        ):
            raise store.StateConflict("Delegation requires this generation's explicit grant.")
        for child, observed in zip(verified, observations, strict=True):
            slot = spec["slots"][child.slot]
            expected = (
                child.child_id,
                root.thread,
                root.lineage,
                root.epoch,
                child.slot,
                0,
                child.role,
                slot["model"],
                slot["effort"],
            )
            current = db.execute(
                """SELECT child,parent,lineage,epoch,slot,ordinal,role,model,effort
                   FROM child_bindings WHERE child=?""",
                (child.child_id,),
            ).fetchone()
            if current and tuple(current) == expected:
                continue
            if (
                current
                or db.execute(
                    "SELECT 1 FROM child_bindings WHERE lineage=? AND epoch=? AND slot=? AND ordinal=0",
                    (root.lineage, root.epoch, child.slot),
                ).fetchone()
            ):
                raise store.StateConflict("Reconcile the existing native child or slot binding.")
            store.bind_child_in_transaction(
                db,
                root.lineage,
                root.epoch,
                root.thread,
                {
                    "parent": root.thread,
                    "child": child.child_id,
                    "role": child.role,
                    "slot": child.slot,
                    "ordinal": 0,
                    "model": slot["model"],
                    "effort": slot["effort"],
                    "duties": ["peer-mail"],
                },
            )
            store.event(
                db,
                "managed-mail-handler-ready",
                root.lineage,
                root.epoch,
                {
                    "slot": child.slot,
                    "child": child.child_id,
                    "parent": root.thread,
                    "task_path": observed["task_path"],
                    "profile": observed["profile"],
                    "model": slot["model"],
                    "effort": slot["effort"],
                    "permission_profile": observed["permission_profile"],
                    "approval_policy": observed["approval_policy"],
                    **{key: observed[key] for key in _RECEIPT_IDS},
                },
            )
    return verified


def _recorded_participants(db, root, spec):
    """A receipt supplies lookup keys. The new backend rechecks the native evidence."""
    recorded = {
        row["child"]: row["slot"]
        for row in db.execute(
            "SELECT child,slot FROM child_bindings WHERE parent=? AND lineage=? AND epoch=?",
            (root.thread, root.lineage, root.epoch),
        )
    }
    if not recorded:
        return []
    limit = len(spec["managed_mail_handlers"])
    rows = db.execute(
        """SELECT detail FROM events WHERE kind='managed-mail-handler-ready'
           AND lineage=? AND epoch=? ORDER BY seq DESC LIMIT ?""",
        (root.lineage, root.epoch, limit + 1),
    ).fetchall()
    if len(rows) > limit:
        return []
    prior = []
    for row in rows:
        receipt = json.loads(row["detail"])
        slot = recorded.get(receipt.get("child"))
        if (
            slot
            and receipt.get("slot") == slot
            and receipt.get("parent") == root.thread
            and spec["managed_mail_handlers"].get(slot) == receipt.get("profile")
            and all(
                isinstance(receipt.get(k), str) and 0 < len(receipt[k]) <= 256 for k in _RECEIPT_IDS
            )
        ):
            prior.append(receipt)
    return prior


def checkpoint(db, root, spec, active_seconds, transport, *, reconnected=False):
    """Observe children only after the durable dispatch policy finds work due."""

    def observe():
        prior = _recorded_participants(db, root, spec) if reconnected else []
        participants = (
            transport.ready_participants(prior=prior) if prior else transport.ready_participants()
        )
        if spec.get("managed_wait_reviewer") and "reviewer" not in spec.get(
            "managed_mail_handlers", {}
        ):
            participants = [
                row for row in participants if row["profile"] != spec["managed_wait_reviewer"]
            ]
        return _bind_ready(db, root, spec, participants)

    mail._actor(db, root)
    outstanding = db.execute(
        """SELECT 1 FROM claims WHERE parent=? AND epoch=? AND owner!=? AND acked IS NULL LIMIT 1""",
        (root.thread, root.epoch, root.thread),
    ).fetchone()
    if outstanding:
        window = mail.MailWindow()
        available = {child.slot: child for child in observe()}
        with window.transaction(db):
            mail._actor(db, root)
            for name in spec["peer_mail_handlers"]:
                child = available.get(name)
                if not child or waits.mail_owner(db, root) == child.child_id:
                    continue
                rows = db.execute(
                    """SELECT message,id AS claim,owner FROM claims
                       WHERE parent=? AND epoch=? AND owner=? AND acked IS NULL
                       ORDER BY claimed LIMIT ?""",
                    (root.thread, root.epoch, child.child_id, dispatch.MAX_BATCH),
                )
                claims = [
                    dict(row)
                    for row in rows
                    if mail._owned_claim(db, root, child.child_id, row["claim"], window)
                ]
                if claims:
                    child_guard(db, root, child)
                    return {"status": "already-claimed", "slot": name, "claims": claims}
        return {"status": "held", "slot": None, "claims": []}
    result = mail.boundary(db, root, active_seconds, observe=observe)
    child = result.selection.child if result.selection else None
    return {
        "status": result.status.value,
        "slot": child.slot if child else None,
        "claims": list(result.claims),
    }


def child_guard(db, root, child, *, open_claim_id=None):
    row = db.execute(
        """SELECT 1 FROM child_bindings b JOIN child_duties d ON d.child=b.child
        WHERE b.child=? AND parent=? AND lineage=? AND epoch=? AND slot=? AND role=? AND d.duty='peer-mail'""",
        (child.child_id, root.thread, root.lineage, root.epoch, child.slot, child.role),
    ).fetchone()
    if not row or waits.mail_owner(db, root) == child.child_id:
        raise store.StateConflict("The child has no available mail duty in this generation.")
    if (
        open_claim_id is not None
        and not db.execute(
            "SELECT 1 FROM claims WHERE id=? AND owner=? AND acked IS NULL",
            (open_claim_id, child.child_id),
        ).fetchone()
    ):
        raise store.StateConflict("The child has no open claim with that ID.")
