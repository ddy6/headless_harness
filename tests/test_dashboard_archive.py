import re
from html import unescape

from test_dashboard_config import Browser, browser
from test_maintenance import prepare_team, retire

from harness import archive, lifecycle, mail, store, teams


def visibility_form(page, lineage):
    for target, body in re.findall(
        r'<form method="post" action="([^"]+)">(.*?)</form>', page, re.S
    ):
        fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', body))
        if fields.get("lineage") == lineage:
            return unescape(target), fields
    raise AssertionError(f"Missing visibility form for {lineage}")


def ticket(page):
    return re.search(r'name="ticket" value="([^"]+)"', page)[1]


def test_two_clients_confirm_exact_retired_fork_and_reverse_it(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    project, dep, _, first = prepare_team(tmp_path)
    with store.connect(dep.directory, dep.id) as db:
        retire(db, first)

        def bind(parent, spec):
            seat = store.reserve_launch(
                db,
                "review",
                expected_epoch=0,
                config_digest="fixture",
                role_revision="fixture",
                worktree=str(project),
                spec=spec,
            )
            store.launch_attempt(db, seat)
            store.commit_binding(
                db, seat, parent=parent, endpoint="fixture", policy={"fixture": True}, children=[]
            )
            return mail.Root(seat["lineage"], seat["epoch"], parent)

        fork = bind("retired-fork", {"fork": {"source": "private-fork-source"}})
        retire(db, fork)
        current = bind("current-review", {})
        before = lifecycle.history(db, "review")

    baseline = teams.inventory()["teams"][0]["counts"]
    assert (baseline["configured"], baseline["roots"], baseline["forks"], baseline["retired"]) == (
        2,
        2,
        0,
        2,
    )
    with browser() as client:
        second = Browser(client.url)
        page = client.request("")
        assert 'href="archived"' in page and first.lineage in page
        assert "review (fork)" in page and "private-fork-source" not in page
        target, fields = visibility_form(page, fork.lineage)
        confirm = target.removesuffix("preview")
        proposed = client.request(target, fields)
        for value in (dep.id, fork.lineage, "review", "epoch", "visible"):
            assert value.lower() in proposed.lower()
        other_target, other_fields = visibility_form(second.request(""), fork.lineage)
        competing = ticket(second.request(other_target, other_fields))
        original = ticket(proposed)
        receipt = client.confirm(confirm, original)
        assert "2 retired total · 1 archived" in receipt
        client.confirm(confirm, original)  # Retry after a lost HTTP response.
        second.confirm(confirm, competing, expected=409)
        second.request(other_target, other_fields, expected=409)  # Stale inventory.
        visible, archived = client.request(""), client.request("archived")
        assert fork.lineage not in visible and first.lineage in visible
        assert fork.lineage in archived and first.lineage not in archived
        assert all("2 retired total · 1 archived" in page for page in (visible, archived))
        for view in (False, True):
            team = teams.snapshot(archived=view)[0]["teams"][0]
            assert team["counts"] == {**baseline, "archived": 1}
        path, reversal = visibility_form(archived, fork.lineage)
        assert reversal["op"] == "unarchive" and reversal["revision"] != fields["revision"]
        restoring = ticket(second.request(path, reversal))
        second.confirm(confirm, restoring)
        # Replaying the first ticket after reversal must not archive again.
        replay = client.confirm(confirm, original)
        assert "Visible in Teams" in replay and "2 retired total · 0 archived" in replay
        second.confirm(confirm, competing, expected=409)
        assert fork.lineage in client.request("") and fork.lineage not in client.request("archived")
        assert teams.inventory()["teams"][0]["counts"] == baseline
    with store.connect(dep.directory, dep.id, readonly=True) as db:
        after = lifecycle.history(db, "review")
        assert after[:-2] == before
        assert [(e["lineage"], e["kind"]) for e in after[-2:]] == [
            (fork.lineage, "root-archived"),
            (fork.lineage, "root-unarchived"),
        ]
        assert lifecycle.generation(db, current, "active")


def test_archived_history_without_manifest_and_read_only_dashboard(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    project, dep, _, retired = prepare_team(tmp_path)
    with store.connect(dep.directory, dep.id) as db:
        retire(db, retired)
        archive.set_archived(db, retired.lineage, archived=True)
    (project / ".harness/team.toml").unlink()
    with browser(controls=False) as passive:
        archived = passive.request("archived")
        assert retired.lineage in archived and "<form" not in archived
        assert retired.lineage not in passive.request("")
    with browser() as client:
        path, fields = visibility_form(client.request("archived"), retired.lineage)
        approved = ticket(client.request(path, fields))
        client.confirm(path.removesuffix("preview"), approved)
        assert retired.lineage in client.request("")
    with store.connect(dep.directory, dep.id) as db:
        db.execute("DELETE FROM retirements WHERE lineage=?", (retired.lineage,))
    with browser() as client:
        page = client.request("")
        assert retired.lineage in page and "matching released writer receipt" in page
        assert 'name="op" value="archive"' not in page
