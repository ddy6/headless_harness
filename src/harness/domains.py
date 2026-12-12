"""Owner-private, deployment-scoped Codex hostname revisions and operator previews."""

import ast
import hashlib
import json
import os
import re
import secrets
import socket
import stat
import tempfile
import time
from pathlib import Path

from . import codex_compat, config, discovery, host, presence, store, teams

_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_POLICY = "network-domains-saved"
_PREVIEW = "network-domains-preview"
_USED = "network-domains-consumed"


def hostname(value):
    if not isinstance(value, str) or not value.isascii():
        raise ValueError("Enter an exact ASCII DNS hostname.")
    name = value.removesuffix(".").lower()
    labels = name.split(".")
    if (
        len(name) > 253
        or len(labels) < 2
        or not all(_LABEL.fullmatch(label) for label in labels)
        or labels[-1].isdigit()
    ):
        raise ValueError("Enter an exact DNS hostname such as github.com.")
    try:
        socket.inet_aton(name)
    except OSError:
        return name
    raise ValueError("IP addresses cannot be granted as hostnames.")


def desired(db, *, before=None):
    row = db.execute(
        "SELECT detail FROM events WHERE kind=? AND (? IS NULL OR seq < ?) "
        "ORDER BY seq DESC LIMIT 1",
        (_POLICY, before, before),
    ).fetchone()
    if row is None:
        return {"revision": 0, "domains": []}
    value = json.loads(row[0])
    return {key: value[key] for key in ("revision", "domains")}


def target(repo):
    dep = discovery.deployment_for(repo)
    if dep is None or dep.directory.resolve().is_relative_to(repo.worktree):
        raise store.StateConflict(
            "Select a registered team with private state outside its worktree."
        )
    return dep, (dep.id, teams.worktree_key(repo.worktree))


def _capability(repo):
    info = host.host_report()
    if info["system"] != "Darwin" or not info["native_launch_available"]:
        raise store.StateConflict(
            "Managed Codex hostname controls require an available macOS host."
        )
    build = host.codex_build(info)
    verify_backend(build)
    from .managed_transport import ManagedTransport, ManagedTransportError

    try:
        with ManagedTransport(
            build["entry"], repo.worktree, executable_digest=build["entry_sha256"]
        ) as native:
            requirements = native._request("configRequirements/read", {})
    except (ManagedTransportError, OSError) as exc:
        raise store.StateConflict(
            "Cannot verify the selected backend administrator policy."
        ) from exc
    if not isinstance(requirements, dict) or "requirements" not in requirements:
        raise store.StateConflict("Native administrator requirements are unknown.")
    caps = requirements["requirements"]
    if caps is not None and (
        not isinstance(caps, dict) or "network" not in caps or caps["network"] is not None
    ):
        raise store.StateConflict("Administrator network requirements prevent a verified grant.")
    return {
        **build,
        "backend_package": codex_compat._package_identity(),
        "requirements_digest": store.fingerprint(store.encoded(requirements)),
    }


def verify_backend(build):
    from .managed_transport import ManagedTransport, ManagedTransportError

    try:
        _probe_profile(build, ManagedTransport)
    except (OSError, ManagedTransportError, ValueError) as exc:
        raise codex_compat.Incompatible(
            "The selected host cannot attest exact network domain profiles: " + str(exc)
        ) from exc


def _probe_profile(build, transport):
    with tempfile.TemporaryDirectory(prefix="harness-domain-probe-", dir="/tmp") as temp:
        work, env, scope, _ = codex_compat._fixture(
            Path(temp).resolve(strict=True), "local", "medium", "workspace-write"
        )
        with transport(
            build["entry"],
            work,
            env=env,
            executable_digest=build["entry_sha256"],
            root_permissions=scope.with_domains(1, ("probe.invalid",)),
            restore_profile=True,
        ):
            pass  # Startup attests the exact proxy profile and administrator requirements.


def observe_actor(mailbox, row):
    """Record native changes on the admitted root or its authenticated children."""
    from .codex_downgrade import saved_context
    from .managed_transport import ManagedTransport

    params = row.get("params") or {}
    method = row.get("method")
    if method not in ("item/completed", "turn/completed", "thread/settings/updated"):
        return
    root = mailbox.root
    actor = params.get("threadId")
    attempt = mailbox.connection_receipt["attempt"]
    child_spawn = None
    if method == "item/completed":
        if actor != root.thread or not mailbox.transport.writer_for(actor, params.get("turnId")):
            return
        child_spawn = ManagedTransport._spawn_evidence(
            actor, params.get("turnId"), params.get("item")
        )
        if child_spawn is None:
            return
        actor = child_spawn[0]
    elif not actor:
        return
    with mailbox.connect() as db, store.transaction(db):
        generation = db.execute(
            "SELECT l.alias FROM generations g JOIN lineages l ON l.id=g.lineage AND l.epoch=g.epoch WHERE g.lineage=? AND g.epoch=? AND g.native_thread=? AND g.endpoint=? AND l.retired=0",
            (root.lineage, root.epoch, root.thread, mailbox.endpoint),
        ).fetchone()
        if not generation:
            return
        prior = db.execute(
            "SELECT detail FROM events WHERE kind='network-actor-profile' AND lineage=? AND epoch=? AND json_extract(detail,'$.actor')=? AND json_extract(detail,'$.attempt')=? ORDER BY seq DESC LIMIT 1",
            (root.lineage, root.epoch, actor, attempt),
        ).fetchone()
        prior = json.loads(prior[0]) if prior else {}
        if actor == root.thread:
            role = generation[0]
        elif child_spawn:
            role = child_spawn[1].task_path.removeprefix("/root/")
        else:
            bound = db.execute(
                "SELECT slot FROM child_bindings WHERE child=? AND parent=? AND lineage=? AND epoch=?",
                (actor, root.thread, root.lineage, root.epoch),
            ).fetchone()
            role = bound[0] if bound else prior.get("role")
            if not role:
                role = next(
                    (
                        child["slot"]
                        for child in mailbox.connection_receipt.get("observed_startup_children", [])
                        if child["thread"] == actor
                    ),
                    None,
                )
            if not role:
                return
        scope = mailbox.permissions
        if actor != root.thread and scope.child_scope:
            scope = scope.child_scope
        profile = None
        turn = params.get("turn") or {}
        if method == "turn/completed" and turn.get("status") == "completed" and turn.get("id"):
            try:
                context = saved_context(actor)
            except codex_compat.Incompatible:
                context = {}
            observed = context.get("active_permission_profile") or {}
            sandbox = context.get("sandbox_policy")
            if (
                context.get("turn_id") == turn["id"]
                and context.get("approval_policy") == "on-request"
                and isinstance(observed, dict)
                and isinstance(sandbox, dict)
            ):
                if (
                    (
                        observed.get("id") == ":read-only"
                        or (
                            actor == root.thread
                            and mailbox.permissions.read_only_root().matches_profile(observed)
                        )
                    )
                    and sandbox.get("type") == "read-only"
                    and sandbox.get("network_access", False) is False
                ):
                    profile = ":read-only"
                elif (
                    context.get("cwd") == str(mailbox.worktree)
                    and (
                        scope.domain_revision or mailbox.connection_receipt.get("repository_access")
                    )
                    and scope.matches_profile(observed)
                ):
                    roots = sandbox.get("writable_roots")
                    # Native workspace-write defaults the additional roots to an empty
                    # list. Only infer that default for the recognized compact record.
                    if sandbox.keys() == {
                        "type",
                        "network_access",
                        "exclude_slash_tmp",
                        "exclude_tmpdir_env_var",
                    }:
                        roots = []
                    attested = {
                        "activePermissionProfile": observed,
                        "runtimeWorkspaceRoots": context.get(
                            "runtime_workspace_roots", [context["cwd"]]
                        ),
                        "approvalPolicy": context.get("approval_policy"),
                        "approvalsReviewer": context.get("approvals_reviewer"),
                        "sandbox": {
                            "type": "workspaceWrite"
                            if sandbox.get("type") == "workspace-write"
                            else None,
                            "writableRoots": roots,
                            "networkAccess": sandbox.get("network_access"),
                            "excludeSlashTmp": sandbox.get("exclude_slash_tmp"),
                            "excludeTmpdirEnvVar": sandbox.get("exclude_tmpdir_env_var"),
                        },
                    }
                    if scope.matches_start(attested):
                        profile = scope.name
        new = dict(actor=actor, role=role, attempt=attempt, profile=profile, turn=turn.get("id"))
        if not prior or (prior["profile"], prior["role"]) != (profile, role):
            store.event(db, "network-actor-profile", root.lineage, root.epoch, new)


def prior_profiles(db, reservation):
    rows = db.execute(
        """SELECT detail FROM events WHERE kind IN ('codex-writer-admitted','codex-writer-opening-refused')
        AND lineage=? AND epoch=? ORDER BY seq DESC""",
        (reservation["lineage"], reservation["epoch"]),
    )
    # Startup receipts and the latest completed native turn may refer to different
    # verified revisions, including restoration before a terminal turn was refused.
    # Keep those original actor/profile pairs separate from writer admission.
    dynamic = db.execute(
        "SELECT detail FROM events WHERE kind='network-actor-profile' AND lineage=? AND epoch=?",
        (reservation["lineage"], reservation["epoch"]),
    )
    children = [json.loads(row[0]) for row in dynamic]
    return {(r["actor"], r["profile"]) for r in children if r["profile"]} | {
        (actor, profile)
        for row in rows
        for actor, profile in json.loads(row[0]).get("domain_profiles", {}).items()
    }


def _actors(db, dep, revision):
    history = {
        p["revision"]: p["domains"]
        for (raw,) in db.execute("SELECT detail FROM events WHERE kind=?", (_POLICY,))
        for p in [json.loads(raw)]
    }
    rows = []
    for generation in db.execute(teams._ROSTER):
        if generation["retired"] or not generation["native_thread"]:
            continue
        key = generation["lineage"], generation["epoch"]
        records = db.execute(
            "SELECT detail FROM events WHERE lineage=? AND epoch=? AND kind='codex-writer-admitted' ORDER BY seq DESC",
            key,
        )
        admitted = [json.loads(row[0]) for row in records]
        observations = list(
            db.execute(
                "SELECT detail FROM events WHERE kind='network-actor-profile' AND lineage=? AND epoch=? ORDER BY seq",
                key,
            )
        )
        by_attempt = {r["attempt"]: r for r in admitted if r.get("attempt")}
        for admitted_writer in admitted:
            admitted_writer["last_observed_profiles"] = dict(
                admitted_writer.get("domain_profiles", {})
            )
        for entry in observations:
            item = json.loads(entry[0])
            writer = by_attempt.get(item["attempt"])
            if writer is not None:
                writer.setdefault("domain_profiles", {})[item["actor"]] = item["profile"]
                if item["profile"]:
                    writer["last_observed_profiles"][item["actor"]] = item["profile"]
                writer.setdefault("domain_roles", {})[item["actor"]] = item["role"]
        last = admitted[0] if admitted else {}
        connected = bool(
            last
            and last.get("endpoint") == generation["endpoint"]
            and presence.writer_connected(dep.id, dict(generation))
        )
        children = dict(
            db.execute("SELECT child,slot FROM child_bindings WHERE lineage=? AND epoch=?", key)
        )
        children.update(last.get("domain_roles", {}))
        for child in last.get("observed_startup_children", []):
            children[child["thread"]] = child["slot"]
        for actor, role in {generation["native_thread"]: generation["alias"], **children}.items():
            old = next((r for r in admitted if r["last_observed_profiles"].get(actor)), {})
            profile = old.get("last_observed_profiles", {}).get(actor)
            verified = old.get("domain_revision") if profile and profile != ":read-only" else None
            current = bool(
                connected
                and old
                and last["attempt"] == old["attempt"]
                and last.get("domain_profiles", {}).get(actor) == profile
            )
            status = "pending" if revision else "unknown"
            if generation["provider"] != "codex" or current and profile == ":read-only":
                status = "unavailable"
            elif current and verified == revision:
                status = "effective"
            rows.append(
                dict(
                    actor=actor,
                    role=role,
                    lineage=key[0],
                    epoch=key[1],
                    status=status,
                    effective_revision=verified if current else None,
                    last_verified_revision=verified,
                    last_verified_domains=history.get(verified),
                    retained_after_removal=sorted(
                        set(history.get(verified, [])) - set(history.get(revision, []))
                    )
                    if current
                    else [],
                    observed_profile=profile,
                    observation_attempt=old.get("attempt"),
                    observation_build=old.get("build"),
                    worker_build=last.get("build") if connected else None,
                )
            )
    return rows


def _sources(repo):
    directory = repo.worktree / ".codex" / "rules"
    if directory.resolve() != directory:
        return ["Project rule directory uses an indirect path; effective rules unknown."]
    found = []
    for path in sorted(directory.glob("*.rules")):
        label = str(path.relative_to(repo.worktree))
        try:
            with os.fdopen(
                os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
            ) as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > 256 * 1024:
                    raise ValueError("unknown rules")
                data = stream.read(256 * 1024 + 1)
            digest = hashlib.sha256(data).hexdigest()
            labels = []
            for node in ast.parse(data).body:
                call = getattr(node, "value", None)
                if (
                    not isinstance(call, ast.Call)
                    or getattr(call.func, "id", None) != "network_rule"
                ):
                    continue
                fields = {
                    kw.arg: kw.value.value
                    for kw in call.keywords
                    if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str)
                }
                if set(("host", "protocol", "decision")) <= fields.keys():
                    labels.append(f"{fields['protocol']} {fields['host']} {fields['decision']}")
            found.append(
                f"{label} · {digest} · " + (", ".join(labels) or "effective rules unknown")
            )
        except (OSError, ValueError, SyntaxError, RecursionError):
            found.append(f"{label} · effective rules unknown")
    return found


def inspect(repo):
    dep, key = target(repo)
    with store.connect(dep.directory, dep.id, readonly=True) as db:
        policy = desired(db)
        actors = _actors(db, dep, policy["revision"])
    return dict(
        **policy,
        deployment=dep.id,
        worktree_key=key[1],
        worktree=str(repo.worktree),
        team=teams._manifest(repo.worktree)[0],
        actors=actors,
        project_rule_files=_sources(repo),
        scope="Trusted project rules and administrator restrictions also apply. To adopt a pending revision, collect outstanding work, exit the original writer with /exit, then use its exact managed resume.",
    )


def preview(repo, action, value):
    if action not in ("add", "remove"):
        raise ValueError("Choose add or remove.")
    name = hostname(value)
    view = inspect(repo)
    domains = set(view["domains"])
    if (name in domains) == (action == "add"):
        raise ValueError("The hostname already has the requested state.")
    if action == "add" and len(domains) >= 128:
        raise ValueError("A team can have at most 128 explicit hostnames.")
    from .dashboard_config import _current

    files, base = _current(repo)
    manifest = config.compile_portable(files, project=repo.worktree)[0]
    if not any(root.get("provider", "codex") == "codex" for root in manifest["roots"].values()):
        raise ValueError("This team has no managed Codex seat.")
    proposal = dict(
        **view,
        add=[name] if action == "add" else [],
        remove=[name] if action == "remove" else [],
        pending_actors=[
            actor["actor"] for actor in view["actors"] if actor["status"] != "unavailable"
        ],
        backend=_capability(repo),
        base=base,
    )
    ticket = secrets.token_urlsafe(32)
    dep, _ = target(repo)
    with store.connect(dep.directory, dep.id) as db, store.transaction(db):
        if desired(db)["revision"] != view["revision"]:
            raise store.StateConflict("Team domains changed. Preview again.")
        store.event(
            db,
            _PREVIEW,
            None,
            None,
            dict(key=store.fingerprint(ticket), proposal=proposal, expires=time.time() + 120),
        )
    return {"ticket": ticket, "proposal": proposal}


def finish(repo, ticket, *, cancel=False):
    from .dashboard_config import _current

    if not isinstance(ticket, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", ticket):
        raise ValueError("Use the ticket from the reviewed domain preview.")
    key = store.fingerprint(ticket)
    dep, target_id = target(repo)
    with store.connect(dep.directory, dep.id) as db, store.transaction(db):
        row = db.execute(
            "SELECT kind,detail FROM events WHERE kind IN (?,?) AND json_extract(detail,'$.key')=? ORDER BY seq DESC LIMIT 1",
            (_PREVIEW, _USED, key),
        ).fetchone()
        if row is None or row["kind"] != _PREVIEW:
            raise store.StateConflict(
                "This domain preview is unavailable or has already been used."
            )
        saved = json.loads(row["detail"])
        p = saved["proposal"]
        if (p["deployment"], p["worktree_key"]) != target_id:
            raise store.StateConflict("The preview belongs to another team or worktree.")
        store.event(db, _USED, None, None, {"key": key})
    if cancel:
        return {"state": "cancelled", "revision": p["revision"]}
    if (
        time.time() >= saved["expires"]
        or _current(repo)[1] != p["base"]
        or _capability(repo) != p["backend"]
        or _sources(repo) != p["project_rule_files"]
    ):
        raise store.StateConflict(
            "The preview expired or its backend, worktree or policy sources changed. Preview again."
        )
    with store.connect(dep.directory, dep.id) as db, store.transaction(db):
        policy = desired(db)
        if (
            policy["revision"] != p["revision"]
            or _actors(db, dep, policy["revision"]) != p["actors"]
            or time.time() >= saved["expires"]
        ):
            raise store.StateConflict("Domain revision changed or preview expired. Preview again.")
        revision = policy["revision"] + 1
        names = sorted((set(policy["domains"]) | set(p["add"])) - set(p["remove"]))
        store.event(
            db,
            _POLICY,
            None,
            None,
            dict(
                revision=revision,
                domains=names,
                add=p["add"],
                remove=p["remove"],
                worktree=p["worktree"],
                backend=p["backend"],
            ),
        )
    return {"state": "saved", "revision": revision, "domains": names}
