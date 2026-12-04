import json
import subprocess

import pytest

from harness import dispatch, mail, store
from harness.cli import main
from harness.config import compile_config, preset_files


@pytest.fixture
def active(tmp_path):
    store.initialize(tmp_path, "team")
    spec = compile_config(preset_files("small-team"))
    with store.connect(tmp_path, "team") as db:
        roots = {}
        for alias in ("engine", "review"):
            resolved = spec["roots"][alias]
            seat = store.reserve_launch(
                db,
                alias,
                expected_epoch=0,
                config_digest="test",
                role_revision=resolved["role_revision"],
                worktree=".",
                spec=resolved,
            )
            children = [
                dict(
                    child=f"{alias}-{name}",
                    parent=alias,
                    slot=name,
                    ordinal=0,
                    **{k: slot[k] for k in ("role", "model", "effort")},
                )
                for name, slot in resolved["slots"].items()
                if slot["activation"] == "startup"
            ]
            store.launch_attempt(db, seat)
            store.commit_binding(
                db,
                seat,
                parent=alias,
                endpoint="fixture",
                policy={"fixture": True},
                children=children,
            )
            roots[alias] = mail.Root(seat["lineage"], seat["epoch"], alias)
        mail.approve_roles(db, spec["routes"]["by_role"])
        yield db, tmp_path, roots["engine"], roots["review"]


def test_cold_boundary_no_observations_then_one_eight_item_batch(active):
    db, directory, engine, review = active

    def uncalled():
        pytest.fail("The empty or short turn invoked a child observer")

    assert mail.boundary(db, review, 400, observe=uncalled).status == "not-due"
    for i in range(9):
        mail.publish(db, directory, engine, to="review", kind="work", body={"i": i}, now=20)
    assert mail.boundary(db, review, 10, now=40, observe=uncalled).status == "not-due"
    ready = tuple(
        dispatch.ChildBinding(
            f"review-{slot}",
            review.thread,
            1,
            slot,
            role,
            frozenset({"peer-mail"}),
            dispatch.ChildState.READY,
        )
        for slot, role in (("reviewer", "luna"), ("relay", "communicator"))
    )
    result = mail.boundary(
        db, review, 10, now=320, observe=lambda: ready, wait_owner=lambda db, r: "review-reviewer"
    )
    assert len(result.claims) == 8
    assert {c["owner"] for c in result.claims} == {"review-relay"}
    assert len([r for r in mail.inbox(db) if r["status"] == "pending"]) == 1
    c = result.claims[0]
    assert mail.read_claim(db, directory, review, "review-relay", c["claim"]) == {"i": 0}
    with pytest.raises(store.StateConflict):
        mail.read_claim(db, directory, review, "review-reviewer", c["claim"])


def test_wait_start_between_selection_and_claim(active):
    db, directory, engine, review = active
    mail.publish(db, directory, review, to="engine", kind="work", body={})
    child = dispatch.ChildBinding(
        "engine-reviewer",
        engine.thread,
        1,
        "reviewer",
        "luna",
        frozenset({"peer-mail"}),
        dispatch.ChildState.READY,
    )
    owners = iter((None, child.child_id))
    result = mail.boundary(
        db, engine, 150, observe=lambda: (child,), wait_owner=lambda db, r: next(owners)
    )
    assert result.status == "no-claim"
    assert not db.execute("SELECT * FROM claims").fetchall()


def test_claim_blocks_unresolved_effect_and_cannot_attach_another_effect(active):
    db, directory, engine, review = active
    row = mail.publish(db, directory, engine, to="review", kind="work", body={})
    token = mail.claim(db, review, row["id"])["claim"]
    assert mail.reserve_claim_effect(db, review, review.thread, token, "one", "work", {})
    with pytest.raises(store.UnresolvedEffect):
        mail.reserve_claim_effect(db, review, review.thread, token, "two", "work", {})
    with pytest.raises(store.UnresolvedEffect):
        mail.acknowledge(db, review, review.thread, token)
    with pytest.raises(store.StateConflict):
        mail.acknowledge(db, review, review.thread, token, effect="two")
    store.record_effect(db, "one", review.lineage, 1, "confirmed", {"ok": True})
    assert mail.acknowledge(db, review, review.thread, token)
    assert db.execute("SELECT effect FROM claims").fetchone()[0] == "one"


def test_operator_inspection_and_migration_with_edit(tmp_path, monkeypatch, capsys):
    project = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", project], check=True)
    monkeypatch.chdir(project)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private"))
    assert main(["init", "--json"]) == 0
    capsys.readouterr()
    for args, key in ((["peers"], "peers"), (["inbox", "list"], "messages")):
        assert main([*args, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)[key] == []
    for args in (
        ["mail", "send", "--file", "missing", "--kind", "review", "--to", "peer"],
        ["inbox", "claim", "m"],
        ["inbox", "ack", "c"],
    ):
        assert main([*args, "--json"]) == 4
        assert json.loads(capsys.readouterr().out)["category"] == "unavailable"
    manifest = project / ".harness/team.toml"
    manifest.write_text(manifest.read_text() + "# user edit\n")
    assert main(["doctor", "--migrate"]) == 0
    assert manifest.read_text().endswith("# user edit\n")


def test_runtime_cli_with_injected_fixture_binding(active, tmp_path, monkeypatch, capsys):
    from harness import cli
    from harness.discovery import Deployment

    db, directory, engine, review = active
    project = tmp_path / "worktree"
    subprocess.run(["git", "init", "-q", project], check=True)
    monkeypatch.chdir(project)
    monkeypatch.setattr(cli, "deployment_for", lambda repo: Deployment("team", directory))
    # Reuse the fixture's writer connection so the CLI and test do not compete for its lock.
    from contextlib import nullcontext

    monkeypatch.setattr(store, "connect", lambda *args, **kwargs: nullcontext(db))
    monkeypatch.setattr(cli, "require_actor", lambda: engine)
    body = project / "request.json"
    body.write_text('{"question":"fixture"}')
    assert (
        main(
            [
                "mail",
                "send",
                "--to",
                "review",
                "--kind",
                "work",
                "--file",
                str(body),
                "--id",
                "m1",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["result"]["id"] == "m1"
    monkeypatch.setattr(cli, "require_actor", lambda: review)
    assert main(["inbox", "claim", "m1", "--json"]) == 0
    claim = json.loads(capsys.readouterr().out)["result"]["claim"]
    assert main(["inbox", "ack", claim, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["result"] is True


@pytest.mark.parametrize("disposition", ["held", "declined"])
def test_explicit_dispositions_preserve_claim(active, disposition):
    db, directory, engine, review = active
    msg = mail.publish(db, directory, engine, to="review", kind="work", body={})
    token = mail.claim(db, review, msg["id"])["claim"]
    assert mail.acknowledge(db, review, review.thread, token, disposition=disposition)
    assert mail.inbox(db)[0]["status"] == disposition
    assert mail.claim(db, review, msg["id"]) is None


@pytest.mark.parametrize("disposition", ["handled", "held", "declined"])
def test_terminal_ack_replay_cannot_rewrite_disposition_or_time(active, disposition):
    db, directory, engine, review = active
    msg = mail.publish(db, directory, engine, to="review", kind="work", body={})
    token = mail.claim(db, review, msg["id"])["claim"]
    assert mail.acknowledge(db, review, review.thread, token, disposition=disposition, now=11)
    assert mail.acknowledge(db, review, review.thread, token, disposition=disposition, now=12)
    for other in {"handled", "held", "declined"} - {disposition}:
        with pytest.raises(store.StateConflict, match="terminal receipt"):
            mail.acknowledge(db, review, review.thread, token, disposition=other, now=13)
    assert db.execute("SELECT acked FROM claims WHERE id=?", (token,)).fetchone()[0] == 11


@pytest.mark.parametrize("disposition", ["held", "declined"])
def test_denied_effect_accepts_only_negative_disposition(active, disposition):
    db, directory, engine, review = active
    row = mail.publish(db, directory, engine, to="review", kind="work", body={})
    token = mail.claim(db, review, row["id"])["claim"]
    assert mail.reserve_claim_effect(db, review, review.thread, token, "one", "work", {})
    store.record_effect(db, "one", review.lineage, 1, "denied", {"reason": "fixture"})
    with pytest.raises(store.StateConflict, match="denied effect"):
        mail.acknowledge(db, review, review.thread, token)
    assert mail.acknowledge(db, review, review.thread, token, disposition=disposition)
    assert mail.inbox(db)[0]["status"] == disposition
