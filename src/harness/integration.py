"""One coordinator's gated local Git operations on a dedicated linked checkout."""

import fcntl
import hashlib
import os
import re
import stat
import subprocess
import time
from pathlib import Path

from . import discovery, lanes, store
from .lanes import exact, require


def _git(path, *args, data=None):
    env = dict(
        PATH=os.defpath,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_ALLOW_PROTOCOL="file",
    )
    result = subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "commit.gpgsign=false",
            "-C",
            str(path),
            *args,
        ],
        env=env,
        input=data,
        capture_output=True,
        timeout=15,
    )
    require(
        result.returncode == 0,
        "Git check or operation failed. Inspect the recorded intent and refs.",
    )
    return result.stdout


def _id(path):
    st = path.stat()
    return [str(path), st.st_dev, st.st_ino]


def _location(value):
    require(
        isinstance(value, str) and Path(value).resolve(strict=True) == Path(value),
        "Use a canonical integration location.",
    )
    return Path(value)


# A clean porcelain report is possible during an unfinished merge, bisect,
# cherry-pick or rebase. Inspect the destination's own linked Git directory.
_OPERATIONS = frozenset(
    {
        "MERGE_HEAD",
        "MERGE_MODE",
        "MERGE_MSG",
        "AUTO_MERGE",
        "SQUASH_MSG",
        "CHERRY_PICK_HEAD",
        "REVERT_HEAD",
        "REBASE_HEAD",
        "BISECT_START",
        "BISECT_LOG",
        "rebase-apply",
        "rebase-merge",
        "sequencer",
        "index.lock",
        "HEAD.lock",
    }
)


def _exclusive(db, path):
    # The deployment ledger lock also covers registrations outside the plan.
    rows = db.execute(
        """SELECT DISTINCT worktree FROM generations
           WHERE phase IN ('reserved', 'active', 'parked')"""
    )
    for row in rows:
        other = Path(row["worktree"]).resolve()
        require(
            not path.is_relative_to(other)
            and not other.is_relative_to(path)
            and not (other.exists() and other.samefile(path)),
            "Another seat owns or reserves the integration checkout.",
        )
    directory = Path(os.fsdecode(_git(path, "rev-parse", "--absolute-git-dir").removesuffix(b"\n")))
    _quiet(directory)


def _sole_holder(common, path, ref):
    """An update to the branch advances HEAD in *every* attached checkout."""
    # Include registrations outside the deployment. Git can omit damaged
    # registrations from its listing, so also check the administrative records.
    error = "Reconcile ambiguous Git worktree or branch ownership."
    listing = _git(path, "worktree", "list", "--porcelain", "-z")
    require(listing.endswith(b"\0\0"), error)
    records = listing[:-2].split(b"\0\0")
    admin = common / "worktrees"
    require(admin.is_dir() and not admin.is_symlink(), error)
    remaining = set(admin.iterdir())
    require(len(records) == len(remaining) + 1, error)
    seen = set()
    for i, record in enumerate(records):
        fields = record.split(b"\0")
        require(len(fields) == 3 and fields[0].startswith(b"worktree /"), error)
        location, head, branch = fields
        checkout = Path(os.fsdecode(location.removeprefix(b"worktree ")))
        require(
            checkout.is_dir() and checkout.resolve() == checkout and checkout not in seen, error
        )
        seen.add(checkout)
        gitfile = checkout / ".git"
        require(not gitfile.is_symlink(), error)
        if i == 0:
            require(gitfile == common, error)
            directory = common
        else:
            require(gitfile.is_file(), error)
            pointer = gitfile.read_bytes().removesuffix(b"\n")
            require(pointer.startswith(b"gitdir: "), error)
            directory = (checkout / os.fsdecode(pointer.removeprefix(b"gitdir: "))).resolve()
            require(directory in remaining and directory.is_dir(), error)
            remaining.remove(directory)
            back = (directory / "gitdir").read_bytes().removesuffix(b"\n")
            require((directory / os.fsdecode(back)).resolve() == gitfile, error)
        # A temporary detached HEAD during rebase or bisect can still reserve
        # the original branch. Do not infer ownership from a commit ID.
        require(not set(os.listdir(directory)).intersection(_OPERATIONS), error)
        require(
            re.fullmatch(rb"HEAD (?:[0-9a-f]{40}|[0-9a-f]{64})", head)
            and head.removeprefix(b"HEAD ").strip(b"0"),
            error,
        )
        file = directory / "HEAD"
        require(file.is_file() and not file.is_symlink(), error)
        direct = file.read_bytes().removesuffix(b"\n")
        if branch == b"detached":
            require(direct == head[5:] and checkout != path, error)
            continue
        name = branch.removeprefix(b"branch ")
        require(branch.startswith(b"branch refs/heads/") and direct == b"ref: " + name, error)
        if checkout == path:
            require(name == ref.encode(), error)
        else:
            require(name.lower() != ref.lower().encode(), "Integration branch is shared.")
    require(path in seen and not remaining, error)


_PROTOCOL = 3


def validate(db, repo, grant, owners, *, staged=False):
    exact(grant, "worktree ref remote expires protocol", "prepare")
    require(
        type(grant["protocol"]) is int and grant["protocol"] == _PROTOCOL,
        "Review the Git grant before upgrading.",
    )
    path = _location(grant["worktree"])
    remote = _location(grant["remote"])
    _quiet(repo.common_dir)
    _quiet(remote)
    for registration in discovery.registrations()[1]:
        if (
            registration.get("independent")
            and Path(os.fsdecode(registration["common_dir"])) == repo.common_dir
        ):
            require(
                Path(os.fsdecode(registration["checkout"])) != path, "Sidecar owns this checkout."
            )
    target = discovery.discover(path)
    require(
        target.worktree == path
        and path in repo.worktrees
        and target.common_dir == repo.common_dir
        and all(
            not path.is_relative_to(p["path"]) and not Path(p["path"]).is_relative_to(path)
            for p in owners.values()
        ),
        "Use a separate registered integration checkout in this common directory.",
    )
    require(
        (path / ".git").is_file() and not (path / ".git").is_symlink(),
        "The integration checkout must be linked.",
    )
    require(type(grant["expires"]) is int and time.time() < grant["expires"], "Git grant expired.")
    require(
        isinstance(grant["ref"], str)
        and re.fullmatch("refs/heads/[A-Za-z0-9][A-Za-z0-9._/-]*", grant["ref"])
        and _branch(path) == grant["ref"],
        "Review the exact integration branch.",
    )
    require(
        remote != repo.common_dir
        and all(not remote.is_relative_to(w) for w in repo.worktrees)
        and _git(remote, "rev-parse", "--is-bare-repository").strip() == b"true",
        "Use an isolated owned bare remote.",
    )
    for directory in (path, remote):
        for row in (
            _git(directory, "config", "--local", "--name-only", "--list")
            .decode()
            .lower()
            .splitlines()
        ):
            require(
                not row.startswith(
                    (
                        "url.",
                        "include",
                        "filter.",
                        "core.hookspath",
                        "core.sshcommand",
                        "core.worktree",
                        "remote.pushdefault",
                    )
                ),
                "Unqualified Git configuration.",
            )
    _exclusive(db, path)
    _sole_holder(repo.common_dir, path, grant["ref"])
    if not staged:
        require(
            not _git(
                path,
                "status",
                "--porcelain",
                "-z",
                "--untracked-files=all",
                "--ignore-submodules=none",
            ),
            "Use a clean dedicated integration checkout.",
        )
    locations = [
        _id(path),
        _id(remote),
        _id(Path(os.fsdecode(_git(path, "rev-parse", "--absolute-git-dir").rstrip(b"\n")))),
    ]
    if "prepare" in grant:
        locations.append(_preparation(repo, grant))
    return locations


def _index(path):
    return hashlib.sha256(_git(path, "ls-files", "--stage", "-z")).hexdigest()


def _head(path):
    return _git(path, "rev-parse", "--verify", "HEAD").decode().strip()


def versioned(grant):
    exact(grant, "worktree ref remote expires", "protocol prepare")
    protocol = grant.get("protocol", _PROTOCOL)
    require(type(protocol) is int and protocol == _PROTOCOL, "Review the Git writer protocol.")
    return dict(grant, protocol=_PROTOCOL)


def scope(paths):
    require(
        isinstance(paths, list)
        and 0 < len(paths) <= 128
        and all(
            isinstance(p, str)
            and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,1023}", p)
            and all(part and not part.startswith(".") for part in p.split("/"))
            for p in paths
        )
        and sorted(set(paths)) == paths,
        "List exact sorted, distinct tracked files outside hidden paths.",
    )
    return paths


def _quiet(directory):
    entries = set(os.listdir(directory))
    require(
        not entries.intersection(_OPERATIONS)
        and not any(e.endswith(".lock") for e in entries)
        and "locked" not in entries
        and not any((directory / "refs").rglob("*.lock")),
        "Reconcile the outstanding Git operation first.",
    )


def _branch(path):
    ref = _git(path, "symbolic-ref", "--no-recurse", "HEAD").decode().strip()
    require(
        ref.startswith("refs/heads/")
        and _git(path, "symbolic-ref", "HEAD").decode().strip() == ref,
        "Review the direct source branch.",
    )
    return ref


def _source(s, name):
    owner = s["owners"][name]
    path = Path(owner["path"])
    repo = discovery.discover(path)
    require(
        _id(path) == [str(path), owner["device"], owner["inode"]]
        and repo.worktree == path
        and s["common"] == [str(repo.common_dir), repo.device, repo.inode],
        "Source checkout changed.",
    )
    directory = Path(os.fsdecode(_git(path, "rev-parse", "--absolute-git-dir").rstrip(b"\n")))
    _quiet(directory)
    return dict(
        source_ref=_branch(path),
        base=_head(path),
        source_index=_index(path),
        directory=_id(directory),
    )


def begin(s, name, paths):
    path = Path(s["owners"][name]["path"])
    origin = _source(s, name)
    require(
        not _git(
            path, "diff", "--no-ext-diff", "--no-textconv", "--name-only", "HEAD", "--", *paths
        )
        and not _git(path, "diff", "--cached", "--name-only", "HEAD", "--", *paths),
        "Have the original owner settle existing edits on the selected files.",
    )
    _files(path, paths)
    return origin


def implicit_origin(s, name):
    """An implicit single-file handoff is only available from a clean private lane."""
    path = Path(s["owners"][name]["path"])
    if sum(p["path"] == str(path) for p in s["owners"].values()) != 1:
        return None
    try:
        origin = _source(s, name)
        if not _git(
            path, "status", "--porcelain", "-z", "--untracked-files=no", "--ignore-submodules=none"
        ):
            return origin
    except (ValueError, OSError, subprocess.SubprocessError):
        # A source-only step may proceed. It cannot acquire a Git handoff later.
        pass
    return None


def _files(path, paths):
    for name in scope(paths):
        file = path / name
        require(
            file.resolve() == file and file.is_file() and not file.is_symlink(),
            "Select regular files without redirects.",
        )
    names = _git(path, "ls-files", "-v", "-z", "--", *paths).split(b"\0")[:-1]
    require(
        names == [b"H " + p.encode() for p in paths],
        "Select tracked files without conflicts, skip-worktree or assume-unchanged flags.",
    )


def _patch(path, paths=()):
    names = _git(
        path,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--name-only",
        "-z",
        "HEAD",
        "--",
        *paths,
    ).split(b"\0")[:-1]
    changed = [os.fsdecode(n) for n in names]
    require(not paths or changed == paths, "Review every file in the accepted scope.")
    _files(path, changed)
    data = _git(
        path,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--binary",
        "HEAD",
        "--",
        *paths,
    )
    require(data and len(data) <= 2**20, "Review a bounded nonempty tracked patch.")
    return data


def _source_patch(s, name, record):
    source = Path(s["owners"][name]["path"])
    step = next(lane for lane in s["plan"]["lanes"] if lane["seat"] == name)["steps"][
        record["index"]
    ]
    paths = step.get("paths", [])
    origin = _source(s, name)
    if paths:
        require(
            origin == record.get("origin"), "The source branch, base or index changed since start."
        )
    else:
        require(
            record.get("origin") == origin
            and sum(p["path"] == str(source) for p in s["owners"].values()) == 1
            and not any(
                row.get("independent") and Path(os.fsdecode(row["checkout"])) == source
                for row in discovery.registrations()[1]
            )
            and not _git(source, "diff", "--cached", "--name-only", "HEAD", "--"),
            "Use an explicit file scope on a shared or staged checkout.",
        )
        names = _git(
            source,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--name-only",
            "-z",
            "HEAD",
            "--",
        ).split(b"\0")[:-1]
        require(len(names) == 1, "Use an explicit scope for multiple files.")
        paths = [os.fsdecode(names[0])]
    data = _patch(source, paths)
    require(origin == _source(s, name), "The source moved during inspection.")
    return dict(**origin, paths=paths, patch=hashlib.sha256(data).hexdigest()), data


def snapshot(db, s, name, record=None):
    require("git" in s["plan"] and name in s["cursors"], "No shared Git handoff for this seat.")
    grant = s["plan"]["git"]
    path = Path(grant["worktree"])
    source = Path(s["owners"][name]["path"])
    repo = discovery.discover(source)
    require(
        s["common"] == [str(repo.common_dir), repo.device, repo.inode]
        and validate(db, repo, grant, s["owners"]) == s["locations"],
        "Git locations changed.",
    )
    if record is None:
        record = s["cursors"][name]
        require(
            record["phase"] in ("working", "implemented", "accepted", "handoff"),
            "Start the source step first.",
        )
    pin, data = _source_patch(s, name, record)
    require(_head(path) == pin["base"], "Stale base or occupied integration checkout.")
    handoff = dict(**pin, index=_index(path), ref=grant["ref"])
    _sole_holder(repo.common_dir, path, grant["ref"])
    _deadline(grant)
    return handoff, data


def accept(db, s, name, expected):
    value, _ = snapshot(db, s, name)
    require(value == expected, "Review exact source, base, index and ref.")
    return value


def _committed(path, base, patch):
    require(
        _git(path, "rev-list", "--parents", "-1", "HEAD").decode().split() == [_head(path), base],
        "Integration requires a single child of the accepted base.",
    )
    data = _git(
        path,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--binary",
        base,
        "HEAD",
        "--",
    )
    require(
        hashlib.sha256(data).hexdigest() == patch, "The commit differs from the accepted patch."
    )


def _preparation(repo, grant):
    p = grant["prepare"]
    exact(p, "base branch path")
    branch = p["branch"]
    require(
        isinstance(branch, str)
        and re.fullmatch("[A-Za-z0-9_][A-Za-z0-9_-]{0,63}", branch)
        and isinstance(p["base"], str)
        and re.fullmatch("[a-f0-9]{40}|[a-f0-9]{64}", p["base"]),
        "Specify a new local branch and exact object ID.",
    )
    path = _location_parent(p["path"])
    require(
        path.parent == Path(grant["worktree"]).parent and not path.name.startswith("."),
        "Prepare a sibling of the integration checkout.",
    )
    require(
        all(
            (path == other and other in repo.worktrees)
            or (not path.is_relative_to(other) and not other.is_relative_to(path))
            for other in (*repo.worktrees, repo.common_dir, Path(grant["remote"]))
        ),
        "Use an unused sibling location.",
    )
    return _id(path.parent)


def _location_parent(value):
    require(
        isinstance(value, str) and Path(value).name and Path(value).resolve() == Path(value),
        "Specify an absolute checkout path.",
    )
    path = Path(value)
    require(path.parent.is_dir(), "Missing checkout parent.")
    return path


def _check_setup(repo, grant, progress, op):
    p = grant["prepare"]
    path = Path(grant["worktree"])
    branch = p["branch"]
    tracking = "refs/harness/" + branch
    require(
        not os.path.lexists(p["path"])
        and p["base"] == _head(path)
        and not _git(path, "for-each-ref", "refs/heads/" + branch)
        and not any(w == Path(p["path"]) for w in discovery.discover(path).worktrees)
        and op not in progress,
        "Reconcile the original checkout and branch.",
    )
    if op == "fetch":
        require(not _git(path, "for-each-ref", tracking), "Fetch destination already exists.")
    else:
        require(
            progress.get("fetch", {}).get("head") == p["base"]
            and _git(path, "rev-parse", "--verify", tracking).decode().strip() == p["base"],
            "Review the exact prior fetch.",
        )
    return tracking


def _setup(grant, op, tracking):
    path = Path(grant["worktree"])
    p = grant["prepare"]
    branch = p["branch"]
    if op == "fetch":
        # Fetch objects only. Publish a new tracking ref with a create-only CAS.
        _git(
            path,
            "fetch",
            "--no-tags",
            "--no-write-fetch-head",
            "--no-recurse-submodules",
            "--no-auto-maintenance",
            grant["remote"],
            grant["ref"],
        )
        require(
            _git(Path(grant["remote"]), "rev-parse", "--verify", grant["ref"]).decode().strip()
            == p["base"],
            "Fetch source changed.",
        )
        _deadline(grant)
        _git(path, "update-ref", "--no-deref", tracking, p["base"], "")
        require(
            _git(path, "rev-parse", "--verify", tracking).decode().strip() == p["base"],
            "Verify the new ref.",
        )
        return dict(ref=tracking, head=p["base"])
    _git(path, "worktree", "add", "--no-track", "-b", branch, p["path"], p["base"])
    target = Path(p["path"])
    require(
        discovery.discover(target).common_dir == discovery.discover(path).common_dir
        and _branch(target) == "refs/heads/" + branch
        and _head(target) == p["base"]
        and not _git(target, "status", "--porcelain", "--untracked-files=all"),
        "Verify the new checkout.",
    )
    return dict(ref=_branch(target), head=p["base"], worktree=_id(target), index=_index(target))


def _deadline(grant):
    require(type(grant["expires"]) is int and time.time() < grant["expires"], "Git grant expired.")


def _writer(db, repo, s, create=False):
    # The same inode is visible to distinct catalogs. Never reclaim a foreign or broken pin.
    common = repo.common_dir
    require(_id(common) == s["common"], "Git common directory changed.")
    owner = s["owners"][s["plan"]["coordinator"]]
    identity = lanes.digest(
        [
            s["common"],
            db.execute("SELECT id FROM deployment").fetchone()[0],
            _id(Path(db.execute("PRAGMA database_list").fetchone()["file"])),
            owner["lineage"],
        ]
    ).encode()
    marker = common / "harness-lane-writer"
    if not os.path.lexists(marker):
        require(not s.get("writer_bound"), "Missing shared Git owner. Reconcile first.")
        if not create:
            return
        with os.fdopen(os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
            f.write(identity)
            f.flush()
            os.fsync(f.fileno())
    info = marker.lstat()
    require(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.getuid()
        and info.st_nlink == 1
        and not info.st_mode & 0o077
        and info.st_size == len(identity)
        and marker.read_bytes() == identity,
        "Another deployment owns this Git common directory.",
    )


def execute(db, repo, s, actor, args):
    coord = lanes.guard(db, s, actor)
    require(
        coord == s["plan"]["coordinator"] and "git" in s["plan"] and not repo.partition,
        "Only the enrolled Git writer can integrate.",
    )
    fd = os.open(repo.common_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise lanes.Conflict("A shared Git write is in progress.") from exc
        require(os.path.samestat(os.fstat(fd), repo.common_dir.stat()), "Directory lock changed.")
        _writer(db, repo, s)
        return _execute(db, repo, s, actor, args, coord)
    finally:
        os.close(fd)


def _execute(db, repo, s, actor, args, coord):
    op = args["op"]
    grant = s["plan"]["git"]
    path = Path(grant["worktree"])
    remote = Path(grant["remote"])
    ref = grant["ref"]
    require(
        not db.execute(
            "SELECT 1 FROM effects WHERE kind LIKE 'lane-%' AND status='unknown'"
        ).fetchone(),
        "Resolve the prior common-directory write.",
    )
    setup = op in ("fetch", "worktree-add")
    if setup:
        exact(args, "op")
        require("prepare" in grant, "No preparation grant.")
        target = s.setdefault("preparation", {})
        base = grant["prepare"]["base"]
        pin = grant["prepare"]
        effect = "lane-" + op + "-" + lanes.digest(grant)
    else:
        exact(args, "op node request")
        node = lanes.token(args["node"])
        target = s["accepted"].get(node)
        require(
            target
            and target.get("git")
            and target["request"] == args["request"]
            and target["patch"] == target["git"]["patch"]
            and op not in target,
            "Require the exact unspent accepted source handoff.",
        )
        seat = target["disposition"]["owner"]
        pin = target["git"]
        base = pin["base"]
        effect = f"lane-{op}-{target['request']}"

    def check(staged=False):
        require(
            validate(db, repo, grant, s["owners"], staged=staged) == s["locations"],
            "Integration target changed.",
        )
        if not setup:
            require(
                lanes._pin(db, seat) == target["owner"]
                and target["owner"]["thread"] == target["source_owner"]
                and target["coordinator"] == actor.thread,
                "Reconcile predecessor-owned Git work.",
            )
            step = next(lane for lane in s["plan"]["lanes"] if lane["seat"] == seat)["steps"][
                target["index"]
            ]
            if "canonical" in step:
                name = step["canonical"]
                require(
                    lanes._pin(db, name) == s["owners"][name]
                    and target["canonical_receipt"]["owner"] == s["owners"][name]["thread"],
                    "Reconcile canonical acceptance.",
                )
        require(
            _git(remote, "for-each-ref", "--format=%(refname) %(objectname) %(symref)", ref)
            == f"{ref} {base} \n".encode(),
            "Remote base changed or indirect ref.",
        )
        _deadline(grant)

    def inspect():
        check()
        if setup:
            return _check_setup(repo, grant, target, op)
        if op == "commit":
            current, data = snapshot(db, s, seat, target)
            require(pin == current, "Source or destination changed before commit.")
            return data
        require(
            "commit" in target
            and target["commit"]["head"] == _head(path)
            and target["commit"]["index"] == _index(path),
            "Check the local commit and clean index first.",
        )
        _committed(path, base, pin["patch"])
        current, _ = _source_patch(s, seat, target)
        require(
            all(pin.get(k) == v for k, v in current.items()),
            "Review source drift before publication.",
        )
        return target["commit"]["head"]

    value = inspect()
    if op == "commit":
        _git(path, "apply", "--check", "--index", "-", data=value)
    _sole_holder(repo.common_dir, path, ref)
    _deadline(grant)
    store.reserve_effect(
        db,
        effect,
        actor.lineage,
        actor.epoch,
        "lane-" + op,
        dict(operation=args, git=pin, grant=grant),
    )
    try:
        require(inspect() == value, "Git snapshot changed.")
        _deadline(grant)
        _writer(db, repo, s, create=True)
        s["writer_bound"] = True
        _sole_holder(repo.common_dir, path, ref)
        _deadline(grant)
        if setup:
            result = _setup(grant, op, value)
        elif op == "commit":
            _git(path, "apply", "--index", "-", data=value)
            check(staged=True)
            source, data = _source_patch(s, seat, target)
            require(
                data == value
                and all(pin.get(k) == v for k, v in source.items())
                and _head(path) == base
                and _patch(path) == value
                and _git(
                    path,
                    "diff",
                    "--cached",
                    "--no-ext-diff",
                    "--no-textconv",
                    "--no-renames",
                    "--binary",
                    "HEAD",
                    "--",
                )
                == value,
                "Source or staging result changed.",
            )
            _exclusive(db, path)
            _writer(db, repo, s)
            _sole_holder(repo.common_dir, path, ref)
            _deadline(grant)
            _git(path, "commit", "-m", "Integrate accepted lane " + node)
            _committed(path, base, pin["patch"])
            result = dict(head=_head(path), index=_index(path), ref=ref)
        else:
            _git(
                path,
                "push",
                "--no-follow-tags",
                "--recurse-submodules=no",
                "--force-with-lease=" + ref + ":" + base,
                str(remote),
                value + ":" + ref,
            )
            require(
                _git(remote, "rev-parse", ref).decode().strip() == value, "Remote result uncertain."
            )
            result = dict(head=value, index=target["commit"]["index"], ref=ref)
        s["writer_bound"] = True
        _writer(db, repo, s)
        require(
            validate(db, repo, grant, s["owners"]) == s["locations"],
            "Integration checkout changed.",
        )
        if not setup:
            require(
                _head(path) == result["head"] and _index(path) == result["index"], "Result changed."
            )
        receipt = dict(effect=effect, actor=actor.thread, **result)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise store.UnresolvedEffect(
            "Reconcile the original Git intent and worktree. Do not repeat."
        ) from exc
    with store.transaction(db):
        target[op] = receipt
        lanes.save(db, s)
        db.execute(
            "UPDATE effects SET status='confirmed',receipt=? WHERE id=? AND status='unknown'",
            (store.encoded(receipt), effect),
        )
        store.event(db, "lane-" + op, actor.lineage, actor.epoch, receipt)
    return receipt
