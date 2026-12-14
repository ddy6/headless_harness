import pytest
from test_family import set_policy
from test_lifecycle import evidence, park

from harness import continuity, family, lifecycle, mail, slots, store


def reserve(db, root, spec, handoff):
    return lifecycle.prepare_successor(
        db, root, handoff, spec=spec, config_digest="next", worktree="."
    )


def replace(db, root, spec, handoff, *, policy=None):
    owner = store.new_id()
    reservation = reserve(db, root, spec, handoff)
    children = [
        dict(
            parent=owner,
            child=store.new_id(),
            slot="reviewer",
            ordinal=0,
            duties=["peer-mail", "frozen-review", "wait-owner"],
            **{k: spec["slots"]["reviewer"][k] for k in ["role", "model", "effort"]},
        )
    ]
    lifecycle.activate(
        db,
        root,
        reservation,
        proof=evidence(db, root, "released", reservation["intent"]),
        parent=owner,
        endpoint="new",
        policy=policy or {"fixture": True},
        children=children,
        controller_proofs={},
        adoption=dict(
            intent=reservation["intent"],
            parent=owner,
            top_level=True,
            config_digest="next",
            role_revision=spec["role_revision"],
            worktree=".",
        ),
    )
    return mail.Root(root.lineage, root.epoch + 1, owner)


def spend(db, root):
    packet = slots.request(db, root, "specialist")
    task = {**packet, "child": store.new_id(), "phase": "parked"}
    slots.adopt(db, root, packet["intent"], task, receipt=store.new_id())
    store.event(db, "family-task", root.lineage, root.epoch, task)
    return task


@pytest.mark.parametrize("mode", ["optional", "exceptional"])
def test_consumption_and_owners_survive_generations(active, mode):
    db, _, root, _ = active
    spec = set_policy(db, root, mode)
    task = spend(db, root)
    first = park(db, root)
    updated = {**spec, "model": "gpt-6.3-astra", "effort": "high", "service_tier": "priority"}
    second = replace(db, root, updated, first)
    assert family.view(db, root.lineage, 2)["free"] == int(mode == "optional")
    if mode == "optional":
        assert spend(db, second)["ordinal"] == 1
    third = replace(db, second, updated, park(db, second))
    with pytest.raises(store.StateConflict):
        slots.request(db, third, "specialist")
    with pytest.raises(store.StateConflict):
        slots.request(db, root, "specialist")
    view = continuity.report(db, root.lineage)[0]
    assert [r["epoch"] for r in view["generations"]] == [1, 2, 3]
    assert view["links"][0]["handoff"] == first
    assert view["capacity"][0]["child"] == task["child"]
    assert view["capacity"][0]["parent"] == root.thread
    assert [c["ordinal"] for c in view["capacity"] if c["epoch"] == 3] == list(
        range(spec["slots"]["specialist"]["count"])
    )


@pytest.mark.parametrize(
    "bad", ["policy", "effect", "family", "role", "child", "capacity", "unknown"]
)
def test_reject_drift(active, bad):
    db, _, root, _ = active
    spec = set_policy(db, root, "optional")
    if bad == "unknown":
        store.reserve_effect(db, "attempt", root.lineage, 1, "test", {})
    first = park(db, root)
    if bad == "family":
        spec.pop("family")
    if bad == "role":
        spec["role"] = "other"
    if bad == "capacity":
        spec["native_slot_cap"] = 10
    if bad == "child":
        spec["slots"]["reviewer"]["model"] = "other"
    if bad == "effect":
        db.execute(
            "INSERT INTO effects VALUES('late',?,1,'test','hash','confirmed',NULL)", (root.lineage,)
        )
    with pytest.raises((store.StateConflict, store.UnresolvedEffect)):
        replace(db, root, spec, first, policy={"fixture": bad != "policy"})
    assert lifecycle.generation(db, root, "parked")


def test_spent_and_unknown_remain_visible(active):
    db, _, root, _ = active
    store.reserve_effect(db, "attempt", root.lineage, 1, "test", {})
    slot = slots.request(db, root, "specialist")
    with pytest.raises(store.UnresolvedEffect):
        park(db, root)
    row = continuity.report(db, root.lineage)[0]
    assert row["effects"][0]["status"] == "unknown"
    assert row["capacity"][0]["id"] == slot["intent"]


def test_unresolved_effect_blocks_new_family_assignment(active):
    db, _, root, _ = active
    set_policy(db, root, "optional")
    store.reserve_effect(db, "spent", root.lineage, root.epoch, "fixture", {})
    with pytest.raises(store.StateConflict):
        slots.request(db, root, "specialist")
    assert not family.reservations(db, root.lineage, root.epoch, "specialist")
