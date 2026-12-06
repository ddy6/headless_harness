import json

import pytest

from harness import graph, graph_cli


def node(name, seat, kind="work", **options):
    return {"id": name, "kind": kind, "task": "Scoped work", "seat": seat, **options}


def linked(tmp_path):
    groups = []
    for name, seat, nodes in [
        ("framing", "coordinator", [node("frame", "coordinator")]),
        ("build", "builder", [node("implement", "builder")]),
        (
            "review",
            "reviewer",
            [node("check", "reviewer", "review", on_changes={"target": "implement", "limit": 1})],
        ),
        ("closing", "coordinator", [node("finish", "coordinator")]),
    ]:
        path = tmp_path / (name + ".json")
        path.write_text(json.dumps({"id": name, "seat": seat, "nodes": nodes}))
        path.chmod(0o600)
        groups.append({"id": name, "execution_file": path.name})
    plan = {
        "schema": 1,
        "enrollment": {"mode": "auto", "coordinator": "coordinator"},
        "slices": groups,
    }
    return graph_cli.link_executions(plan, tmp_path / "orchestration.json")


def test_enrollment_matrix_and_pins(tmp_path):
    plan = linked(tmp_path)
    directory = tmp_path / "state"
    directory.mkdir(mode=0o700)
    assert graph.enrollment(directory, "builder")["mode"] == "off"
    with pytest.raises(graph.GraphConflict):
        graph.enrollment(directory, "builder", "participant")
    legacy = {"schema": 1, "slices": [{"id": "work", "nodes": [node("build", "builder")]}]}
    revision = graph.apply(directory, legacy, expected_revision=None)["revision"]
    assert graph.enrollment(directory, "builder")["mode"] == "off"
    assert graph.enrollment(directory, "builder", "participant")["mode"] == "participant"
    revision = graph.apply(directory, plan, expected_revision=revision)["revision"]
    assert graph.enrollment(directory, "unused")["mode"] == "off"
    for alias, mode in [("builder", "participant"), ("coordinator", "coordinator")]:
        assert graph.enrollment(directory, alias) == {
            "requested": "auto",
            "mode": mode,
            "coordinator": "coordinator",
            "revision": revision,
        }
        assert graph.enrollment(directory, alias, "off")["mode"] == "off"
    with pytest.raises(graph.GraphConflict):
        graph.enrollment(directory, "builder", "coordinator")
    plan["slices"][1]["nodes"][0]["task"] = "Edited without a new revision"
    with pytest.raises(graph.GraphError, match="revision"):
        graph.validate(plan)


def test_six_occurrences_with_managed_generation_and_coordinator_rebind(tmp_path):
    directory = tmp_path / "state"
    directory.mkdir(mode=0o700)
    applied = graph.apply(directory, linked(tmp_path), expected_revision=None)
    revision = applied["revision"]
    previous = None
    tokens = set()
    for index, (seat, outcome) in enumerate(
        [
            ("coordinator", "done"),
            ("builder", "done"),
            ("reviewer", "changes"),
            ("builder", "done"),
            ("reviewer", "approve"),
            ("coordinator", "done"),
        ]
    ):
        pin = graph.enrollment(directory, seat)
        owner = {"lineage": seat + "-lineage", "epoch": 1}
        if index == 5:
            new = {"lineage": "replacement", "epoch": 1}
            with pytest.raises(graph.GraphConflict, match="rebind"):
                graph.reserve(directory, seat=seat, **new, boundary="other", enrollment_pin=pin)
            graph.rebind_coordinator(
                directory, seat=seat, previous={"seat": seat, **owner}, replacement=new
            )
            owner = new
        claim = graph.reserve(
            directory, seat=seat, **owner, boundary=f"b{index}", enrollment_pin=pin
        )
        assert claim["execution"]["seat"] == seat
        if previous:
            assert (
                claim["handoff"]["occurrence"] == previous
                and claim["handoff"]["revision"] == revision
            )
        previous = claim["occurrence"]
        token = claim["token"]
        assert token not in tokens
        tokens.add(token)
        turn = f"native-{index}"
        graph.delivery(directory, token=token, disposition="delivered", native_turn=turn)
        with pytest.raises(graph.GraphConflict):
            graph.complete(
                directory,
                token=token,
                seat="other",
                **owner,
                native_turn=turn,
                outcome=outcome,
                evidence="wrong",
            )
        graph.complete(
            directory,
            token=token,
            seat=seat,
            **owner,
            native_turn=turn,
            outcome=outcome,
            evidence=f"result {index}",
        )
        assert (
            graph.reserve(directory, seat=seat, **owner, boundary="overlap", enrollment_pin=pin)
            is None
        )
        graph.end_turn(directory, token=token, **owner, native_turn=turn, status="completed")
    assert len(tokens) == 6 and graph.cursor(directory)["complete"]


def test_refuse_stale_coordinator_mode_and_active_edge_edit(tmp_path):
    plan = {
        "schema": 1,
        "enrollment": {"mode": "auto", "coordinator": "engine"},
        "slices": [
            {
                "id": "run",
                "nodes": [
                    node("frame", "engine", on_repeat={"target": "frame", "limit": 1}),
                    node("finish", "alternative"),
                ],
            }
        ],
    }
    directory = tmp_path / "state"
    directory.mkdir(mode=0o700)
    rev = graph.apply(directory, plan, expected_revision=None)["revision"]
    old = graph.enrollment(directory, "engine")
    plan["enrollment"]["coordinator"] = "alternative"
    rev = graph.apply(directory, plan, expected_revision=rev)["revision"]
    with pytest.raises(graph.GraphConflict, match="saved generation"):
        graph.reserve(
            directory, seat="engine", lineage="engine-1", epoch=1, boundary="b1", enrollment_pin=old
        )
    claim = graph.reserve(
        directory,
        seat="engine",
        lineage="engine-1",
        epoch=1,
        boundary="b1",
        enrollment_pin=graph.enrollment(directory, "engine"),
    )
    plan["slices"][0]["nodes"][0]["on_repeat"]["limit"] = 2
    with pytest.raises(graph.GraphConflict, match="active loop"):
        graph.apply(directory, plan, expected_revision=rev)
    assert graph.cursor(directory)["current"]["token"] == claim["token"]
