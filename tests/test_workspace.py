"""Use only disposable checkouts. Exercise the same envelopes as the reader."""

import json
import subprocess
from itertools import count

import pytest

from harness import control_stdio, workspace


@pytest.fixture
def checkout(tmp_path, monkeypatch, trust_checkout):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    root = tmp_path / "orchard & meadow"
    subprocess.run(["git", "init", "-q", root], check=True)
    (root / "notes").write_text("staged")
    subprocess.run(["git", "-C", root, "add", "notes"], check=True)
    (root / "notes").write_text("local")
    return root


def client(root):
    connection = control_stdio.Session(host_problem="offline")
    ids = count()

    def call(op="inspect", *, denied=False, **fields):
        request = dict(
            schema=1, id=str(next(ids)), op="hello" if op == "hello" else f"workspace-{op}"
        )
        if op != "hello":
            request["path"] = str(root)
        reply = connection.handle({**request, **fields})
        assert str(root) not in json.dumps(reply)
        assert reply["ok"] != denied, reply
        return reply["error" if denied else "result"]

    call("hello")
    return call


def prepare(call, action="initialize", value="small-team", **kwargs):
    return call("preview", identity=call()["identity"], action=action, value=value, **kwargs)


def target(view):
    return {k: view[k] for k in ("identity", "ticket")}


def test_setup_round_trip(checkout, trust_checkout):
    call = client(checkout)
    assert not call()["trusted"]
    trust_checkout(checkout)
    plan = prepare(call)
    assert plan["trusted"] and plan["assets"] and plan["roles"]
    assert not (checkout / ".harness").exists()
    assert not (checkout.parent / "state").exists()
    client(checkout)("apply", denied=True, **target(plan))
    receipt = call("apply", **target(plan))
    assert receipt["state"] == "applied"
    call("apply", denied=True, **target(plan))
    assert client(checkout)("receipt", **target(plan)) == receipt
    assert call()["initialized"]
    assert (checkout / "notes").read_text() == "local"
    assert subprocess.check_output(["git", "-C", checkout, "show", ":notes"]) == b"staged"
    prepare(call, denied=True)
    for number in (1, 2):
        save = prepare(call, "save", "Meadow")
        assert save["reference"] == f"Meadow@{number}"
        assert call("apply", **target(save))["state"] == "applied"
        assert save["reference"] in call()["templates"]
    assert call("receipt", **target(plan)) == receipt
    other = checkout.parent / "second"
    subprocess.run(["git", "init", "-q", other], check=True)
    next_call = client(other)
    new = prepare(next_call, value="Meadow@2")
    assert new["roles"] == plan["roles"]
    assert next_call("apply", **target(new))["state"] == "applied"
    assert next_call()["identity"] != call()["identity"]


@pytest.mark.parametrize(
    "issue", ["cancel", "expired", "changed", "trust", "wrong", "concurrent", "edit"]
)
def test_stale_setup(checkout, monkeypatch, issue, trust_checkout):
    call = client(checkout)
    plan = prepare(call)
    if issue == "cancel":
        call()
    if issue == "expired":
        monkeypatch.setattr(workspace.time, "monotonic", lambda: 1e15)
    if issue == "changed":
        subprocess.run(
            [
                "git",
                "-C",
                checkout,
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "-qm",
                "fixture",
            ],
            check=True,
        )
    if issue == "trust":
        trust_checkout(checkout)
    if issue == "wrong":
        call("apply", identity="other", ticket=plan["ticket"], denied=True)
    if issue == "concurrent":
        other = client(checkout)
        other("apply", **target(prepare(other)))
    if issue == "edit":
        (checkout / ".harness").mkdir()
        (checkout / ".harness/team.toml").write_text("private fixture text")
    failure = call("apply", **target(plan), denied=True)
    if issue in ("expired", "changed", "trust", "concurrent", "edit"):
        assert failure.get("intent") == "not_started" and target(failure) == target(plan)
    else:
        assert "intent" not in failure
    assert "private fixture" not in str(failure)
    assert call()["initialized"] == (issue == "concurrent")


def test_interrupted_setup_remains_pending(checkout, monkeypatch):
    calls = []

    def lose(*args):
        calls.append(True)
        raise OSError("private fixture")

    monkeypatch.setattr(workspace, "_execute", lose)
    call = client(checkout)
    plan = prepare(call)
    assert call("apply", **target(plan), denied=True)["category"] == "unresolved"
    new = client(checkout)
    result = new("receipt", **target(plan))
    assert result == new()["latest"] and result["state"] == "pending"
    new("receipt", identity=plan["identity"], ticket="other", denied=True)
    prepare(new, denied=True)
    new("apply", **target(plan), denied=True)
    assert calls == [True]


def test_denied_paths_and_fields(checkout, monkeypatch):
    call = client(checkout)
    for path in ("relative", checkout / "notes", checkout / ".git", checkout.parent / "missing"):
        client(path)(denied=True)
    call(extra=True, denied=True)
    prepare(call, "shell", "ignored", denied=True)
    prepare(call, "save", "../invalid", denied=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(checkout / "private"))
    call(denied=True)
    assert not (checkout / "private").exists()


def test_locked_and_nonportable_are_safe(checkout):
    call = client(checkout)
    plan = prepare(call)
    _, _, receipt = workspace._target(checkout)
    workspace.discovery._make_private_directory(receipt.parent.parent)
    workspace.discovery._make_private_directory(receipt.parent)
    with workspace.install.locked_directory(receipt.parent):
        error = call("apply", **target(plan), denied=True)
        assert "locked" in error["message"] and error["intent"] == "not_started"
    assert not receipt.exists()
    assert not (checkout / ".harness").exists()
    call("apply", **target(prepare(call)))
    prepare(call, "save", "../wrong", denied=True)
    prepare(call, "save", "name with spaces", denied=True)
    assert call()["templates"] == list(workspace.config.PRESETS)


def test_save_race_and_edited_source(checkout):
    call = client(checkout)
    call("apply", **target(prepare(call)))
    rival = client(checkout)
    old = prepare(call, "save", "family")
    new = prepare(rival, "save", "family")
    rival("apply", **target(new))
    refusal = call("apply", **target(old), denied=True)
    assert refusal["intent"] == "not_started" and target(refusal) == target(old)
    assert "intent" not in call("receipt", **target(old), denied=True)
    plan = prepare(call, "save", "family")
    config = checkout / ".harness" / "team.toml"
    config.write_text(config.read_text() + "\n# local change\n")
    call("apply", **target(plan), denied=True)
    assert "family@1" in call()["templates"]
    assert "family@2" not in call()["templates"]


def test_lock_rechecked_before_first_file(checkout):
    with pytest.raises(workspace.install.InstallConflict):
        workspace.install.install(checkout, "small-team", review=("unexpected", []))
    assert not list((checkout / ".harness").iterdir())


def test_bounded_revisions_and_old_cli_entries(checkout):
    call = client(checkout)
    call("apply", **target(prepare(call)))
    repo, _, _ = workspace._target(checkout)
    files, _ = workspace.dashboard_config._current(repo)
    name = "A" * 126
    long_name = name + "B"
    assert prepare(call, "save", long_name, denied=True)["category"] == "validation"
    for revision in range(1, 10):
        plan = prepare(call, "save", name)
        assert plan["reference"] == f"{name}@{revision}"
        call("apply", **target(plan))
    assert prepare(call, "save", name, denied=True)["category"] == "validation"
    assert name + "@9" in call()["templates"]
    for full in (name, long_name):
        ref = workspace.library.save_template(repo, files, full)
        assert len(ref) == 129 and ref in workspace.library.saved_references(repo)["templates"]
    second = checkout.parent / "other"
    subprocess.run(["git", "init", "-q", second], check=True)
    other = client(second)
    for inspect in (call, other):
        snap = inspect()
        assert snap["templates_limited"] and snap["templates"] == list(workspace.config.PRESETS)
    plan = prepare(other, value=name + "@9")
    assert other("apply", **target(plan))["state"] == "applied"


def test_capacity_rechecked_and_overflow_disclosed(checkout):
    call = client(checkout)
    call("apply", **target(prepare(call)))
    repo, _, _ = workspace._target(checkout)
    for i in range(255):
        directory = workspace.library._location(repo, "templates", f"T{i:0125}", create=True)
        (directory / "1.json").touch(mode=0o600)
    last = prepare(call, "save", "Last")
    assert call("apply", **target(last))["state"] == "applied"
    snap = call()
    assert snap["templates_full"] and not snap["templates_limited"]
    assert "Last@1" in snap["templates"] and len(snap["templates"]) == 259
    assert len(json.dumps(snap)) < control_stdio.MAX_LINE - 256
    assert prepare(call, "save", "Extra", denied=True)["category"] == "conflict"
    files, _ = workspace.dashboard_config._current(repo)
    workspace.library.save_template(repo, files, "Extra")
    assert call()["templates_limited"] and len(call()["templates"]) <= 259
    assert len(workspace.library.saved_references(repo)["templates"]) == 257
    assert prepare(call, "save", "Last")["reference"] == "Last@2"


def test_competing_checkout_at_capacity(checkout, monkeypatch):
    call = client(checkout)
    call("apply", **target(prepare(call)))
    plan = prepare(call, "save", "Final")
    previous = workspace._latest
    _, identity, path = workspace._target(checkout)
    receipt = previous(path, identity)
    monkeypatch.setattr(workspace, "_choices", lambda repo: ([], False, True))
    assert call("apply", **target(plan), denied=True)["intent"] == "not_started"
    assert previous(path, identity) == receipt


def test_failed_marker_is_never_a_definitive_refusal(checkout, monkeypatch):
    call = client(checkout)
    plan = prepare(call)

    def fail(*args):
        raise OSError("write failed")

    monkeypatch.setattr(workspace, "_record", fail)
    error = call("apply", **target(plan), denied=True)
    assert error["category"] == "unresolved" and "intent" not in error
    for operation in ("receipt", "apply"):
        assert "intent" not in call(operation, **target(plan), denied=True)


def test_lost_apply_pipe_recovers_exact_ticket(checkout):
    import io
    import os

    connection = control_stdio.Session(host_problem="offline")

    def send(op, **fields):
        request = dict(schema=1, id=op, op="workspace-" + op, path=str(checkout), **fields)
        return connection.handle(request)["result"]

    connection.handle(dict(schema=1, id="0", op="hello"))
    plan = send(
        "preview", identity=send("inspect")["identity"], action="initialize", value="small-team"
    )
    envelope = dict(schema=1, id="write", op="workspace-apply", path=str(checkout), **target(plan))
    reader, writer = os.pipe()
    os.close(reader)
    with os.fdopen(writer, "wb", buffering=0) as stream:
        control_stdio._stream(
            io.BytesIO((json.dumps(envelope) + "\n").encode()), stream, connection
        )
    other = client(checkout)
    result = other("receipt", **target(plan))
    assert result["state"] == "applied" and result == other()["latest"]
    assert "intent" not in other("apply", denied=True, **target(plan))
