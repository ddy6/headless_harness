"""Offline app-server and persisted-thread checks in an isolated Codex home."""

import fcntl
import hashlib
import json
import os
import platform
import re
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from functools import lru_cache
from importlib import metadata
from pathlib import Path

from . import __version__, store
from .managed_policy import RootPermissions
from .managed_transport import (
    ManagedRPCError,
    ManagedTransport,
    ManagedTransportError,
    _thread_uuid,
)


class MissingStorageSample(ValueError):
    """The original host and its disposable canary are both unavailable."""


class Incompatible(ValueError):
    """The candidate could not establish a required managed operation."""


def _hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_entry(build):
    entry = Path(build.get("entry") or "")
    if not entry.is_absolute() or not entry.is_file():
        raise Incompatible("Codex executable is unavailable.")
    st = entry.stat()
    if (
        st.st_uid not in (0, os.getuid())
        or st.st_mode & 0o022
        or entry.resolve() != entry
        or not os.access(entry, os.X_OK)
        or _hash(entry) != build.get("entry_sha256")
    ):
        raise Incompatible("Codex executable ownership, mode, path or digest changed.")
    return entry


@lru_cache(maxsize=1)
def _package_identity():
    installed = hashlib.sha256()
    for path in sorted(Path(__file__).parent.glob("*.py")):
        installed.update(path.name.encode() + bytes.fromhex(_hash(path)))
    archive = None
    marker = Path(sys.prefix) / "pilot-install.json"
    if marker.is_file():
        archive = json.loads(marker.read_bytes()).get("sha256")
    else:
        try:
            origin = metadata.distribution("headless-harness").read_text("direct_url.json")
        except metadata.PackageNotFoundError:
            origin = None
        if origin:
            archive = json.loads(origin).get("archive_info", {}).get("hashes", {}).get("sha256")
    return [__version__, archive, installed.hexdigest()]


def _fixture(directory, model, effort, mode):
    home = directory / "home"
    worktree = directory / "workspace"
    home.mkdir(mode=0o700)
    worktree.mkdir(mode=0o700)
    env = {
        "HOME": str(home),
        "CODEX_HOME": str(home),
        "TMPDIR": str(directory),
        "PATH": "/usr/bin:/bin",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "OTEL_SDK_DISABLED": "true",
    }
    # No credentials, upstream provider, interactive input or assistant turn.
    (home / "config.toml").write_text(
        'model_provider="local_probe"\n[model_providers.local_probe]\n'
        'name="local_probe"\nbase_url="http://127.0.0.1:1/v1"\nwire_api="responses"\n'
        + "[projects."
        + json.dumps(str(worktree))
        + ']\ntrust_level="trusted"\n'
    )
    development = mode == "development"
    if development:
        from .development import prepare_scratch

        subprocess.run(
            ["/usr/bin/git", "init", "-q", "--template=", str(worktree)],
            env=env,
            check=True,
            timeout=4,
            stdin=subprocess.DEVNULL,
        )
        prepare_scratch(worktree)
    policy = RootPermissions.for_generation(
        worktree,
        {"lineage": "probe", "epoch": 1},
        {"managed_workspace_write": mode != "read-only"},
        control_dirs=(worktree / ".git",),
        development=development,
    )
    params = {"model": model, "config": {"model_reasoning_effort": effort}}
    return worktree, env, policy, params


def _capsule(path, digest=None):
    # Only synthetic rollouts from a private probe home enter this cache.
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        st = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.getuid()
            or st.st_nlink != 1
            or st.st_size > 1024 * 1024
        ):
            raise Incompatible("The disposable Codex storage sample is invalid.")
        data = stream.read(1024 * 1024 + 1)
    if len(data) != st.st_size or (digest and hashlib.sha256(data).hexdigest() != digest):
        raise Incompatible("The disposable Codex storage sample changed.")
    return data


def _resume_sample(native, params, saved_provider):
    try:
        result = native._request("thread/resume", params)
    except ManagedRPCError as error:
        if not saved_provider or error.missing_saved_provider != saved_provider:
            raise
        # Keep the saved identity, but use only inert local settings on the disposable copy.
        provider = {
            "name": saved_provider,
            "wire_api": "responses",
            "base_url": "http://127.0.0.1:1/v1",
        }
        config = {**params["config"], "model_providers": {saved_provider: provider}}
        result = native._request("thread/resume", {**params, "config": config})
    if saved_provider and result.get("modelProvider") != saved_provider:
        raise Incompatible("Copied-rollout resume did not preserve the original model provider.")
    return result


def _roundtrip(directory, source, candidate, model, effort, mode, operations=(), sample=None):
    worktree, env, policy, params = _fixture(directory, model, effort, mode)
    thread = sample["thread"] if sample else None
    resume_path = None
    saved_provider = None
    if sample:
        header = json.loads(
            sample["header"] if "path" in sample else sample["data"].split(b"\n", 1)[0]
        )
        if (
            not isinstance(header, dict)
            or header.get("type") != "session_meta"
            or not isinstance(header.get("payload"), dict)
            or header["payload"].get("id") != thread
            or not isinstance(header.get("timestamp"), str)
        ):
            raise Incompatible("Native sample and stored thread ID differ.")
        saved_provider = header["payload"].get("model_provider")
        if saved_provider is not None and (
            not isinstance(saved_provider, str)
            or not 0 < len(saved_provider) <= 256
            or not saved_provider.isprintable()
        ):
            raise Incompatible("Original rollout has an invalid model provider identity.")
        stamp = datetime.fromisoformat(header["timestamp"].replace("Z", "+00:00"))
        parent = Path(env["CODEX_HOME"]) / "sessions" / stamp.strftime("%Y/%m/%d")
        parent.mkdir(parents=True, mode=0o700)
        resume_path = parent / f"rollout-{stamp:%Y-%m-%dT%H-%M-%S}-{thread}.jsonl"
        if "path" in sample:
            sample["path"].replace(resume_path)
        else:
            resume_path.write_bytes(sample["data"])
    from .managed import TOOL_SPEC as mail_tool
    from .managed_graph import TOOL_SPEC as graph_tool
    from .managed_wait import TOOL_SPEC as wait_tool

    tools = [
        tool
        for name, tool in (("mail", mail_tool), ("graph", graph_tool), ("wait", wait_tool))
        if name in operations
    ]
    if tools:
        params["dynamicTools"] = tools
    features = (
        ("multi_agent_v2", "multi_agent_v2_dynamic_tools") if "child-tools" in operations else ()
    )
    step = "initialize"
    try:
        for exe in (candidate,) if sample else (source, candidate):
            step = "initialize" if thread is None else "reopen persisted native store"
            with ManagedTransport(
                str(exe), worktree, env=env, root_permissions=policy, settings=features
            ) as native:
                fixed = native._fixed_start(params)
                if thread is None:
                    step = "thread/start and effective " + mode + " policy"
                    result = native._request("thread/start", fixed)
                    native._accept_start(result, fixed)
                    thread = result["thread"]["id"]
                    step = "persist disposable thread"
                    native._request(
                        "thread/inject_items",
                        {
                            "threadId": thread,
                            "items": [
                                {
                                    "type": "message",
                                    "role": "user",
                                    "content": [
                                        {"type": "input_text", "text": "Harness storage check"}
                                    ],
                                }
                            ],
                        },
                    )
                else:
                    step = "thread/resume and effective " + mode + " policy"
                    native._resume_id = thread
                    resume_params = {**fixed, "threadId": thread}
                    if resume_path:
                        resume_params["path"] = str(resume_path)
                        resume_params["excludeTurns"] = True
                    result = _resume_sample(native, resume_params, saved_provider)
                    native._accept_start(result, fixed, resumed=True)
                    step = "thread/read original UUID"
                    view = native._request(
                        "thread/read", {"threadId": thread, "includeTurns": False}
                    )
                    if "child-inventory" in operations:
                        step = "list original direct children"
                        children = native._request(
                            "thread/list", {"parentThreadId": thread, "limit": 2}
                        )
                        if children.get("data") != [] or children.get("nextCursor"):
                            raise Incompatible("Fresh storage probe returned unexpected children.")
                        step = "read full original turn items"
                        turns = native._request(
                            "thread/turns/list",
                            {"threadId": thread, "limit": 1, "itemsView": "full"},
                        )
                        if not isinstance(turns.get("data"), list) or any(
                            t.get("itemsView") != "full" for t in turns["data"]
                        ):
                            raise Incompatible("Full turn history unsupported.")
                    if view.get("thread", {}).get("id") != thread:
                        raise Incompatible("Codex thread/read returned a different UUID.")
        # Generate a canary owned by the candidate for its *next* upgrade. This
        # also tests fresh startup when the source and candidate differ.
        step = "persist future-build storage canary"
        with ManagedTransport(
            str(candidate), worktree, env=env, root_permissions=policy, settings=features
        ) as native:
            fixed = native._fixed_start(params)
            result = native._request("thread/start", fixed)
            native._accept_start(result, fixed)
            canary = result["thread"]["id"]
            native._request(
                "thread/inject_items",
                {
                    "threadId": canary,
                    "items": [
                        {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": "Harness storage check"}],
                        }
                    ],
                },
            )
            path = Path(native._request("thread/read", {"threadId": canary})["thread"]["path"])
        if not path.resolve(strict=True).is_relative_to(Path(env["CODEX_HOME"]) / "sessions"):
            raise Incompatible("Unexpected disposable Codex storage path.")
        data = _capsule(path)
        if tools:
            step = "persist requested native dynamic tools"
            recorded = (
                json.loads(data.splitlines()[0]).get("payload", {}).get("dynamic_tools") or []
            )
            if not {t["name"] for t in tools}.issubset(t.get("name") for t in recorded):
                raise Incompatible("Native store omitted a requested dynamic tool.")
        return thread, canary, data
    except (ManagedTransportError, OSError, ValueError, subprocess.SubprocessError) as exc:
        native_code = getattr(exc, "code", None)
        which = source if thread is None else candidate
        reason = f" (native error {native_code})" if native_code is not None else ""
        if getattr(exc, "sandbox_setup_denied", False):
            reason += " (local sandbox setup denied)"
        raise Incompatible(f"{which} failed {step}{reason}: {exc}") from exc


def qualify(directory, build, spec, *, previous=None, development=False):
    """Serialize only identical checks. Failed or interrupted checks cannot publish a pass."""
    candidate = verify_entry(build)
    mode = (
        "development"
        if development
        else ("workspace-write" if spec.get("managed_workspace_write") else "read-only")
    )
    operations = ["root-identity", "effective-policy", "persist", "resume", "read"]
    if spec.get("slots"):
        operations.extend(("child-inventory", "full-turn-items"))
    operations.append("mail")
    if spec.get("managed_graph"):
        operations.append("graph")
    if spec.get("managed_wait_reviewer"):
        operations.append("wait")
    if (
        spec.get("managed_mail_handlers")
        or spec.get("managed_wait_reviewer")
        or spec.get("managed_startup_roles")
    ):
        operations.append("child-tools")
    basis = {
        "package": _package_identity(),
        "adapter": "codex-v1",
        "probe": 3,
        "operations": operations,
        "protocol": "app-server-stdio/experimental",
        "platform": platform.platform(),
        "candidate_sha256": build["entry_sha256"],
        "source_sha256": (previous or build)["entry_sha256"],
        "mode": mode,
        "model": spec["model"],
        "effort": spec["effort"],
    }
    key = store.fingerprint(store.encoded(basis))
    store.private_dir(directory)
    root = directory.parent.parent if directory.parent.name == "deployments" else directory
    store.private_dir(root)
    cache = root / "codex-compatibility"
    cache.mkdir(mode=0o700, exist_ok=True)
    store.private_dir(cache)
    receipt = cache / (key + ".json")
    with os.fdopen(
        os.open(cache / (key + ".lock"), os.O_NOFOLLOW | os.O_RDWR | os.O_CREAT, 0o600), "r+"
    ) as lock:
        deadline = time.monotonic() + 15
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Incompatible("The original Codex compatibility check is still running.")
                time.sleep(0.05)
        if receipt.exists():
            st = receipt.lstat()
            if (
                not stat.S_ISREG(st.st_mode)
                or st.st_uid != os.getuid()
                or st.st_mode & 0o077
                or st.st_size > 8192
            ):
                raise Incompatible("Codex compatibility receipt has unsafe ownership or contents.")
            data = json.loads(receipt.read_bytes())
            if data.get("basis") != basis or not _thread_uuid(data.get("thread")):
                raise Incompatible("Codex compatibility receipt requires reconciliation.")
            verify_entry(build)
            return key
        sample = None
        source = candidate

        def canary_path(digest):
            basis_key = {**basis, "candidate_sha256": digest, "source_sha256": digest}
            return cache / (store.fingerprint(store.encoded(basis_key)) + ".sample")

        if previous and previous.get("entry_sha256") != build["entry_sha256"]:
            try:
                source = verify_entry(previous)
            except Incompatible:
                saved = canary_path(previous["entry_sha256"])
                if not saved.is_file():
                    raise MissingStorageSample(
                        "The previous host has no disposable storage sample."
                    )
                meta = json.loads(_capsule(saved))
                digest = meta["sha256"]
                if not re.fullmatch(r"[0-9a-f]{64}", digest) or not _thread_uuid(meta["thread"]):
                    raise Incompatible("Invalid prior native storage sample identity.")
                sample = {
                    "thread": meta["thread"],
                    "data": _capsule(cache / (digest + ".jsonl"), digest),
                }
        with tempfile.TemporaryDirectory(dir=cache, prefix=".sample-") as tmp:
            thread, canary, data = _roundtrip(
                Path(tmp).resolve(),
                source,
                candidate,
                spec["model"],
                spec["effort"],
                mode,
                operations,
                sample,
            )
            verify_entry(build)
            if source != candidate:
                verify_entry(previous)
            digest = hashlib.sha256(data).hexdigest()
            body = Path(tmp) / "canary.jsonl"
            body.write_bytes(data)
            body.chmod(0o600)
            os.replace(body, cache / (digest + ".jsonl"))
            descriptor = Path(tmp) / "canary"
            descriptor.write_text(json.dumps({"sha256": digest, "thread": canary}))
            descriptor.chmod(0o600)
            os.replace(descriptor, canary_path(build["entry_sha256"]))
            temp = Path(tmp) / "receipt"
            with os.fdopen(os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
                json.dump({"basis": basis, "thread": thread}, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, receipt)
        return key


def check_opening(db, identity, thread):
    latest = db.execute(
        """SELECT seq,kind,detail FROM events WHERE lineage=? AND epoch=?
        AND kind IN ('codex-writer-opening','codex-writer-admitted') ORDER BY seq DESC LIMIT 1""",
        identity,
    ).fetchone()
    if latest and latest["kind"] == "codex-writer-opening":
        opening = json.loads(latest["detail"])
        row = db.execute(
            """SELECT detail FROM events WHERE lineage=? AND epoch=? AND seq>?
            AND kind='codex-writer-opening-refused' ORDER BY seq DESC LIMIT 1""",
            (*identity, latest["seq"]),
        ).fetchone()
        refusal = json.loads(row["detail"]) if row else {}
        historical = db.execute(
            "SELECT detail FROM events WHERE lineage=? AND epoch=? AND seq>? AND kind='codex-writer-opening-reconciled' ORDER BY seq DESC LIMIT 1",
            (*identity, latest["seq"]),
        ).fetchone()
        if historical:
            h = json.loads(historical[0])
            if (
                h.get("attempt") == opening.get("attempt")
                and h.get("thread") == thread
                and h.get("build") == opening.get("build")
                and h.get("opening") == latest["seq"]
                and isinstance(h.get("evidence_sha256"), str)
                and len(h["evidence_sha256"]) == 64
                and all(c in "0123456789abcdef" for c in h["evidence_sha256"])
                and "writer_pid" not in opening
            ):
                return latest
        if not (
            refusal.get("proof") in {"no-protected-write", "verified-family-restore"}
            and refusal.get("thread") == thread
            and refusal.get("attempt") == opening.get("attempt")
            and isinstance(opening.get("attempt"), str)
            and type(refusal.get("selected_revision")) is int
            and refusal["selected_revision"] == opening.get("domain_revision")
            and (
                (
                    type(refusal.get("desired_revision")) is int
                    and refusal["desired_revision"] > refusal["selected_revision"]
                )
                or (
                    (refusal.get("frontend_stop") or {}).get("reason")
                    in {"exit-before-connect", "timeout-before-connect"}
                    and type(refusal["frontend_stop"].get("pid")) is int
                    and type(refusal["frontend_stop"].get("exit_code")) is int
                    and type(opening.get("writer_pid")) is int
                    and refusal.get("writer_pid") == opening["writer_pid"]
                    and opening.get("thread") == thread
                    and refusal.get("build") == opening.get("build")
                )
                or (
                    refusal.get("preference_refusal") in {"model/list", "permissions"}
                    and refusal["proof"] == "no-protected-write"
                    and refusal.get("desired_revision") is None
                )
            )
        ):
            raise store.UnresolvedEffect(
                "The previous writer opening is unconfirmed. Reconcile its original attempt."
            )
    return latest


def resume_origin(deployment, original, spec):
    identity = (original.lineage, original.epoch)
    with store.connect(deployment.directory, deployment.id, readonly=True) as db:
        endpoint = db.execute(
            "SELECT endpoint FROM generations WHERE lineage=? AND epoch=? AND native_thread=?",
            (*identity, original.thread),
        ).fetchone()
        if not endpoint or endpoint["endpoint"] != "managed-mail:disconnected":
            raise store.StateConflict(
                "Reattach the current writer or reconcile its original endpoint before cold resume."
            )
        latest = check_opening(db, identity, original.thread)
        if db.execute(
            "SELECT 1 FROM jobs WHERE lineage=? AND epoch=? AND mode='session-local' AND (state IN ('running','unknown') OR needs_inspection=1)",
            identity,
        ).fetchone():
            raise store.StateConflict(
                "The original process owns a session-local job awaiting inspection."
            )
        if (
            db.execute(
                "SELECT 1 FROM effects WHERE lineage=? AND epoch=? AND status='unknown'", identity
            ).fetchone()
            or db.execute(
                "SELECT 1 FROM waits WHERE lineage=? AND epoch=? AND phase!='closed'", identity
            ).fetchone()
        ):
            raise store.UnresolvedEffect(
                "Reconcile the original generation's pending operation before reconnect."
            )
        if (
            db.execute(
                "SELECT 1 FROM child_slots WHERE lineage=? AND epoch=? AND state='spawn-unknown'",
                identity,
            ).fetchone()
            or db.execute(
                """SELECT 1 FROM job_operations o JOIN jobs j ON j.id=o.job
            WHERE j.lineage=? AND o.epoch=? AND o.outcome='unknown'""",
                identity,
            ).fetchone()
        ):
            raise store.UnresolvedEffect(
                "Reconcile the original child or controller operation before reconnect."
            )
    return json.loads(latest["detail"])["build"] if latest else spec.get("provider_build")


def explain(error, prior):
    if prior and prior.get("entry"):
        try:
            retained = verify_entry(prior)
        except (OSError, ValueError):
            return f"{error} The previous Codex executable is unavailable."
        return f"{error} Retained Codex {prior.get('version')} is available at {retained}."
    return str(error)


def saved_writer(db, row):
    latest = db.execute(
        """SELECT detail FROM events WHERE lineage=? AND epoch=? AND kind='codex-writer-admitted'
        ORDER BY seq DESC LIMIT 1""",
        (row["lineage"], row["epoch"]),
    ).fetchone()
    return (
        json.loads(latest["detail"])["build"]
        if latest
        else (row["spec"] or {}).get("provider_build")
    )


def retained_writer(db, row, installed):
    """Prefer the most recent verified executable still present for this generation."""
    if os.environ.get("HARNESS_CODEX_EXECUTABLE") is not None:
        return None
    rows = db.execute(
        """SELECT detail FROM events WHERE lineage=? AND epoch=? AND kind='codex-writer-admitted'
        ORDER BY seq DESC""",
        (row["lineage"], row["epoch"]),
    )
    from itertools import chain

    seen = {installed.get("entry_sha256")}
    for build in chain(
        (json.loads(r["detail"])["build"] for r in rows),
        [(row["spec"] or {}).get("provider_build")],
    ):
        if not build or build.get("entry_sha256") in seen:
            continue
        try:
            verify_entry(build)
        except (Incompatible, OSError):
            continue
        return build
    return None


def choose(
    directory,
    build,
    spec,
    original,
    prior,
    *,
    development,
    allowed_fallback,
    retained_reason=None,
    network_domains=False,
):
    """Select once under the seat lock; real native data is still unopened."""
    from . import codex_downgrade, domains

    copied = False
    reason = retained_reason
    selected = build
    mode = (
        "development"
        if development
        else ("workspace-write" if spec.get("managed_workspace_write") else "read-only")
    )
    try:
        if network_domains:
            domains.verify_backend(build)
        try:
            receipt = qualify(directory, build, spec, previous=prior, development=development)
        except MissingStorageSample:
            if not original:
                raise Incompatible("Original native thread evidence is required.")
            receipt = qualify(directory, build, spec, development=development)
            codex_downgrade.verify(build, spec, mode, original.thread, directory=directory)
            copied = True
    except Incompatible as error:
        if (
            not original
            or not allowed_fallback
            or allowed_fallback == build
            or os.environ.get("HARNESS_CODEX_EXECUTABLE") is not None
        ):
            raise
        selected = allowed_fallback
        reason = str(error)
        try:
            if network_domains:
                domains.verify_backend(selected)
            receipt = qualify(directory, selected, spec, development=development)
        except Incompatible as retained_error:
            raise Incompatible(f"{reason}. Retained host: {retained_error}") from retained_error
    if original and not prior:
        codex_downgrade.verify(selected, spec, mode, original.thread, directory=directory)
    if original and prior and not copied:

        def release(value):
            matched = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", value or "")
            return tuple(map(int, matched.groups())) if matched else ()

        target_version = release(selected.get("version"))
        last_version = release(prior.get("version"))
        different = selected.get("entry_sha256") != prior.get("entry_sha256")
        if reason or (
            different and (not target_version or not last_version or target_version <= last_version)
        ):
            codex_downgrade.verify(selected, spec, mode, original.thread, directory=directory)
    return selected, receipt, reason
