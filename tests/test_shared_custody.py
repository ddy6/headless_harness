"""Real disposable linked checkouts, private ledgers and synthetic account endpoints."""

import fcntl
import io
import json
import os
import time
from http.client import HTTPException, HTTPResponse
from types import SimpleNamespace

import pytest
from test_lanes import batch_fixture, decide, edit, git, link_fixture, make_fleet, produce, run

from harness import batches, integration, lanes, peer_links, store


@pytest.fixture
def team(tmp_path, monkeypatch):
    def setup(plan):
        plan["lanes"][1]["steps"] = [dict(id="local", paths=["source"])]
        plan["git"]["prepare"] = dict(
            base=git(tmp_path / "main", "rev-parse", "HEAD"),
            branch="future",
            path=str(tmp_path / "new"),
        )

    return make_fleet(tmp_path, monkeypatch, setup)


def handoff(f):
    edit(f, "oak", "start")
    (f.paths["oak"] / "source").write_text("approved\n")
    pin = run(f, "oak", "git-preview")
    kw = dict(patch=pin["patch"], evidence="tests")
    edit(f, "oak", "finish", **kw)
    with pytest.raises(ValueError):
        edit(f, "oak", "accept", **kw)
    edit(f, "oak", "accept", git=pin, **kw)
    req = edit(f, "oak", "handoff")["request"]
    run(
        f,
        "elm",
        "pass",
        id="review",
        decisions=dict(oak=dict(request=req, decision="accept", evidence="approved")),
    )
    return dict(node="local", request=req)


@pytest.fixture(params=["sha1", "sha256"])
def object_format(request, monkeypatch):
    monkeypatch.setenv("GIT_DEFAULT_HASH", request.param)
    return request.param


def _share_branch(root):
    peer = root / "extra"
    # Create a new fixture peer. Never switch an existing checkout.
    assert not peer.exists()
    git(root / "main", "worktree", "add", "--force", "-q", str(peer), "integrate")
    return peer


def test_duplicate_at_setup(tmp_path, monkeypatch, object_format):
    with pytest.raises(ValueError, match="branch is shared"):
        make_fleet(tmp_path, monkeypatch, lambda _: _share_branch(tmp_path))
    assert git(tmp_path / "main", "rev-parse", "--show-object-format") == object_format


def test_duplicate_at_acceptance(object_format, team, tmp_path):
    edit(team, "oak", "start")
    (team.paths["oak"] / "source").write_text("mine")
    pin = run(team, "oak", "git-preview")
    kw = dict(patch=pin["patch"], evidence="tests")
    edit(team, "oak", "finish", **kw)
    _share_branch(tmp_path)
    with pytest.raises(ValueError, match="branch is shared"):
        edit(team, "oak", "accept", git=pin, **kw)
    assert not team.command("status")["unresolved"]


@pytest.mark.parametrize("state", ["clean", "dirty", "detached", "other", "stale", "rebase"])
def test_branch_ownership(object_format, team, tmp_path, state):
    kw = handoff(team)
    dest = tmp_path / "integrate"
    base = git(dest, "rev-parse", "HEAD")
    peer = tmp_path / "extra"
    if state in ("detached", "rebase", "other"):
        option = ["-b", "alternate"] if state == "other" else ["--detach"]
        git(dest, "worktree", "add", "-q", *option, str(peer), base)
        if state == "rebase":
            directory = team.repo["elm"].common_dir / "worktrees/extra/rebase-merge"
            directory.mkdir()
            (directory / "head-name").write_text("refs/heads/integrate\n")
    else:
        _share_branch(tmp_path)
    if state == "dirty":
        (peer / "source").write_text("protected")
    if state == "stale":
        peer.rename(tmp_path / "moved")

    def inspect():
        if state == "stale":
            return (tmp_path / "moved/source").read_bytes()
        return (
            git(peer, "rev-parse", "HEAD"),
            git(peer, "ls-files", "--stage"),
            git(peer, "status", "--porcelain"),
            (peer / "source").read_bytes(),
        )

    before = inspect()
    if state in ("other", "detached"):
        assert run(team, "elm", "commit", **kw)["head"] != base
    else:
        with pytest.raises(ValueError):
            run(team, "elm", "commit", **kw)
        assert git(dest, "rev-parse", "HEAD") == base
        assert not git(dest, "status", "--porcelain")
    assert inspect() == before
    assert not team.command("status")["unresolved"]


@pytest.mark.parametrize("boundary", ["reserve", "apply", "commit"])
def test_branch_drift_during_write(object_format, team, tmp_path, monkeypatch, boundary):
    kw = handoff(team)
    dest = tmp_path / "integrate"
    base = git(dest, "rev-parse", "HEAD")
    original = integration._git
    writer = integration._writer
    seen = []

    def after_check(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if args[:2] == ("apply", "--check") and boundary == "reserve":
            _share_branch(tmp_path)
        if args[0] in ("apply", "commit") and "--check" not in args:
            seen.append(args[0])
        return result

    def after_writer(*args, **kwargs):
        writer(*args, **kwargs)
        if (boundary == "apply" and kwargs.get("create")) or (
            boundary == "commit" and seen == ["apply"]
        ):
            _share_branch(tmp_path)

    monkeypatch.setattr(integration, "_git", after_check)
    monkeypatch.setattr(integration, "_writer", after_writer)
    pending = boundary != "reserve"
    with pytest.raises(store.UnresolvedEffect if pending else ValueError):
        run(team, "elm", "commit", **kw)
    assert seen == (["apply"] if boundary == "commit" else [])
    assert git(tmp_path / "extra", "rev-parse", "HEAD") == base
    assert not git(tmp_path / "extra", "status", "--porcelain")
    assert len(team.command("status")["unresolved"]) == int(pending)
    if pending:
        for op in ("commit", "push"):
            with pytest.raises(ValueError):
                run(team, "elm", op, **kw)
        assert len(team.command("status")["unresolved"]) == 1


def test_old_branch_grant_refused():
    grant = dict(worktree="checkout", ref="branch", remote="target", expires=1)
    assert integration.versioned(grant)["protocol"] == 3
    for prior in (2, 3.0):
        with pytest.raises(ValueError):
            integration.versioned(dict(grant, protocol=prior))


@pytest.mark.parametrize("state", ["missing", "indirect", "unborn"])
def test_ambiguous_peer_registration(team, tmp_path, state):
    common = team.repo["elm"].common_dir
    if state == "missing":
        (common / "worktrees/incomplete").mkdir()
    else:
        peer = tmp_path / "independent"
        git(tmp_path / "main", "worktree", "add", "-q", "--detach", str(peer))
        if state == "indirect":
            git(peer, "symbolic-ref", "refs/heads/alias", "refs/heads/integrate")
        git(peer, "symbolic-ref", "HEAD", "refs/heads/alias")
    with pytest.raises(ValueError, match="ownership|shared"):
        run(team, "elm", "fetch")
    assert not team.command("status")["unresolved"]
    assert not (common / "harness-lane-writer").exists()


def test_isolated_shared_patch(team, tmp_path):
    f = team
    main = f.paths["oak"]
    draft = main / "draft"
    draft.write_text("theirs")
    git(main, "add", "draft")
    draft.write_text("later")
    (main / "untracked").write_text("keep")

    def protected():
        return (
            git(main, "ls-files", "--stage"),
            git(main, "rev-parse", "HEAD"),
            draft.read_text(),
            (main / "untracked").read_bytes(),
        )

    before = protected()
    kw = handoff(f)

    def stage():
        return f.command("status")["delivery"]["local"]

    assert stage() == "accepted"
    for seat in ("pine", "oak", "fir"):
        with pytest.raises(ValueError):
            run(f, seat, "commit", **kw)
    receipt = run(f, "elm", "commit", **kw)
    assert stage() == "committed"
    assert git(tmp_path / "integrate", "diff", "--name-only", "HEAD^", "HEAD") == "source"
    (main / "source").write_text("further change")
    with pytest.raises(ValueError):
        run(f, "elm", "push", **kw)
    assert (main / "source").read_text() == "further change"
    (main / "source").write_text("approved\n")
    assert run(f, "elm", "push", **kw)["head"] == receipt["head"]
    assert stage() == "published" and before == protected()
    assert git(f.remote, "rev-parse", "refs/heads/integrate") == receipt["head"]
    assert git(main, "show", ":draft") == "theirs"


def test_shared_source_needs_explicit_review(tmp_path, monkeypatch):
    f = make_fleet(tmp_path, monkeypatch, lambda p: p["lanes"][1].update(steps=[dict(id="single")]))
    edit(f, "oak", "start")
    (f.paths["oak"] / "source").write_text("other edit")
    with pytest.raises(ValueError, match="explicit"):
        run(f, "oak", "git-preview")


@pytest.mark.parametrize(
    "problem", ["existing", "staged", "index", "same-head", "ref-lock", "remote"]
)
def test_drift_holds(team, tmp_path, problem):
    f = team
    main = f.paths["oak"]
    file = main / "source"
    if problem in ("existing", "staged"):
        file.write_text("prior")
        if problem == "staged":
            git(main, "add", "source")
            file.write_text("before\n")
        with pytest.raises(ValueError):
            edit(f, "oak", "start")
        return
    kw = handoff(f)
    if problem == "index":
        git(main, "add", "source")
    if problem == "same-head":
        git(main, "branch", "-m", "renamed")
    if problem == "ref-lock":
        (main / ".git/refs/heads/integrate.lock").write_text("pending")
    if problem == "remote":
        git(f.remote, "update-ref", "-d", "refs/heads/integrate")
    dest = tmp_path / "integrate"
    before = (git(dest, "rev-parse", "HEAD"), git(dest, "ls-files", "--stage"))
    with pytest.raises(ValueError):
        run(f, "elm", "commit", **kw)
    assert before == (git(dest, "rev-parse", "HEAD"), git(dest, "ls-files", "--stage"))
    assert not f.command("status")["unresolved"]


def test_prepare_once_and_exclude_competitors(team, tmp_path):
    f = team
    common = f.repo["elm"].common_dir
    original = git(f.paths["oak"], "symbolic-ref", "HEAD")
    for seat in ("pine", "fir", "oak"):
        for op in ("fetch", "worktree-add"):
            with pytest.raises(ValueError):
                run(f, seat, op)
    with pytest.raises(ValueError):
        run(f, "elm", "worktree-add")
    fd = os.open(common, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ValueError, match="in progress"):
            run(f, "elm", "fetch")
    finally:
        os.close(fd)
    fetch = run(f, "elm", "fetch")
    marker = common / "harness-lane-writer"
    assert marker.is_file()
    with store.connect(f.dep.directory, f.dep.id) as db:
        state = lanes.load(db)
        state["owners"]["elm"]["lineage"] = "other"
        with pytest.raises(ValueError, match="Another deployment"):
            integration._writer(db, f.repo["elm"], state)
    with pytest.raises(ValueError):
        run(f, "elm", "fetch")
    work = run(f, "elm", "worktree-add")
    assert work["head"] == fetch["head"] == git(tmp_path / "new", "rev-parse", "HEAD")
    assert git(tmp_path / "new", "symbolic-ref", "HEAD") == "refs/heads/future"
    assert git(f.paths["oak"], "symbolic-ref", "HEAD") == original
    with pytest.raises(ValueError):
        run(f, "elm", "worktree-add")
    assert f.command("status")["preparation"]["fetch"] == fetch


def test_interrupted_fetch(team, monkeypatch):
    original = integration._git
    seen = []

    def lose(path, *args, **kw):
        result = original(path, *args, **kw)
        if args[0] == "update-ref":
            seen.append(args)
            raise OSError
        return result

    monkeypatch.setattr(integration, "_git", lose)
    with pytest.raises(store.UnresolvedEffect):
        run(team, "elm", "fetch")
    for op in ("fetch", "worktree-add"):
        with pytest.raises(ValueError):
            run(team, "elm", op)
    assert len(seen) == len(team.command("status")["unresolved"]) == 1


def test_lost_local_push(team, monkeypatch):
    req = produce(team)
    decide(team, req)
    kw = dict(node="a", request=req)
    commit = run(team, "elm", "commit", **kw)
    original = integration._git
    seen = []

    def lose(path, *args, **kw):
        result = original(path, *args, **kw)
        if args[0] == "push":
            seen.append(args)
            raise OSError
        return result

    monkeypatch.setattr(integration, "_git", lose)
    with pytest.raises(store.UnresolvedEffect):
        run(team, "elm", "push", **kw)
    with pytest.raises(ValueError):
        run(team, "elm", "push", **kw)
    assert git(team.remote, "rev-parse", commit["ref"]) == commit["head"]
    report = team.command("status")
    assert len(seen) == len(report["unresolved"]) == 1 and report["delivery"]["a"] == "committed"


def authorize(team, tmp_path):
    own, other = batch_fixture(team, tmp_path)
    run(team, "birch", "batch-request", **own)
    run(team, "elm", "batch-ack", handler="maintenance", **other)
    return lambda op: run(team, "birch", "batch-" + op, **own)


@pytest.mark.parametrize("issue", ["signature", "handler", "response", "duplicate", "predecessor"])
def test_bad_batch_journal(team, tmp_path, monkeypatch, issue):
    call = authorize(team, tmp_path)
    seen = []

    def invoke(g, h, op, *_):
        seen.append(op)
        return dict(status=200, count=1)

    monkeypatch.setattr(batches, "_invoke", invoke)
    call("metadata")
    call("comments")
    with peer_links._links(team.dep.directory.parent.parent, write=True) as db:
        row = db.execute("SELECT * FROM service_batches").fetchone()
        receipts = json.loads(row["receipts"])
        if issue == "signature":
            db.execute("DELETE FROM service_signatures WHERE step='batch-ack'")
        elif issue == "handler":
            db.execute("UPDATE service_batches SET handler='coordinator'")
        elif issue == "response":
            receipts[0]["receipt"]["status"] = 500
        elif issue == "duplicate":
            receipts[1]["id"] = receipts[0]["id"]
        else:
            db.execute(
                "UPDATE service_batches SET grant_body=?", (store.encoded(batches._scope(row)),)
            )
        db.execute("UPDATE service_batches SET receipts=?", (store.encoded(receipts),))
    before = batches.inventory(team.dep)
    with pytest.raises(ValueError):
        call("post")
    assert before == batches.inventory(team.dep) and seen == ["metadata", "comments"]


@pytest.mark.parametrize("problem", ["late", "offline", "reversed", "expired-preflight"])
def test_read_boundary(team, tmp_path, monkeypatch, problem):
    call = authorize(team, tmp_path)
    before = batches.inventory(team.dep)
    now = before[0]["scope"]["expiry"]

    def invoke(*_):
        if problem == "offline":
            raise OSError()
        m.setattr(time, "time", lambda: now if problem == "late" else now - 1000)
        return dict(status=200)

    with monkeypatch.context() as m:
        if problem == "expired-preflight":
            original = batches._transport

            def delay():
                m.setattr(time, "time", lambda: now)
                return original()

            m.setattr(batches, "_transport", delay)
            with pytest.raises(ValueError):
                call("metadata")
            assert batches.inventory(team.dep) == before
            return
        m.setattr(batches, "_invoke", invoke)
        with pytest.raises(store.UnresolvedEffect):
            call("metadata")
    (row,) = batches.inventory(team.dep)
    assert row["state"] == "unknown" and len(row["receipts"]) == 1
    with pytest.raises(ValueError):
        call("metadata")


def http_response(data, *, status=200, framing=None, extra=""):
    if framing is None:
        framing = f"Content-Length: {len(data)}\r\n"
    head = f"HTTP/1.1 {status} OK\r\n{framing}{extra}\r\n"
    response = HTTPResponse(SimpleNamespace(makefile=lambda mode: io.BytesIO(head.encode() + data)))
    response.begin()
    return response


@pytest.mark.parametrize(
    "framing",
    [
        "",
        "Content-Length: 10",
        "Content-Length: +2",
        "Content-Length: 2.0",
        "Content-Length: 2, 2",
        "Content-Length: 2\r\nContent-Length: 2",
        "Content-Length: 2\r\nTransfer-Encoding: chunked",
        "Transfer-Encoding: gzip",
        "Transfer-Encoding: chunked\r\nTransfer-Encoding: chunked",
        "Content-Length: 2\r\nBad header",
    ],
)
def test_unproven_length(framing):
    with http_response(b"{}", framing=framing + "\r\n") as response, pytest.raises(ValueError):
        batches._response_body(response)


@pytest.mark.parametrize(
    "data",
    [
        b"2\r\n{}\r\n",
        b"2\r\n{}\r\n0\r\n",
        b"2\r\n{}XX0\r\n\r\n",
        b"2\r\n{}\r\n0\r\nX-Total: 0\r\n\r\n",
        b"3\r\n{}",
        b"+2\r\n{}\r\n0\r\n\r\n",
        b"2;ext\r\n{}\r\n0\r\n\r\n",
        b"2\n{}\r\n0\r\n\r\n",
        b"40001\r\n",
    ],
)
def test_unproven_chunks(data):
    with (
        http_response(data, framing="Transfer-Encoding: chunked\r\n") as response,
        pytest.raises(ValueError),
    ):
        batches._response_body(response)


@pytest.mark.parametrize("chunked", [False, True])
def test_bounded_response(chunked):
    def receive(body):
        if not chunked:
            return http_response(body)
        chunks = b"1\r\n{\r\n" + b"%x\r\n" % (len(body) - 1) + body[1:] + b"\r\n0\r\n\r\n"
        return http_response(chunks, framing="Transfer-Encoding: Chunked\r\n")

    at_limit = b"{}".ljust(262144)
    with receive(at_limit) as response:
        assert batches._response_body(response) == at_limit
    with receive(at_limit + b" ") as response, pytest.raises(ValueError):
        batches._response_body(response)


@pytest.mark.parametrize("service", ["gitlab", "jira"])
@pytest.mark.parametrize(
    "fault", ["metadata", "comments", "post", "readback", "lost-readback", "lost", "prior"]
)
def test_batch_framing(team, tmp_path, monkeypatch, service, fault):
    gl = service == "gitlab"
    link = link_fixture(team, tmp_path)
    key = tmp_path / "auth"
    key.write_text(json.dumps({"PRIVATE-TOKEN" if gl else "Authorization": "fixture"}))
    key.chmod(0o600)
    pin = dict(path=str(key), sha256=batches._sha(key.read_bytes()))
    grant = dict(
        service=service,
        link=link,
        issue="/api/v4/projects/1/issues/2" if gl else "/rest/api/3/issue/LAB-7",
        url="https://fixture.invalid",
        credentials=dict(maintenance=pin),
        principals=dict(maintenance="fixture"),
        ca=pin,
        expiry=int(time.time()) + 600,
        authority="fixture",
        gates="test",
        purpose="verify framing",
        completion="exact",
        operations=["metadata", "comments", "post", "readback"],
        payload=dict(body="approved"),
    )
    plan = tmp_path / "grant"
    plan.write_text(json.dumps(grant))
    plan.chmod(0o600)
    batches.operator(team.repo["elm"], SimpleNamespace(action="batch-grant", file=plan))
    args = dict(link=link, grant=lanes.digest(grant))
    run(team, "birch", "batch-request", role="maintenance", **args)
    run(team, "elm", "batch-ack", role="coordinator", handler="maintenance", **args)
    calls = []

    class Client:
        def __init__(self, *args, **kw):
            pass

        def connect(self):
            pass

        def request(self, method, *args):
            calls.append(method)

        def getresponse(self):
            step = grant["operations"][len(calls) - 1]
            item = dict(
                id=7, body="approved", author={"username" if gl else "accountId": "fixture"}
            )
            rows = [item] if step == "readback" else []
            if step == "metadata":
                value = dict(project_id=1, iid=2) if gl else dict(key="LAB-7")
            elif step == "post":
                if fault.startswith("lost"):
                    raise OSError("response lost")
                value = item
            else:
                value = rows if gl else dict(startAt=0, total=len(rows), comments=rows)
            data = json.dumps(value).encode()
            short = step == fault.removeprefix("lost-")
            return http_response(
                data,
                status=201 if step == "post" else 200,
                framing=f"Content-Length: {len(data) + (8 if short else 0)}\r\n",
                extra=f"X-Total: {len(rows)}\r\n",
            )

        def close(self):
            pass

    context = SimpleNamespace(load_verify_locations=lambda **kw: None)
    monkeypatch.setattr(batches, "_transport", lambda: (Client, context, HTTPException))

    def call(step):
        return run(team, "birch", "batch-" + step, role="maintenance", **args)

    for step in grant["operations"]:
        if fault == "prior" and step == "post":
            with peer_links._links(team.dep.directory.parent.parent, write=True) as db:
                envelope = batches._envelope(grant)
                del envelope["framing"]
                db.execute("UPDATE service_batches SET grant_body=?", (store.encoded(envelope),))
            break
        if step == fault.removeprefix("lost-") or (step == "post" and fault.startswith("lost")):
            with pytest.raises(store.UnresolvedEffect):
                call(step)
            if step != "post":
                break
            pending = batches.inventory(team.dep)
            assert pending[0]["receipts"][-1]["outcome"] == "unknown"
            with pytest.raises(ValueError):
                call("post")
            with pytest.raises(ValueError):
                run(team, "elm", "batch-readback", role="coordinator", **args)
            assert batches.inventory(team.dep) == pending
        else:
            call(step)
    (row,) = batches.inventory(team.dep)
    outcomes = [receipt["outcome"] for receipt in row["receipts"]]
    if fault in ("post", "lost"):
        assert row["state"] == "closed" and outcomes == ["confirmed"] * 2 + [
            "reconciled",
            "confirmed",
        ]
    elif fault == "prior":
        assert row["state"] == "active" and outcomes == ["confirmed"] * 2
    else:
        assert row["state"] == "unknown" and outcomes[-1] == "unknown"
        if fault == "lost-readback":
            assert outcomes[-2] == "unknown"
    for step in grant["operations"]:
        with pytest.raises(ValueError):
            call(step)
    assert batches.inventory(team.dep) == [row]
    assert calls == ["GET", "GET", "POST", "GET"][: len(outcomes)]


@pytest.mark.parametrize("service", ["gitlab", "jira"])
def test_private_endpoint_receipts(service, tmp_path, monkeypatch):
    gl = service == "gitlab"
    issue = "/api/v4/projects/1/issues/2" if gl else "/rest/api/3/issue/LAB-7"
    auth = "PRIVATE-TOKEN" if gl else "Authorization"
    key = tmp_path / "key"
    key.write_text(json.dumps({auth: "fixture"}))
    key.chmod(0o600)
    desc = dict(path=str(key), sha256=batches._sha(key.read_bytes()))
    g = dict(
        url="https://test.example.invalid",
        service=service,
        issue=issue,
        credentials=dict(maintenance=desc),
        principals=dict(maintenance="user-1"),
        ca=desc,
        expiry=int(time.time()) + 60,
        payload=dict(body="approved"),
        purpose="test",
        gates="fixture",
        authority="bounded",
        completion="match",
        link="fixture",
        operations=["metadata", "comments", "post", "readback"],
    )
    batches._validate(g)
    for bad in (
        dict(url="http://test.example.invalid"),
        dict(url=g["url"] + "/extra"),
        dict(principals={}),
        dict(operations=["post"]),
        dict(expiry=0),
    ):
        with pytest.raises(ValueError):
            batches._validate(g | bad)
    calls = []

    class Connection:
        status = 200

        def __init__(self, host, port, **_):
            assert (host, port) == ("test.example.invalid", 443)

        def connect(self):
            if fault == "expired":
                monkeypatch.setattr(time, "time", lambda: g["expiry"])

        def request(self, method, path, data, headers):
            assert (method, path, data) == ("GET", issue + ("/notes" if gl else "/comment"), None)
            assert headers[auth] == "fixture"
            calls.append(path)

        def getresponse(self):
            author = "other" if fault == "author" else "user-1"
            item = dict(
                id=123, body="approved", author={("username" if gl else "accountId"): author}
            )
            rows = [item, item] if fault == "duplicate" else [item]
            data = json.dumps(
                rows
                if gl
                else dict(comments=rows, startAt=0, total=2 if fault == "partial" else len(rows))
            ).encode()
            extra = "X-Total: 1\r\n" + ("X-Next-Page: 2\r\n" if fault == "partial" else "")
            return http_response(data, extra=extra)

        def close(self):
            pass

    def read():
        return batches._invoke(
            g,
            "maintenance",
            "readback",
            Connection,
            SimpleNamespace(load_verify_locations=lambda **kw: None),
        )

    fault = None
    assert read()["resource"] == "123"
    for fault in ("partial", "author", "duplicate", "expired"):
        with pytest.raises(ValueError):
            read()
    assert len(calls) == 4


@pytest.mark.parametrize("count", [0, 1, 2])
def test_jira_page_contract(count):
    page = dict(startAt=0, total=count)
    batches._jira_page(page, count, fixture=False)
    batches._jira_page({}, count, fixture=True)
    for field in page:
        omitted = page.copy()
        del omitted[field]
        batches._jira_page(omitted, count, fixture=True)
        with pytest.raises(ValueError):
            batches._jira_page(omitted, count, fixture=False)
        for bad in (None, False, True, float(page[field]), str(page[field]), -1, page[field] + 1):
            for fixture in (True, False):
                with pytest.raises(ValueError):
                    batches._jira_page(page | {field: bad}, count, fixture=fixture)


@pytest.mark.parametrize(
    "fault,lost",
    [
        ("none", False),
        ("none", True),
        ("missing-offset", False),
        ("empty-boolean", False),
        ("readback-boolean", False),
        ("readback-boolean", True),
        ("duplicate", True),
        ("older-grant", False),
    ],
)
def test_jira_page_authority(team, tmp_path, monkeypatch, fault, lost):
    jira_batch(team, tmp_path, monkeypatch, fault, lost)


def document(level=1):
    heading = dict(
        type="heading", attrs=dict(level=level), content=[dict(type="text", text="marker")]
    )
    return dict(type="doc", version=1, content=[heading])


@pytest.mark.parametrize("value", [True, 1.0, "1", None, 2])
def test_jira_document_version_and_collisions(value):
    body = document()
    assert batches._document(body)
    assert not batches._document(body | {"version": value})
    assert not batches._document(body | {"content": "marker"})
    if value is True or type(value) is float:
        with pytest.raises(ValueError):
            batches._matching_comments([dict(body=body), dict(body=document(value))], body)
    else:
        assert not batches._matching_comments([dict(body=document(value))], body)


@pytest.mark.parametrize("handler", ["maintenance", "coordinator"])
@pytest.mark.parametrize(
    "fault,lost",
    [
        ("none", False),
        ("none", True),
        ("existing", False),
        ("initial-type", False),
        ("post-type", False),
        ("readback-type", False),
        ("readback-type", True),
        ("mixed", True),
        ("same-body", True),
        ("older-document", False),
    ],
)
def test_jira_document_authority(team, tmp_path, monkeypatch, handler, fault, lost):
    jira_batch(team, tmp_path, monkeypatch, fault, lost, handler=handler, body=document())


def jira_batch(team, tmp_path, monkeypatch, fault, lost, *, handler="maintenance", body="marker"):
    link = link_fixture(team, tmp_path)
    auth = tmp_path / "auth"
    auth.write_text(json.dumps(dict(Authorization="synthetic")))
    auth.chmod(0o600)
    pin = dict(path=str(auth), sha256=batches._sha(auth.read_bytes()))
    grant = dict(
        link=link,
        service="jira",
        issue="/rest/api/3/issue/LAB-42",
        url="https://fixture.invalid",
        credentials={handler: pin},
        principals={handler: "test-user"},
        ca=pin,
        expiry=int(time.time()) + 600,
        authority="fixture",
        gates="test",
        purpose="check page",
        completion="unique comment",
        operations=["metadata", "comments", "post", "readback"],
        payload=dict(body=body),
    )
    plan = tmp_path / "grant"
    plan.write_text(json.dumps(grant))
    plan.chmod(0o600)
    batches.operator(team.repo["elm"], SimpleNamespace(action="batch-grant", file=plan))
    args = dict(link=link, grant=lanes.digest(grant))
    run(team, "birch", "batch-request", role="maintenance", **args)
    run(team, "elm", "batch-ack", role="coordinator", handler=handler, **args)
    calls = []

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def connect(self):
            pass

        def request(self, method, path, data, headers):
            if method == "POST":
                assert data == store.encoded(grant["payload"]).encode()
            calls.append(method)
            self.status = 201 if method == "POST" else 200

        def getresponse(self):
            if lost and self.status == 201:
                raise OSError("lost post receipt")
            return http_response(self.body(), status=self.status)

        def body(self):
            returned = dict(reversed(body.items())) if isinstance(body, dict) else body
            item = dict(id="1", body=returned, author=dict(accountId="test-user"))
            if len(calls) == 1:
                return b'{"key":"LAB-42"}'
            if self.status == 201:
                if fault == "post-type":
                    item["body"]["version"] = True
                return json.dumps(item).encode()
            if len(calls) == 2:
                page = dict(startAt=0, total=0, comments=[])
                if fault == "missing-offset":
                    del page["startAt"]
                if fault == "empty-boolean":
                    page["total"] = False
                if fault in ("existing", "initial-type"):
                    if fault == "initial-type":
                        item["body"] = document(True)
                    page.update(total=1, comments=[item])
            else:
                page = dict(startAt=0, total=1, comments=[item])
                if fault == "readback-boolean":
                    page["total"] = True
                if fault == "duplicate":
                    page.update(total=2, comments=[item, item])
                if fault == "readback-type":
                    item["body"] = document(1.0)
                if fault in ("mixed", "same-body"):
                    second = dict(item, id="2", body=document(True) if fault == "mixed" else body)
                    page.update(total=2, comments=[item, second])
            return json.dumps(page).encode()

        def close(self):
            pass

    context = SimpleNamespace(load_verify_locations=lambda **kw: None)
    monkeypatch.setattr(batches, "_transport", lambda: (Client, context, OSError))

    def call(op, role=handler):
        seat = "birch" if role == "maintenance" else "elm"
        return run(team, seat, "batch-" + op, role=role, **args)

    call("metadata")
    early = fault in ("missing-offset", "empty-boolean", "existing", "initial-type")
    if not early:
        call("comments")
        if fault in ("older-grant", "older-document"):
            with peer_links._links(team.dep.directory.parent.parent, write=True) as db:
                saved = json.loads(
                    db.execute("SELECT grant_body FROM service_batches").fetchone()[0]
                )
                del saved["pagination" if fault == "older-grant" else "document"]
                db.execute("UPDATE service_batches SET grant_body=?", (store.encoded(saved),))
            before = batches.inventory(team.dep)
            with pytest.raises(ValueError, match="mismatched"):
                call("post")
            assert batches.inventory(team.dep) == before and calls == ["GET", "GET"]
            return
        if lost or fault == "post-type":
            with pytest.raises(store.UnresolvedEffect):
                call("post")
            if fault == "post-type":
                (pending,) = batches.inventory(team.dep)
                assert pending["state"] == "unknown"
                assert pending["receipts"][-1]["outcome"] == "unknown"
                with pytest.raises(ValueError):
                    call("post")
                other = "maintenance" if handler == "coordinator" else "coordinator"
                with pytest.raises(ValueError):
                    call("readback", other)
                assert batches.inventory(team.dep) == [pending]
                assert calls == ["GET", "GET", "POST"]
                return
        else:
            call("post")
    if fault == "none":
        assert call("readback")["state"] == "closed"
        assert calls == ["GET", "GET", "POST", "GET"]
        return
    with pytest.raises(store.UnresolvedEffect):
        call("comments" if early else "readback")
    (held,) = batches.inventory(team.dep)
    assert held["state"] == "unknown" and held["receipts"][-1]["outcome"] == "unknown"
    if not early:
        assert held["receipts"][2]["outcome"] == ("unknown" if lost else "confirmed")
    for op in grant["operations"]:
        for role in ("maintenance", "coordinator"):
            with pytest.raises(ValueError):
                call(op, role)
    assert calls == (["GET", "GET"] if early else ["GET", "GET", "POST", "GET"])
    assert batches.inventory(team.dep) == [held]
