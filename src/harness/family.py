"""Private, pre-launch approval of a named seat's fixed and bounded roles."""

import json
import tomllib

from . import store


def check(ok, message):
    if not ok:
        raise store.StateConflict(message)


def selected(db, alias):
    for row in db.execute("SELECT detail FROM events WHERE kind='family-policy' ORDER BY seq DESC"):
        p = json.loads(row[0])
        if p["alias"] == alias:
            if p["mode"] == "off":
                return None
            check(
                p.get("history") == history(db, alias),
                "A prior family was retired. Review the family for the new seat.",
            )
            return p


def history(db, alias):
    return store.fingerprint(
        store.encoded(
            [
                r[0]
                for r in db.execute(
                    "SELECT id FROM lineages WHERE alias=? AND retired=1 ORDER BY rowid", (alias,)
                )
            ]
        )
    )


def shape(compiled, alias, mode, transfer, replacement):
    spec = compiled["roots"][alias]
    fixed = {k for k, s in spec["slots"].items() if s["activation"] == "startup"}
    demand = set(spec["slots"]) - fixed
    exceptional = mode == "exceptional"
    check(
        spec.get("provider", "codex") == "codex"
        and fixed == ({"reviewer", "copilot"} if exceptional else {"reviewer"})
        and all(spec["slots"][k]["count"] == 1 for k in fixed)
        and len(demand) == 1
        and spec["native_slot_cap"] == 3,
        "Require one reviewer, plus two task places or a communicator and one specialist.",
    )
    slot = demand.pop()
    role = spec["slots"][slot]

    def duties(name):
        return set(compiled["roles"][spec["slots"][name]["role"]]["duties"])

    check(
        duties(slot) == {"scoped-review"}
        and "wait-owner" in duties("reviewer") <= {"wait-owner", "frozen-review", "peer-mail"}
        and role["count"] == (1 if exceptional else 2)
        and (not exceptional or (duties("copilot") == {"peer-mail"} and role["effort"] == "high")),
        "Check the fixed reviewer, communicator and scoped task duties and efforts.",
    )
    check(not replacement or exceptional, "Only exceptional slots support a replacement.")
    check(
        not transfer
        or (
            exceptional
            and spec.get("sibling_wait_transfer")
            and "copilot" in spec["peer_mail_handlers"]
        ),
        "No qualified sibling transfer route.",
    )
    return slot


def authority(files):
    """Pin every policy and asset, excluding only root preference scalars."""
    manifest = tomllib.loads(files["team.toml"])
    for row in [
        manifest.get("defaults", {}),
        *manifest["roots"].values(),
        *(r for r in manifest["roles"].values() if r["kind"] == "root"),
    ]:
        for key in ("model", "effort", "service_tier"):
            row.pop(key, None)
    return store.fingerprint(store.encoded({**files, "team.toml": manifest}))


def configure(args):
    from . import config, discovery, named

    repo, proof = named.resolve(args.name)
    with named.lock(repo):
        current, again = named.resolve(args.name)
        check(proof == again and current == repo, "Review the original name again.")
        dep = discovery.deployment_for(repo)
        alias = proof["identity"]["alias"]
        settings = config.read_config(repo.worktree / ".harness")
        compiled = config.compile_portable(settings, project=repo.worktree)[0]
        mode = args.mode
        if mode == "off":
            check(
                not (args.transfer or args.next_task), "Remove the family switches when disabling."
            )
            slot = None
        else:
            slot = shape(compiled, alias, mode, args.transfer, args.next_task)
        p = dict(
            alias=alias,
            mode=mode,
            slot=slot,
            transfer=args.transfer,
            next_task=args.next_task,
            identity=proof["identity"],
            configuration=compiled["digest"],
            authority=authority(settings),
            task_scope="scoped-review",
            task_ceiling="workspace-write without network, Git or account grants",
        )
        with store.connect(dep.directory, dep.id) as db, store.transaction(db):
            check(
                not db.execute(
                    "SELECT 1 FROM lineages WHERE alias=? AND retired=0", (alias,)
                ).fetchone(),
                "Family approval is only available before first launch.",
            )
            p["history"] = history(db, alias)
            if not args.dry_run:
                store.event(db, "family-policy", None, None, p)
        return {
            "dry_run": args.dry_run,
            "family": p,
            "message": f"{alias} family {mode}, tasks may inherit workspace-write without network, transfer {args.transfer}, next task {args.next_task}",
        }


def validate(p, repo, files, alias, spec):
    from . import config, named

    compiled = config.compile_portable(files, project=repo.worktree)[0]
    check(
        (
            p["authority"] == authority(files)
            if "authority" in p
            else p["configuration"] == compiled["digest"]
        )
        and named._identity(repo, compiled, alias, accept=True) == p["identity"]
        and p["slot"] == shape(compiled, alias, p["mode"], p["transfer"], p["next_task"])
        and compiled["roots"][alias]["slots"] == spec["slots"],
        "Family or target changed. Review the private family approval again.",
    )
    spec["family"] = p
    spec["sibling_wait_transfer"] = p["transfer"]


def profile(spec):
    p = spec["family"]
    return "harness_task_" + store.fingerprint(store.encoded(p))[:32]


def records(db, lineage, epoch):
    latest = {}
    for r in db.execute(
        "SELECT detail FROM events WHERE lineage=? AND epoch=? AND kind='family-task' ORDER BY seq",
        (lineage, epoch),
    ):
        d = json.loads(r[0])
        latest[d["intent"]] = d
    return latest


def view(db, lineage, epoch):
    row = db.execute(
        "SELECT s.spec FROM launch_intents i JOIN launch_specs s ON s.intent=i.id WHERE i.lineage=? AND i.epoch=?",
        (lineage, epoch),
    ).fetchone()
    spec = json.loads(row[0]) if row else {}
    policy = spec.get("family")
    if not policy:
        return None
    tasks = list(records(db, lineage, epoch).values())
    current = db.execute(
        "SELECT original_child,owner,job,clock,deadline,expires,phase,checked,pushed,disposition,transfer_target,inspection FROM waits WHERE lineage=? AND epoch=? ORDER BY rowid DESC LIMIT 1",
        (lineage, epoch),
    ).fetchone()
    ready = db.execute(
        "SELECT detail FROM events WHERE lineage=? AND epoch=? AND kind='managed-family-progress' ORDER BY seq DESC LIMIT 1",
        (lineage, epoch),
    ).fetchone()
    fixed = json.loads(ready[0]).get("children", []) if ready else []
    spent = reservations(db, lineage, epoch, policy["slot"])
    available = spec["slots"][policy["slot"]]["count"] - max(len(tasks), len(spent))
    if any(t["state"] == "spawn-unknown" for t in spent):
        available = 0
    replacement = bool(
        policy["next_task"]
        and len(spent) == 1
        and len(tasks) == 1
        and tasks[0]["phase"] == "archived"
    )
    action = "Review the task slots with the original parent."
    if any(t["phase"].endswith("unknown") for t in tasks):
        action = "Reconcile the original native intent. Do not repeat the action."
    elif replacement:
        action = "One replacement permitted. Native release unverified."
    elif current and current["phase"] != "closed":
        action = "Inspect the original WAIT and handle before another assignment."
    summary = f"{policy['mode']} · {max(0, available)} free · " + (
        "conditional sibling" if policy["transfer"] else "reviewer only"
    )
    for child in fixed:
        summary += f" · {child['slot']} {child['permission_profile']}"
    for task in tasks:
        summary += f" · {task['phase']} {task.get('grant', 'pending')}"
    if any(t["phase"] == "archive-denied" for t in tasks):
        action = "Archive refused. Do not repeat it. Reconcile at the original parent."
    if current:
        role = "reviewer" if current["owner"] == current["original_child"] else "communicator"
        summary += f" WAIT {role} {current['phase']} {current['disposition'] or ''}"
    prior = [
        dict(r)
        for r in db.execute(
            "SELECT id,epoch,parent,slot,ordinal,state,child,receipt FROM child_slots WHERE lineage=? AND epoch<? ORDER BY rowid",
            (lineage, epoch),
        )
    ]
    for slot in prior:
        record = records(db, lineage, slot["epoch"]).get(slot["id"])
        if record:
            slot["disposition"] = record["phase"]
    return dict(
        mode=policy["mode"],
        expected=spec["slots"],
        observed=fixed,
        tasks=tasks,
        prior=prior,
        spent=spent,
        free=max(0, available),
        replacement=replacement,
        transfer=policy["transfer"],
        wait=dict(current) if current else None,
        next_action=action,
        summary=summary + " · " + action,
    )


def reservations(db, lineage, epoch, slot):
    """Real reservations retain the original parent, including failed or closed attempts."""
    return [
        dict(r)
        for r in db.execute(
            """SELECT id,parent,epoch,ordinal,state,child,receipt FROM child_slots
           WHERE lineage=? AND epoch<=? AND slot=? AND state!='inherited' ORDER BY rowid""",
            (lineage, epoch, slot),
        )
    ]


def carry(db, root, spec, successor):
    """Fence occupied ordinals for older clients, without creating a native child.

    Earlier writers exclude every non-closed ordinal. Their refresh preflight
    also holds unrecognized reservations. Never copy READY or archive evidence.
    """
    if not (policy := spec.get("family")):
        return
    slot = policy["slot"]
    items = reservations(db, root.lineage, root.epoch, slot)
    if len({item["ordinal"] for item in items}) != len(items):
        raise store.UnresolvedEffect("Reconcile duplicate historical slot assignments.")
    for item in items:
        if item["state"] not in {"ready", "archived", "closed"}:
            raise store.UnresolvedEffect("Reconcile the original task reservation.")
        # A replacement belongs only to the parent that confirmed archival.
        if item["ordinal"] >= spec["slots"][slot]["count"]:
            continue
        token = store.new_id()
        db.execute(
            """INSERT INTO child_slots VALUES(?,?,?,?,?,?,'inherited',NULL,NULL)""",
            (token, root.lineage, root.epoch + 1, successor, slot, item["ordinal"]),
        )
        store.event(
            db,
            "capacity-carried",
            root.lineage,
            root.epoch + 1,
            dict(reservation=token, original=item["id"], owner=item["parent"], epoch=item["epoch"]),
        )


def parked(db, root):
    tasks = records(db, root.lineage, root.epoch).values()
    if any(t["phase"] not in {"parked", "archived", "closed"} for t in tasks):
        raise store.UnresolvedEffect(
            "Complete and safely park task children or reconcile unknown native actions first."
        )
    return {t["child"] for t in tasks if t["phase"] == "parked"}
