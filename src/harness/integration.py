"""One coordinator's gated local Git operations on a dedicated linked checkout."""

import hashlib
import os
import re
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
    require(
        not _OPERATIONS.intersection(os.listdir(directory)),
        "Reconcile the outstanding Git operation in the integration checkout first.",
    )


def validate(db, repo, grant, owners, *, staged=False):
    exact(grant, "worktree ref remote expires")
    path = _location(grant["worktree"])
    remote = _location(grant["remote"])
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
        and _git(path, "symbolic-ref", "HEAD").decode().strip() == grant["ref"],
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
    return [_id(path), _id(remote)]


def _index(path):
    return hashlib.sha256(_git(path, "ls-files", "--stage", "-z")).hexdigest()


def _head(path):
    return _git(path, "rev-parse", "--verify", "HEAD").decode().strip()


def _patch(path):
    names = _git(
        path, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", "HEAD", "--"
    ).split(b"\0")[:-1]
    require(
        names
        and all(
            re.fullmatch(rb"[A-Za-z0-9_][A-Za-z0-9_./-]*", n)
            and all(not c.startswith(b".") for c in n.split(b"/"))
            and (path / os.fsdecode(n)).is_file()
            and not (path / os.fsdecode(n)).is_symlink()
            for n in names
        ),
        "Only tracked source edits outside hidden paths are supported.",
    )
    data = _git(
        path, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--binary", "HEAD", "--"
    )
    require(data and len(data) <= 2**20, "Review a bounded nonempty tracked patch.")
    return data


def snapshot(db, s, name):
    require("git" in s["plan"], "No shared Git broker grant.")
    grant = s["plan"]["git"]
    path = Path(grant["worktree"])
    source = Path(s["owners"][name]["path"])
    repo = discovery.discover(source)
    require(
        s["common"] == [str(repo.common_dir), repo.device, repo.inode]
        and validate(db, repo, grant, s["owners"]) == s["locations"],
        "Git locations changed.",
    )
    require(
        _head(path) == _head(source),
        "Stale base or occupied integration checkout.",
    )
    data = _patch(source)
    return dict(
        base=_head(path),
        source_index=_index(source),
        index=_index(path),
        ref=grant["ref"],
        patch=hashlib.sha256(data).hexdigest(),
    ), data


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


def execute(db, repo, s, actor, args):
    exact(args, "op node request")
    coord = lanes.guard(db, s, actor)
    require(
        coord == s["plan"]["coordinator"] and "git" in s["plan"],
        "Only the enrolled Git writer can integrate.",
    )
    node = lanes.token(args["node"])
    handoff = s["accepted"].get(node)
    require(
        handoff
        and handoff.get("git")
        and handoff["request"] == args["request"]
        and handoff["patch"] == handoff["git"]["patch"],
        "Require the exact accepted source handoff.",
    )
    seat = handoff["disposition"]["owner"]
    require(
        lanes._pin(db, seat) == handoff["owner"]
        and s["owners"][coord]["thread"] == handoff["coordinator"],
        "Reconcile predecessor-owned Git work.",
    )
    require(
        not db.execute(
            "SELECT 1 FROM effects WHERE kind LIKE 'lane-%' AND status='unknown'"
        ).fetchone(),
        "Resolve the prior common-directory write.",
    )
    grant = s["plan"]["git"]
    require(validate(db, repo, grant, s["owners"]) == s["locations"], "Integration target changed.")
    path = Path(grant["worktree"])
    remote = Path(grant["remote"])
    ref = grant["ref"]
    op = args["op"]
    effect = f"lane-{op}-{handoff['request']}"
    base = handoff["git"]["base"]
    require(op not in handoff, "Already recorded. Read the original receipt.")
    if op == "commit":
        pin, data = snapshot(db, s, seat)
        require(pin == handoff["git"], "Source or destination changed before commit.")
        _git(path, "apply", "--check", "--index", "-", data=data)
    else:
        require(
            "commit" in handoff
            and handoff["commit"]["head"] == _head(path)
            and handoff["commit"]["index"] == _index(path),
            "Check the local commit and clean index first.",
        )
        _committed(path, base, handoff["patch"])
        require(
            _git(remote, "rev-parse", "--verify", ref).decode().strip() == base,
            "Remote base changed.",
        )
    store.reserve_effect(
        db,
        effect,
        actor.lineage,
        actor.epoch,
        "lane-" + op,
        dict(operation=args, git=handoff["git"], grant=grant),
    )
    try:
        if op == "commit":
            require(snapshot(db, s, seat) == (pin, data), "Git snapshot changed.")
            _git(path, "apply", "--index", "-", data=data)
            require(
                validate(db, repo, grant, s["owners"], staged=True) == s["locations"]
                and _head(path) == base
                and _patch(path) == data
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
                == data,
                "Staging result changed.",
            )
            _exclusive(db, path)
            _git(path, "commit", "-m", "Integrate accepted lane " + node)
            _committed(path, base, pin["patch"])
        else:
            commit = handoff["commit"]["head"]
            require(
                validate(db, repo, grant, s["owners"]) == s["locations"]
                and _head(path) == commit
                and _index(path) == handoff["commit"]["index"],
                "Destination changed.",
            )
            _exclusive(db, path)
            _git(
                path,
                "push",
                "--no-follow-tags",
                "--recurse-submodules=no",
                "--force-with-lease=" + ref + ":" + base,
                str(remote),
                commit + ":" + ref,
            )
            require(
                _git(remote, "rev-parse", ref).decode().strip() == commit,
                "Remote result uncertain.",
            )
        receipt = dict(
            effect=effect, head=_head(path), index=_index(path), ref=ref, actor=actor.thread
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise store.UnresolvedEffect(
            "Reconcile the original Git intent and worktree. Do not repeat."
        ) from exc
    with store.transaction(db):
        handoff[op] = receipt
        lanes.save(db, s)
        db.execute(
            "UPDATE effects SET status='confirmed',receipt=? WHERE id=? AND status='unknown'",
            (store.encoded(receipt), effect),
        )
        store.event(db, "lane-" + op, actor.lineage, actor.epoch, receipt)
    return receipt
