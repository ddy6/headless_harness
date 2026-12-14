"""Broker-owned startup of a writable root with a read-only reviewer.

Runs under the generation's writer lock before connecting a terminal client.
Every operation that can create work is journaled before submission.
"""

import re
import threading
from contextlib import nullcontext

from . import store
from .managed_policy import RootPermissions
from .managed_transport import ManagedTransport, ManagedTransportError, _thread_uuid


def require(condition, operation):
    if not condition:
        raise ManagedTransportError("Unverified managed startup: " + operation)


class FamilyTransport(ManagedTransport):
    """Keep the original reviewer loaded read-only across the root's grant transition."""

    def __init__(self, *args, root_permissions, **kwargs):
        super().__init__(*args, root_permissions=root_permissions, **kwargs)
        self.target = root_permissions
        self.transition_target = None
        self.changed = threading.Event()

    def restore_readonly_root(self, root, spec, policy):
        require(
            self._thread is None and self._front is None and not self._launch_used,
            "exclusive unused receiving connection",
        )
        result = check_policy(self, root, None, spec, policy, cold_readonly=True)
        self._resume_id = root
        self.root_permissions = policy
        self._accept_start(
            result,
            {"model": spec["model"], "config": {"model_reasoning_effort": spec["effort"]}},
            resumed=True,
        )

    def transition(self, root, target=None):
        require(self._front is None and self._thread == root, "exclusive original bootstrap root")
        target = target or self.target
        self.transition_target = target
        self.changed.clear()
        self._request(
            "thread/settings/update",
            {
                "threadId": root,
                "permissions": target.name,
                **(
                    {"approvalsReviewer": "auto_review"}
                    if target.development
                    else {"approvalsReviewer": self._scope["approvalsReviewer"]}
                    if self._scope.get("approvalsReviewer")
                    else {}
                ),
            },
        )
        require(
            self.changed.wait(8) and self._grants, "matching original-root native settings event"
        )

    def _observe(self, method, params):
        target = self.transition_target
        if (
            target
            and method == "thread/settings/updated"
            and params.get("threadId") == self._thread
        ):
            fields = params.get("threadSettings") or {}
            require(
                target.matches_profile(fields.get("activePermissionProfile"))
                and fields.get("approvalPolicy") == "on-request"
                and (fields.get("sandboxPolicy") or {}).get("type")
                == ("readOnly" if target.narrowed else "workspaceWrite")
                and (
                    not target.narrowed
                    or target.matches_start({**fields, "sandbox": fields.get("sandboxPolicy")})
                    and fields.get("approvalsReviewer") == self._scope.get("approvalsReviewer")
                )
                and fields.get("cwd") == str(self.worktree)
                and fields.get("model") == self._scope.get("model")
                and fields.get("effort") == self._scope.get("reasoningEffort")
                and fields.get("modelProvider") == self._scope.get("modelProvider")
                and (not target.development or fields.get("approvalsReviewer") == "auto_review"),
                "root transition event",
            )
            with self._state:
                self.root_permissions = target
                self._scope.update(
                    sandbox=fields["sandboxPolicy"],
                    approvalsReviewer=fields.get("approvalsReviewer"),
                )
                self.transition_target = None
            super()._observe(method, params)
            self.changed.set()
            return
        super()._observe(method, params)


class SetupTransport(FamilyTransport):
    """One private controller connection. No terminal, mailbox, WAIT or graph callbacks."""

    def __init__(
        self,
        codex,
        worktree,
        *,
        target,
        role_files,
        executable_digest,
        opening_dispatch=nullcontext,
    ):
        super().__init__(
            codex,
            worktree,
            root_permissions=target,
            opening_dispatch=opening_dispatch,
            restore_profile=True,
            settings=("multi_agent_v2", "multi_agent_v2_dynamic_tools"),
            role_files=role_files,
            executable_digest=executable_digest,
        )
        self.child_completions = {}

    def accept_readonly(self, result, params):
        self.root_permissions = RootPermissions(self.worktree)
        self._accept_start(result, params)

    def completed_turn(self, root, turn_id, stage):
        # The first rollout can still be empty after turn/start acknowledges.
        # Join the reply and completion on this connection before reading storage.
        with self._state:

            def finished():
                turn = self._turns.get(turn_id)
                return self._failure or not self._grants or (turn and turn.completed)

            self._state.wait_for(finished, timeout=120)
            self._check()
            turn = self._turns.get(turn_id)
            require(
                self._grants
                and self._thread == root
                and turn
                and turn.completed
                and turn.writer == "controller",
                stage + " completion on the original setup connection",
            )
        rows = self._request(
            "thread/turns/list",
            {
                "threadId": root,
                "limit": 1,
                "sortDirection": "desc",
                "itemsView": "full",
            },
        ).get("data", [])
        require(
            len(rows) == 1 and rows[0].get("id") == turn_id and rows[0].get("itemsView") == "full",
            stage + " original turn with full items",
        )
        if rows[0].get("status") != "completed":
            reason = (rows[0].get("error") or {}).get("message", "")
            denied = (
                isinstance(reason, str)
                and "sandbox_apply" in reason
                and "Operation not permitted" in reason
            )
            raise ManagedTransportError(
                f"Original startup turn {turn_id} did not complete at {stage}."
                + (" Native sandbox setup was denied." if denied else "")
            )
        return rows[0]

    def completed_child_history(self, root, child, count):
        with self._state:
            self._state.wait_for(
                lambda: (
                    self._failure
                    or not self._grants
                    or len(self.child_completions.get(child, ())) >= count
                ),
                timeout=60,
            )
            self._check()
            completed = tuple(self.child_completions.get(child, ()))
            require(
                self._grants and self._thread == root and len(completed) == count,
                "completion of the original child's turn",
            )
        view = history(self, child)
        require(
            view.get("parentThreadId") == root
            and tuple(t.get("id") for t in view.get("turns", [])) == completed,
            "original child's completed history",
        )
        return view["turns"]

    def _observe(self, method, params):
        child = params.get("threadId")
        if (
            method == "turn/completed"
            and self._thread
            and child != self._thread
            and _thread_uuid(child)
        ):
            turn_id = (params.get("turn") or {}).get("id")
            require(_thread_uuid(turn_id), "child completion identity")
            with self._state:
                turns = self.child_completions.setdefault(child, [])
                if turn_id not in turns:
                    turns.append(turn_id)
                require(
                    len(turns) <= 2 and len(self.child_completions) <= 2, "bounded startup family"
                )
                self._state.notify_all()
        super()._observe(method, params)


def history(native, thread):
    value = native._request("thread/read", {"threadId": thread, "includeTurns": True})["thread"]
    require(value.get("id") == thread, "thread/read original identity")
    return value


def turn(native, root, prompt, stage, record):
    record(stage + "-attempt", {"root": root})
    result = native._request(
        "turn/start", {"threadId": root, "input": [{"type": "text", "text": prompt}]}
    )
    turn_id = result["turn"]["id"]
    require(_thread_uuid(turn_id), stage + " turn identity")
    record(stage + "-submitted", {"root": root, "turn": turn_id})
    return native.completed_turn(root, turn_id, stage)


def check_policy(
    native,
    thread,
    parent,
    slot,
    policy,
    *,
    resume=None,
    cold_readonly=False,
    select_revision=False,
    select_profile=False,
):
    # A read precedes resume so a live or ambiguous thread is never borrowed.
    item = native._request("thread/read", {"threadId": thread, "includeTurns": False})["thread"]
    require(
        item.get("id") == thread
        and item.get("parentThreadId") == parent
        and item.get("status", {}).get("type") in ("idle", "notLoaded"),
        "original idle thread and direct parent",
    )
    params = {"threadId": thread, "excludeTurns": True}
    if cold_readonly:
        require(
            parent is None
            and item["status"]["type"] == "notLoaded"
            and policy == RootPermissions(policy.worktree),
            "unloaded original root for read-only restoration",
        )
        params["permissions"] = policy.name
    elif select_profile or (select_revision and policy.domain_revision):
        params["permissions"] = policy.name
    options = getattr(native, "wake_options", None)
    if parent is None and isinstance(options, dict) and options:
        from .wake import OVERRIDE

        require(set(options) == {OVERRIDE} and type(options[OVERRIDE]) is bool, "wake policy")
        params["config"] = dict(options)
    view = resume(params) if resume else native._request("thread/resume", params)
    require(
        view["thread"].get("id") == thread
        and view["thread"].get("parentThreadId") == parent
        and view["thread"].get("status", {}).get("type") == "idle"
        and view.get("cwd") == str(policy.worktree)
        and view.get("model") == slot["model"]
        and view.get("reasoningEffort") == slot["effort"]
        and view.get("approvalPolicy") == "on-request"
        and policy.matches_start(view),
        "original model, effort, approval and effective permissions",
    )
    if hasattr(native, "domain_profiles"):
        native.domain_profiles[thread] = policy.name
    return view


def children(native, root):
    page = native._request("thread/list", {"parentThreadId": root, "limit": 10})
    rows = page.get("data") if isinstance(page, dict) else None
    require(
        isinstance(rows, list)
        and not page.get("nextCursor")
        and all(
            isinstance(row, dict)
            and _thread_uuid(row.get("id"))
            and row["id"] != root
            and row.get("parentThreadId") == root
            and isinstance(row.get("status"), dict)
            for row in rows
        ),
        "complete direct-child inventory",
    )
    require(len({r["id"] for r in rows}) == len(rows), "unique direct-child identities")
    return {r["id"]: r for r in rows}


def ready(native, root, spec, slot_name, profile, spawning_turn, known, policy, record):
    slot = spec["slots"][slot_name]
    direct = children(native, root)
    created = set(direct) - set(known)
    require(len(created) == 1 and set(known).issubset(direct), "exactly one new " + slot_name)
    (child,) = created
    record(slot_name + "-observed", {"root": root, "child": child})
    require(direct[child].get("agentRole") == profile, "original named " + slot_name)
    evidence = [
        native._spawn_evidence(root, spawning_turn["id"], item) for item in spawning_turn["items"]
    ]
    matches = [e for e in evidence if e and e[0] == child]
    require(len(matches) == 1, "native spawn item for " + slot_name)
    spawn = matches[0][1]
    require(
        (spawn.task_path, spawn.model, spawn.effort)
        == ("/root/" + slot_name, slot["model"], slot["effort"]),
        "native task path and settings",
    )
    turns = native.completed_child_history(root, child, 1)
    require(len(turns) == 1 and message(turns[0], "READY"), slot_name + " READY")
    check_policy(native, child, root, slot, policy)
    return {
        "parent": root,
        "child": child,
        "slot": slot_name,
        "ordinal": 0,
        "role": slot["role"],
        "model": slot["model"],
        "effort": slot["effort"],
        "profile": profile,
        "task_path": spawn.task_path,
        "spawn_turn": spawn.turn,
        "spawn_item": spawn.item,
        "boot_turn": turns[0]["id"],
        "permission_profile": policy.name,
        "approval_policy": "on-request",
        "role_revision": slot["role_revision"],
    }


def message(turn, expected):
    items = turn.get("items") or []
    replies = [i.get("text") for i in items if i.get("type") == "agentMessage"]
    return (
        turn.get("status") == "completed"
        and _thread_uuid(turn.get("id"))
        and all(i.get("type") in ("userMessage", "reasoning", "agentMessage") for i in items)
        and len(replies) == 1
        and isinstance(replies[0], str)
        and replies[0].strip() == expected
    )


def delayed_reviewer_ready(native, child, turn, spawn):
    """The sole auto reviewer may use exactly one native one-second startup sleep."""
    if (
        not isinstance(turn, dict)
        or not _thread_uuid(child)
        or not _thread_uuid(spawn)
        or not _thread_uuid(turn.get("id"))
        or turn["id"] == spawn
        or turn.get("rootTurnId") != spawn
        or turn.get("clientTurnId") is not None
        or turn.get("status") != "completed"
        or turn.get("error") is not None
        or turn.get("itemsView") != "full"
    ):
        return False
    items = turn.get("items")
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        return False
    actions = [i for i in items if i.get("type") != "reasoning"]
    if [i.get("type") for i in actions] != ["sleep", "agentMessage"]:
        return False
    delay, reply = actions
    start, end, ready = (
        delay.get("startedAtMs"),
        delay.get("completedAtMs"),
        reply.get("startedAtMs"),
    )
    if not (
        items[-1] is reply
        and reply.get("phase") in (None, "final_answer")
        and isinstance(reply.get("text"), str)
        and reply["text"].strip() == "READY"
        and isinstance(delay.get("id"), str)
        and 0 < len(delay["id"]) <= 256
        and sum(i.get("id") == delay["id"] for i in items) == 1
        and type(delay.get("durationMs")) is int
        and delay["durationMs"] == 1000
        and all(type(t) is int and t > 0 for t in (start, end, ready))
        and start + 1000 <= end <= ready
    ):
        return False
    receipt = native._request(
        "thread/items/read",
        {"threadId": child, "turnId": turn["id"], "itemIds": [delay["id"]]},
    )
    entries = receipt.get("data") if isinstance(receipt, dict) else None
    return (
        isinstance(entries, list)
        and len(entries) == 1
        and isinstance(entries[0], dict)
        and entries[0].get("turnId") == turn["id"]
        and entries[0].get("outputDeferred", False) is False
        and entries[0].get("item") == delay
    )


def _historical_ready(turn, *, guarded):
    if message(turn, "READY"):
        return "exact"
    if guarded or turn.get("status") != "completed" or not _thread_uuid(turn.get("id")):
        return None
    # Older operator-started slots acknowledged their assignment in prose.
    # This is observational evidence only. Never create a return grant from it.
    replies = [i.get("text") for i in turn.get("items", []) if i.get("type") == "agentMessage"]
    if (
        replies
        and isinstance(replies[-1], str)
        and re.match(r"^ready(?:$|[.!](?:\s|$)|\s+[—–-]\s)", replies[-1].strip(), re.IGNORECASE)
    ):
        return "ordinary"
    return None


def family(native, spec, record, params, permissions, root_instructions):
    ro = RootPermissions(permissions.worktree)
    profiles = spec["managed_startup_roles"]
    options = native.permission_params(params["config"])
    # Declare the future profile but select read-only for this root and its first child.
    config = {**options["config"], "default_permissions": ro.name}
    record("root-start-attempt", {})
    result = native._request(
        "thread/start",
        {
            **params,
            "config": config,
            "permissions": ro.name,
            "developerInstructions": root_instructions,
            "runtimeWorkspaceRoots": [str(ro.worktree)],
            **({"approvalsReviewer": "auto_review"} if permissions.development else {}),
        },
    )
    root = result["thread"]["id"]
    require(_thread_uuid(root), "original native root ID")
    record("root-observed", {"root": root})
    require(
        not result["thread"].get("parentThreadId")
        and not result["thread"].get("turns")
        and result.get("cwd") == str(ro.worktree)
        and result.get("model") == spec["model"]
        and result.get("reasoningEffort") == spec["effort"]
        and result.get("approvalPolicy") == "on-request"
        and ro.matches_start(result),
        "fresh read-only root",
    )
    native.accept_readonly(result, params)
    record("root-read-only", {"root": root})
    receipts = []

    def start_slot(name, policy):
        slot = spec["slots"][name]
        prompt = (
            f"Start exactly one direct child, task_name {name}, agent_type {profiles[name]}, "
            f"model {slot['model']}, reasoning_effort {slot['effort']}, clean context. "
            "Use its assigned native role instructions. Ask it to reply exactly READY and finish. "
            "Wait for its READY. Do not start any other work or child."
        )
        result = turn(native, root, prompt, name, record)
        receipt = ready(
            native,
            root,
            spec,
            name,
            profiles[name],
            result,
            [r["child"] for r in receipts],
            policy,
            record,
        )
        record(name + "-ready", receipt)
        receipts.append(receipt)

    start_slot("reviewer", ro)
    if spec.get("family", {}).get("transfer"):
        start_slot("copilot", ro)
    reviewer = receipts[0]["child"]
    record("root-policy-attempt", {"root": root, "reviewer": reviewer})
    child_scope = permissions.child_scope or permissions
    if permissions.child_scope:
        native.transition(root, child_scope)
    else:
        native.transition(root)
    check_policy(native, root, None, spec, child_scope)
    check_policy(native, reviewer, root, spec["slots"]["reviewer"], ro)
    turn(
        native,
        root,
        "Send one follow-up to your original /root/reviewer. Ask it to reply exactly "
        "ORIGINAL_REVIEWER_CONFIRMED and finish. Wait for its reply. Do not spawn a child.",
        "original-reviewer-followup",
        record,
    )
    seen = native.completed_child_history(root, reviewer, 2)
    require(
        len(seen) == 2
        and seen[0]["id"] == receipts[0]["boot_turn"]
        and message(seen[1], "ORIGINAL_REVIEWER_CONFIRMED"),
        "same reviewer follow-up",
    )
    check_policy(native, root, None, spec, child_scope)
    check_policy(native, reviewer, root, spec["slots"]["reviewer"], ro)
    record("mixed-policy-confirmed", {"root": root, "reviewer": reviewer, "turn": seen[1]["id"]})
    if "copilot" in profiles and not spec.get("family", {}).get("transfer"):
        start_slot("copilot", child_scope)
    if permissions.child_scope:
        native.transition(root)
    verify(native, root, spec, receipts, permissions)
    record("verified", {"root": root, "children": receipts})
    return root, receipts


def task_scope(policy):
    return (
        not policy.development
        and not policy.git_sync
        and not policy.domain_names
        and policy.child_scope is None
    )


def demand_children(db, original):
    children = [
        dict(row)
        for row in db.execute(
            """SELECT b.*, s.receipt, s.id AS intent, EXISTS(
        SELECT 1 FROM child_slots a JOIN slot_receipts x ON x.intent=a.id AND x.id=a.receipt
        WHERE a.parent=b.parent AND a.slot=b.slot AND a.ordinal=0 AND a.state='archived'
        AND x.step='archived' AND b.ordinal=1) AS replacement FROM child_bindings b
        JOIN child_slots s ON (s.lineage,s.epoch,s.parent,s.child,s.slot,s.ordinal)
          =(b.lineage,b.epoch,b.parent,b.child,b.slot,b.ordinal)
        JOIN slot_receipts r ON r.id=s.receipt AND r.intent=s.id AND r.step='ready'
        WHERE b.lineage=? AND b.epoch=? AND b.parent=? AND s.state='ready'""",
            (original.lineage, original.epoch, original.thread),
        )
    ]
    if children:
        from .family import records

        tasks = records(db, original.lineage, original.epoch)
        for binding in children:
            task = tasks.get(binding["intent"])
            if task and task.get("child") == binding["child"] and task["parent"] == original.thread:
                binding["grant"] = task.get("grant")
    return children


def demand_policy(native, root, binding, slot, item, permissions, readonly, *, family_task=False):
    child = binding["child"]
    require(
        binding["parent"] == root
        and slot.get("activation") == "demand"
        and 0 <= binding["ordinal"] < slot["count"] + int(binding.get("replacement", False))
        and (binding["role"], binding["model"], binding["effort"])
        == (slot["role"], slot["model"], slot["effort"])
        and item.get("status", {}).get("type") in ("idle", "notLoaded"),
        "registered idle demand child",
    )
    policy = original_child_policy(native, child, slot, permissions, readonly, task=family_task)
    if family_task:
        grant = "read-only" if policy == readonly else "workspace-write"
        require(binding.get("grant") == grant, "original enrolled task grant")
    return policy


def _task_sandbox_matches(context, policy):
    """Check the saved turn's actual sandbox before accepting a named task grant."""
    path = str(policy.worktree)
    sandbox = context.get("sandbox_policy")
    if (
        not task_scope(policy)
        or context.get("cwd", path) != path
        or context.get("runtime_workspace_roots", [path]) != [path]
        or not isinstance(sandbox, dict)
    ):
        return False
    if policy.name == ":read-only":
        return (
            sandbox.keys() <= {"type", "network_access"}
            and sandbox.get("type") == "read-only"
            and sandbox.get("network_access", False) is False
        )
    # The compact native workspace record omits empty additional roots.
    # Do not default unknown fields, missing exclusions or a missing network bit.
    return (
        sandbox.keys()
        <= {
            "type",
            "network_access",
            "writable_roots",
            "exclude_slash_tmp",
            "exclude_tmpdir_env_var",
        }
        and sandbox.get("type") == "workspace-write"
        and sandbox.get("network_access") is False
        and sandbox.get("writable_roots", []) in ([], [path])
        and sandbox.get("exclude_slash_tmp") is True
        and sandbox.get("exclude_tmpdir_env_var") is True
    )


def original_child_policy(
    native,
    child,
    slot,
    permissions,
    readonly,
    *,
    narrow_root=None,
    task=False,
    expected_turn=None,
    expected_items=None,
):
    from .codex_compat import Incompatible
    from .codex_downgrade import saved_context

    try:
        context = saved_context(child)
    except (Incompatible, OSError) as error:
        raise ManagedTransportError("Cannot verify the original child's saved grant.") from error
    last = native._request(
        "thread/turns/list",
        {
            "threadId": child,
            "limit": 1,
            "sortDirection": "desc",
            "itemsView": "full",
        },
    ).get("data", [])
    require(
        len(last) == 1
        and last[0].get("status") == "completed"
        and _thread_uuid(context.get("turn_id"))
        and last[0].get("id") == context["turn_id"]
        and (expected_turn is None or context["turn_id"] == expected_turn)
        and (
            expected_items is None
            or (
                last[0].get("items") == expected_items
                and last[0].get("itemsView", "full") == "full"
                and last[0].get("error") is None
            )
        )
        and context.get("approval_policy") == "on-request"
        and (context.get("model"), context.get("effort")) == (slot["model"], slot["effort"]),
        "original child turn and effective settings",
    )
    profile = context.get("active_permission_profile")
    if narrow_root and narrow_root.matches_profile(profile):
        return narrow_root
    if readonly.matches_profile(profile):
        policy = readonly
    else:
        require(
            isinstance(profile, dict)
            and profile.get("extends") == ":read-only"
            and permissions.original_profile(child, profile.get("id"))
            and (not permissions.development or context.get("approvals_reviewer") == "auto_review"),
            "original child permission grant",
        )
        policy = permissions
    if task:
        require(_task_sandbox_matches(context, policy), "effective task sandbox")
    return policy


def verify(
    native,
    root,
    spec,
    receipts,
    permissions,
    *,
    receiving=False,
    demand=(),
    verify_prior_revision=False,
    selected_root=None,
):
    readonly = RootPermissions(permissions.worktree)
    both_readonly = spec.get("family", {}).get("transfer")
    direct = children(native, root)
    child_scope = permissions.child_scope or permissions
    expected_slots = set(spec["managed_startup_roles"])
    demand_ids = {r["child"] for r in demand}
    require(
        "reviewer" in expected_slots
        and len(receipts) == len(expected_slots)
        and {r["slot"] for r in receipts} == expected_slots
        and not demand_ids.intersection(r["child"] for r in receipts)
        and set(direct) == {r["child"] for r in receipts} | demand_ids,
        "original startup family",
    )
    for r in receipts:
        slot = spec["slots"][r["slot"]]
        child = r["child"]
        reviewer = r["slot"] == "reviewer"
        policy = readonly if reviewer or both_readonly else child_scope
        require(
            policy.original_profile(child, r["permission_profile"])
            and r["approval_policy"] == "on-request"
            and r["parent"] == root
            and direct[child].get("agentRole") == spec["managed_startup_roles"][r["slot"]]
            and direct[child].get("status", {}).get("type") in {"idle", "notLoaded"}
            and slot["role_revision"] == r["role_revision"],
            "original role snapshot",
        )
        boot = native._request(
            "thread/turns/list",
            {"threadId": child, "limit": 1, "sortDirection": "asc", "itemsView": "full"},
        )["data"]
        require(
            len(boot) == 1 and boot[0]["id"] == r["boot_turn"] and message(boot[0], "READY"),
            "original READY",
        )

    if verify_prior_revision:
        root_policy = original_child_policy(
            native,
            root,
            spec,
            permissions,
            readonly,
            narrow_root=permissions.read_only_root() if selected_root else None,
        )
        require(
            root_policy == permissions
            or selected_root
            and root_policy == permissions.read_only_root(),
            "original root grant before network revision",
        )
        for receipt in receipts:
            child, name = receipt["child"], receipt["slot"]
            previous = original_child_policy(
                native, child, spec["slots"][name], child_scope, readonly
            )
            require(
                previous == (readonly if name == "reviewer" or both_readonly else child_scope),
                "original startup grant before network revision",
            )

    later = [
        (
            r,
            demand_policy(
                native,
                root,
                r,
                spec["slots"].get(r["slot"], {}),
                direct[r["child"]],
                child_scope,
                readonly,
                family_task=bool(spec.get("family")),
            ),
        )
        for r in demand
    ]
    if spec.get("family"):
        from .family import profile

        require(
            all(
                (policy == readonly or task_scope(policy))
                and direct[r["child"]].get("agentRole") == profile(spec)
                for r, policy in later
            ),
            "approved task profiles without network or Git grants",
        )
    if receiving:
        # A cold child inherits the loaded parent's grant on these native builds.
        reviewer = next(r["child"] for r in receipts if r["slot"] == "reviewer")
        native.restore_readonly_root(root, spec, readonly)
        check_policy(native, reviewer, root, spec["slots"]["reviewer"], readonly)
        if both_readonly:
            copilot = next(r["child"] for r in receipts if r["slot"] == "copilot")
            check_policy(native, copilot, root, spec["slots"]["copilot"], readonly)
        for r, policy in later:
            if policy == readonly:
                check_policy(native, r["child"], root, spec["slots"][r["slot"]], policy)
        # Cold children inherit the loaded parent. Restore the enrolled writable
        # actors first, then select the root's grant before exposing input.
        if permissions.child_scope:
            native.transition(root, child_scope)
        else:
            native.transition(root)
    check_policy(
        native,
        root,
        None,
        spec,
        child_scope if receiving else selected_root or permissions,
        select_profile=selected_root is not None,
    )
    for r in receipts:
        name = r["slot"]
        policy = readonly if name == "reviewer" or both_readonly else child_scope
        check_policy(
            native,
            r["child"],
            root,
            spec["slots"][name],
            policy,
            select_profile=selected_root is not None,
        )
    for r, policy in later:
        check_policy(
            native,
            r["child"],
            root,
            spec["slots"][r["slot"]],
            policy,
            select_profile=selected_root is not None,
        )
    if receiving and (
        permissions.child_scope or selected_root is not None and selected_root.narrowed
    ):
        selected_root = selected_root or permissions
        native.transition(root, selected_root)
        check_policy(native, root, None, spec, selected_root, select_profile=True)
        for row in receipts:
            slot = row["slot"]
            check_policy(
                native,
                row["child"],
                root,
                spec["slots"][slot],
                readonly if slot == "reviewer" or both_readonly else child_scope,
            )
        for row, policy in later:
            check_policy(native, row["child"], root, spec["slots"][row["slot"]], policy)


def journal(directory, deployment_id, reservation, stage, detail):
    with store.connect(directory, deployment_id) as db, store.transaction(db):
        owner = (reservation["lineage"], reservation["epoch"])
        if (
            stage == "root-start-attempt"
            and db.execute(
                "SELECT 1 FROM events WHERE lineage=? AND epoch=? AND kind='managed-family-progress'",
                owner,
            ).fetchone()
        ):
            raise store.UnresolvedEffect("Inspect the existing native startup before continuing.")
        store.event(db, "managed-family-progress", *owner, {"stage": stage, **detail})


def verify_saved_roles(directory, spec):
    roles = {spec["role"]: spec["role_revision"]}
    roles.update({s["role"]: s["role_revision"] for s in spec.get("slots", {}).values()})
    for role, revision in roles.items():
        snapshot = directory / "role-snapshots" / revision / (role + ".md")
        store.private_dir(snapshot.parent)
        digests = spec.get("instruction_digests") or {}
        if snapshot.is_symlink() or not snapshot.is_file() or role not in digests:
            raise store.StateConflict("The saved role snapshot requires reconciliation.")
        if store.fingerprint(snapshot.read_text()) != digests[role]:
            raise store.StateConflict("The saved role instructions changed.")


def _legacy_spawns(native, root, startup, direct):
    if not startup:
        return {}
    source = native._request(
        "thread/turns/list",
        {"threadId": root, "limit": 8, "sortDirection": "asc", "itemsView": "full"},
    )
    observed = {}
    for turn in source.get("data", []):
        if turn.get("status") != "completed" or not _thread_uuid(turn.get("id")):
            continue
        for item in turn.get("items", []):
            proof = native._spawn_evidence(root, turn["id"], item)
            if proof is None:
                continue
            ident, spawn = proof
            name = spawn.task_path.removeprefix("/root/")
            if name not in startup:
                continue
            slot = startup[name]
            require(
                ident in direct and (spawn.model, spawn.effort) == (slot["model"], slot["effort"]),
                "original native startup edge and role settings",
            )
            by_child = observed.setdefault(name, {})
            require(ident not in by_child, "unique original spawn for " + name)
            by_child[ident] = spawn
    return observed


def verify_legacy_children(
    native,
    original,
    spec,
    directory,
    deployment_id,
    permissions,
    *,
    root_settings,
    selected_root=None,
    subscription=None,
):
    """Account for the whole family before the historical writer accepts operator work."""
    with store.connect(directory, deployment_id, readonly=True) as db:
        bound = [
            dict(row)
            for row in db.execute(
                "SELECT * FROM child_bindings WHERE lineage=? AND epoch=?",
                (original.lineage, original.epoch),
            )
        ]
        # Each open reservation must join its original binding and unique READY receipt.
        open_slots = db.execute(
            "SELECT COUNT(*) FROM child_slots WHERE lineage=? AND epoch=? AND state!='closed'",
            (original.lineage, original.epoch),
        ).fetchone()[0]
        require(
            open_slots == len(demand_children(db, original)), "resolved original child reservations"
        )

    root = original.thread
    direct = children(native, root)
    slots = spec.get("slots", {})
    startup = {name: slot for name, slot in slots.items() if slot["activation"] == "startup"}
    observed = _legacy_spawns(native, root, startup, direct)
    owners = {}
    for name, slot in startup.items():
        occupants = observed.get(name, {})
        require(len(occupants) == slot["count"], "original startup occupant for " + name)
        for child in occupants:
            require(child not in owners, "one original slot per child")
            owners[child] = name
    for row in bound:
        child, name = row["child"], row["slot"]
        slot = slots.get(name, {})
        require(
            row["parent"] == root
            and child in direct
            and row["role"] == slot.get("role")
            and (row["model"], row["effort"]) == (slot["model"], slot["effort"])
            and 0 <= row["ordinal"] < slot["count"]
            and (
                owners.get(child) == name
                or (child not in owners and slot["activation"] == "demand")
            ),
            "saved native child and slot",
        )
        owners[child] = name

    def check_inventory(inventory):
        require(set(inventory) == set(owners), "accounted original direct-child inventory")
        for child, name in owners.items():
            require(
                inventory[child]["status"].get("type") in ("idle", "notLoaded"),
                "idle original " + name,
            )

    check_inventory(direct)
    if spec.get("wait_policy") and getattr(native, "executable_digest", None):
        from .wake import exclusive

        exclusive(native, [root, *direct])
    # Restoring a parent can affect what the receiving server reports for its children.
    # Read each original grant before loading the parent, then check it on the receiver.
    readonly = RootPermissions(permissions.worktree)
    policies = {
        child: original_child_policy(native, child, slots[name], permissions, readonly)
        for child, name in owners.items()
    }
    if permissions.domain_revision:
        from .codex_downgrade import saved_context

        prior = saved_context(root).get("active_permission_profile") or {}
        require(
            permissions.original_profile(root, prior.get("id"))
            or (selected_root is not None and permissions.read_only_root().matches_profile(prior)),
            "original root grant before network revision",
        )
    model, effort = root_settings
    resume = None
    if subscription is not None:
        (reviewer,) = observed["reviewer"]

        def resume(params):
            return subscription.restore(reviewer, params)

    check_policy(
        native,
        root,
        None,
        {"model": model, "effort": effort},
        selected_root or permissions,
        resume=resume,
        select_revision=True,
        select_profile=selected_root is not None,
    )
    observations = []
    for name, occupants in observed.items():
        slot = startup[name]
        for ident, spawn in occupants.items():
            first = native._request(
                "thread/turns/list",
                {"threadId": ident, "limit": 1, "sortDirection": "asc", "itemsView": "full"},
            )["data"]
            guarded = name == "reviewer" and bool(spec.get("managed_wait_reviewer"))
            ready_kind = _historical_ready(first[0], guarded=guarded) if len(first) == 1 else None
            if (
                guarded
                and spec.get("wait_policy") == "auto"
                and list(startup) == ["reviewer"]
                and slot["count"] == 1
                and len(first) == 1
                and delayed_reviewer_ready(native, ident, first[0], spawn.turn)
            ):
                # This restores identity only. A new writer cannot inherit a wake proof.
                ready_kind = "exact"
            require(ready_kind, "original READY for " + name)
            policy = policies[ident]
            view = check_policy(
                native,
                ident,
                root,
                slot,
                policy,
                select_revision=True,
                select_profile=selected_root is not None,
            )
            if guarded:
                require(policy == readonly, "read-only enrolled WAIT reviewer")
                require(
                    direct[ident].get("agentRole") == spec["managed_wait_reviewer"],
                    "original enrolled reviewer profile",
                )
            observations.append(
                {
                    "slot": name,
                    "thread": ident,
                    "parent": original.thread,
                    "spawn_turn": spawn.turn,
                    "spawn_item": spawn.item,
                    "boot_turn": first[0]["id"],
                    "ready": ready_kind,
                    "permission_profile": view["activePermissionProfile"]["id"],
                    "role_revision": slot["role_revision"],
                    **(
                        {
                            "child": ident,
                            "profile": direct[ident]["agentRole"],
                            "task_path": spawn.task_path,
                            "model": view["model"],
                            "effort": view["reasoningEffort"],
                            "approval_policy": view["approvalPolicy"],
                        }
                        if guarded
                        else {}
                    ),
                }
            )
    for child, name in owners.items():
        if name not in startup:
            check_policy(
                native,
                child,
                root,
                slots[name],
                policies[child],
                select_revision=True,
                select_profile=selected_root is not None,
            )
    check_inventory(children(native, root))
    return observations
