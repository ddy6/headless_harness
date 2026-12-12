"""Reconcile a historical opening from an operator-pinned, independent before/after witness."""

import hashlib
import json
import os
import re
import sqlite3
import stat
import uuid
import zipfile
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path

from . import codex_downgrade, discovery, graph, managed, store, terminal_open


def _require(ok, fact):
    if not ok:
        raise store.UnresolvedEffect("Cannot reconcile the original opening: " + fact + ".")


def _frontier(actor, root):
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve(strict=True)
    thread = actor["id"]
    with codex_downgrade._open_rollout(home, thread) as (stream, size):
        meta = json.loads(stream.readline(codex_downgrade._MAX_CONTEXT_RECORD + 1))
        _require(
            meta.get("type") == "session_meta" and meta["payload"]["id"] == thread,
            "native identity changed",
        )
        if thread != root:
            _require(
                meta["payload"]["source"]["subagent"]["thread_spawn"]["parent_thread_id"] == root,
                "child parent changed",
            )
        for event in codex_downgrade._events_from_end(stream, stream.tell(), size):
            payload = event.get("payload") or {}
            if event["type"] == "event_msg" and payload.get("type") in (
                "task_started",
                "task_complete",
                "turn_aborted",
            ):
                _require(
                    {
                        "type": payload["type"],
                        "turn_id": payload.get("turn_id"),
                        "timestamp": event.get("timestamp"),
                    }
                    == actor["boundary"]
                    and payload["type"] == "task_complete",
                    "native turn frontier changed",
                )
                break
        else:
            _require(False, "missing settled native turn")
    context = codex_downgrade.saved_context(thread)
    fields = (
        "turn_id",
        "model",
        "effort",
        "service_tier",
        "serviceTier",
        "approvals_reviewer",
        "active_permission_profile",
    )
    _require(
        {"turn_id", "model", "effort", "active_permission_profile"}
        <= actor["context"].keys()
        <= set(fields)
        and {k: context.get(k) for k in actor["context"]} == actor["context"]
        and context["turn_id"] == actor["boundary"]["turn_id"],
        "native settings frontier changed",
    )


def _process_identity(value, pid):
    prefix = f"pid:{pid}:"
    if not isinstance(value, str) or not value.startswith(prefix):
        return False
    suffix = value[len(prefix) :]
    try:
        ident = uuid.UUID(suffix)
    except ValueError:
        return False
    return str(ident) == suffix and ident.int != 0


def _stock_prompt(packet, version):
    prompt = packet["closed"]["stock_optional_update"]
    installed, offered = prompt["installed"], prompt["offered"]
    _require(
        all(
            prompt.get(k) is False for k in ("skip_sent", "model_input_sent", "admission_turn_sent")
        )
        and installed == version
        and all(
            isinstance(v, str) and re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", v)
            for v in (installed, offered)
        )
        and tuple(map(int, installed.split("."))) < tuple(map(int, offered.split("."))),
        "unknown frontend activity or invalid update versions",
    )
    heading = f"Update available · {installed} → {offered}"
    visible = prompt["visible"]
    _require(
        visible == heading + "; esc skip"
        or visible
        == [heading, "2. Skip", "3. Skip until next version", "enter continue · esc skip"],
        "missing or contradictory stock update observation",
    )
    return visible


def _prompt_processes(packet, lineage, epoch, thread, witness, proof, worker):
    before = packet["before"]
    # A quiet ledger alone cannot say which native calls a historical writer sent.
    # Join the independently observed stock prompt to this worker and original opening.
    observed = packet.get("updater") or {}
    calls = packet.get("native_calls") or {}
    visible = _stock_prompt(packet, packet["intent"]["preview"]["candidate_build"]["version"])
    _require(
        observed.get("stock_lines") == visible
        and observed.get("root") == [lineage, epoch, thread]
        and observed.get("events_while_prompt", [])[-1:] == [witness]
        and observed.get("worker", {}).get("token") == proof["token"]
        and str(observed["worker"].get("pid")) == str(worker["pid"])
        and isinstance(proof["tty"], str)
        and proof["tty"]
        and observed["worker"]["tty"] == worker["tty"] == proof["tty"],
        "missing attributable preconnection witness",
    )
    pid = calls.get("physical_server_pid")
    frontend = calls.get("physical_frontend_pid")
    physical = observed["physical"]
    preview = packet["intent"]["preview"]
    _require(
        physical == {"server": [pid], "frontend": [frontend]}
        and all(
            type(p) is int and p > 1
            for p in (pid, frontend, *physical["server"], *physical["frontend"])
        )
        and len({pid, frontend, int(worker["pid"]), int(worker["server_pid"])}) == 4
        and packet["closed"]["state"]["original_worker"] == worker
        and calls["worker_pid"] == int(worker["pid"])
        and calls["both_direct_children"] is True
        and calls["frontend_resume_root"] == thread
        and calls["frontend_worktree"] == preview["worktree"]
        and calls["entry_sha256"] == preview["candidate_build"]["entry_sha256"]
        and _process_identity(calls["native_process_uuid"], pid),
        "missing or ambiguous original frontend or server",
    )
    counts = calls.get("request_counts", {})
    _require(
        isinstance(counts, dict)
        and counts.get("initialize") == 1
        and all(type(n) is int and n > 0 for n in counts.values())
        and set(counts)
        <= {
            "initialize",
            "config/read",
            "configRequirements/read",
            "model/list",
            "thread/list",
            "thread/read",
            "thread/turns/list",
            "thread/resume",
        },
        "unverified or non-restoration native work",
    )
    # A set of actor IDs hides a missing reply when an actor was restored twice.
    # Require a full request inventory and exactly one idle outcome per restore.
    headers = calls["request_headers"]
    _require(
        isinstance(headers, list)
        and Counter(h["method"] for h in headers) == counts
        and headers[0]["method"] == "initialize"
        and all(
            type(h["connection"]) is int
            and h["connection"] == 0
            and type(h["request"]) is int
            and h["request"] == n
            for n, h in enumerate(headers, 1)
        ),
        "incomplete original request inventory",
    )
    requests = {h["request"]: h["thread"] for h in headers if h["method"] == "thread/resume"}
    restored = calls["original_thread_resumes"]
    family = before["native"]
    _require(
        isinstance(restored, list)
        and len(restored) == len(requests)
        and {r["request"] for r in restored} == requests.keys()
        and (not requests or set(requests.values()) == {a["id"] for a in family.values()})
        and all(
            type(r["connection"]) is int
            and r["connection"] == 0
            and type(r["request"]) is int
            and r["thread"] == requests[r["request"]] == family[r["actor"]]["id"]
            and r["active_turn_present"] is False
            and r["active_turn_id"] == r["active_turn_status"] == "None"
            for r in restored
        ),
        "missing settled original-family restore evidence",
    )
    return [frontend, pid]


def _legacy_trace(trace, root, child):
    # This receiver checks the idle original root synchronously before restoring
    # its sole reviewer. A quiet ledger or missing reply alone cannot prove it.
    headers = trace["request_headers"]
    methods = [
        "initialize",
        "config/read",
        "configRequirements/read",
        "model/list",
        "thread/list",
        "thread/turns/list",
        "thread/turns/list",
        "thread/read",
        "thread/resume",
        "thread/turns/list",
        "thread/read",
        "thread/resume",
        "thread/list",
    ]
    _require(
        [h["method"] for h in headers] == methods
        and [h["request"] for h in headers] == list(range(1, 14))
        and all(h["connection"] == 0 and type(h["row"]) is int for h in headers)
        and all(a["row"] < b["row"] for a, b in zip(headers, headers[1:]))
        and trace["actual_raw_root_reply_captured"] is False,
        "unknown or incomplete legacy restore sequence",
    )
    tags = trace["observed_root_spans"]
    _require(
        tags
        and all(t["thread"] == root and t["connection"] == 0 and t["request"] == 9 for t in tags)
        and any(headers[8]["row"] < t["row"] < headers[9]["row"] for t in tags),
        "missing original root resume span",
    )
    replies = trace["observed_resume_responses"]
    _require(len(replies) == 1, "unexpected native resume outcomes")
    reply = replies[0]
    _require(
        reply["connection"] == 0
        and reply["thread"] == child
        and reply["request"] == 12
        and headers[11]["row"] < reply["row"] < headers[12]["row"]
        and (reply["active_turn_present"] is False or reply["active_turn_present"] == "false")
        and reply["active_turn_id"] == reply["active_turn_status"] == "None",
        "original reviewer did not complete its idle restore",
    )


def _q173_processes(packet, witness, proof, build):
    """Only Q173's synchronous single-reviewer legacy restore has this witness."""
    trace = packet["qualified_receiver"]
    wheel = Path(trace["wheel"])
    _require(
        wheel.suffix == ".whl"
        and wheel.stat().st_size == 293961
        and hashlib.sha256(wheel.read_bytes()).hexdigest()
        == trace["qualified_prior"]
        == "42f0fcfd777f2f3ec2456d86c70d4fbf77319630d07fcb12ed926834c73f2a04",
        "unqualified historical receiver",
    )
    before, settled, intent = (packet[k] for k in ("before", "settled", "intent"))
    selected = Path(trace["installed_cli"]).resolve(strict=True)
    for snapshot in (before, settled, packet["closed"]["state"]):
        if "selected_path" in snapshot:
            _require(
                Path(snapshot["selected_path"]).resolve(strict=True) == selected,
                "original Harness installation differs",
            )
    sites = list(selected.parent.parent.glob("lib/python*/site-packages/harness"))
    _require(
        selected.name == "harness" and len(sites) == 1, "unknown original Harness installation"
    )
    with zipfile.ZipFile(wheel) as archive:
        for name in (
            "managed.py",
            "managed_bootstrap.py",
            "managed_transport.py",
            "managed_policy.py",
        ):
            _require(
                (sites[0] / name).read_bytes() == archive.read("harness/" + name),
                "changed receiver module",
            )

    family = before["native"]
    _require(set(family) == {"root", "reviewer"}, "unsupported historical family")
    root, child = family["root"]["id"], family["reviewer"]["id"]
    live, worker = trace["physical"], settled["original_worker"]
    server, frontend = live["server"], live["frontend"]
    _require(
        trace["settled_journal"] == packet["closed"]["events"]
        and trace["settled_journal"][-1] == witness
        and trace["observed_before"] == before["last_admission"]
        and trace["original_root"] == live["frontend_resume_root"] == root
        and trace["original_reviewer"] == child
        and live["frontend_worktree"] == intent["preview"]["worktree"]
        and trace["worker_token"] == proof["token"]
        and trace["worker_tty"] == worker["tty"] == proof["tty"]
        and str(live["worker"]) == str(worker["pid"])
        and live["both_direct_children"] is True
        and all(type(pid) is int and pid > 1 for pid in (server, frontend, live["worker"]))
        and len({server, frontend, live["worker"], int(worker["server_pid"])}) == 4
        and _process_identity(trace["native_process_uuid"], server)
        and datetime.fromisoformat(intent["before"])
        <= datetime.fromisoformat(live["at"])
        <= datetime.fromisoformat(settled["as_of"])
        and live["physical_path"] == build["entry"]
        and build["version"] == "0.175.0"
        and live["sha256"]
        == build["entry_sha256"]
        == "6cfdeff82cf52e5495ccb87d4a319c212f8e1f547c80eb085fba5845598a28b8"
        and before["last_admission"]["native_build"]
        == {k: build[k] for k in ("version", "entry_sha256")},
        "original opening, build or worker attribution differs",
    )
    _legacy_trace(trace, root, child)
    _stock_prompt(packet, build["version"])
    return [frontend, server]


def _verify(db, dep, repo, alias, packet):
    before, settled, closed, intent = (packet[k] for k in ("before", "settled", "closed", "intent"))
    current = closed["state"]
    times = [
        datetime.fromisoformat(t)
        for t in (before["as_of"], intent["before"], settled["as_of"], current["as_of"])
    ]
    _require(
        all(t.tzinfo is not None for t in times) and times == sorted(times) and times[1] < times[2],
        "evidence timing is inconsistent",
    )
    seat = before["seat"]
    lineage, epoch, thread = seat["lineage"], seat["epoch"], seat["native_thread"]
    for item in (before, settled, current):
        _require(
            item["deployment"] == dep.id
            and item["seat"] == seat
            and seat["alias"] == alias
            and seat["phase"] == "active"
            and seat["binding"] == "verified"
            and seat["mail_channel"] == "disconnected"
            and seat["unresolved_effect_count"] == 0,
            "generation or owner differs",
        )
        _require(
            item["ledger"] == {"jobs": {}, "waits": {}, "effects": {}, "outstanding_claims": 0}
            and item["jobs"] == 0
            and item["saved"] == before["saved"]
            and item["last_admission"] == before["last_admission"],
            "work or preferences differ",
        )
        _require(
            item["native"] == before["native"]
            and item["original_worker"]["finished"] is True
            and item["original_pids_now"] == []
            and item["tmux"]["matching_client_ttys"] == []
            and item["tmux"]["exit"] == 1
            and "no server running" in item["tmux"]["diagnostic"],
            "worker or family uncertain",
        )
    r = db.execute(
        "SELECT g.worktree,g.native_thread,g.endpoint FROM generations g JOIN lineages l ON l.id=g.lineage AND l.epoch=g.epoch WHERE g.lineage=? AND g.epoch=? AND l.retired=0 AND l.alias=? AND g.phase='active'",
        (lineage, epoch, alias),
    ).fetchone()
    _require(
        r and list(r) == [str(repo.worktree), thread, managed.DISCONNECTED],
        "original generation is no longer disconnected",
    )
    witness = closed["events"][-1]
    row = db.execute(
        "SELECT seq,kind,detail FROM events WHERE lineage=? AND epoch=? ORDER BY seq DESC LIMIT 1",
        (lineage, epoch),
    ).fetchone()
    _require(
        row
        and row["kind"] == witness["kind"] == "codex-writer-opening"
        and row["seq"] == witness["seq"],
        "newer work or missing opening",
    )
    opening = json.loads(row["detail"])
    _require(
        opening.get("attempt")
        and opening["attempt"] == witness["attempt"]
        and "writer_pid" not in opening,
        "opening attempt changed or already has modern ownership",
    )
    preview = intent["preview"]
    _require(
        preview["generation"] == [lineage, epoch, thread]
        and preview["action"] == "resume"
        and preview["worktree"] == str(repo.worktree)
        and preview["alias"] == alias
        and preview["deployment"] == dep.id
        and preview["candidate_build"] == opening["build"],
        "original build or intent differs",
    )
    admission = db.execute(
        "SELECT seq,detail FROM events WHERE lineage=? AND epoch=? AND kind='codex-writer-admitted' ORDER BY seq DESC LIMIT 1",
        (lineage, epoch),
    ).fetchone()
    _require(
        admission
        and admission["seq"] == before["last_admission"]["event"]
        and json.loads(admission["detail"])["thread"] == thread,
        "admission changed",
    )
    journal = db.execute(
        "SELECT seq,kind,detail FROM events WHERE lineage=? AND epoch=? AND seq>=? ORDER BY seq",
        (lineage, epoch, admission["seq"]),
    ).fetchall()
    recorded = [(e["seq"], e["kind"], json.loads(e["detail"]).get("attempt")) for e in journal]
    supplied = [
        (e["seq"], e["kind"], e.get("attempt"))
        for e in closed["events"]
        if e["seq"] >= admission["seq"]
    ]
    _require(
        recorded == supplied
        and len(journal) >= 3
        and [e["kind"] for e in journal[-2:]] == ["managed-disconnected", "codex-writer-opening"]
        and all(
            e["kind"]
            in (
                "managed-role-title",
                "terminal-preference-thread",
                "terminal-preference-turn",
                "terminal-preference-default",
                "terminal-preference-permission",
            )
            for e in journal[1:-2]
        ),
        "intervening work or unmatched original journal",
    )
    # Capture the exact worker that stopped during this attempt, rather than a later retry.
    worker = settled["original_worker"]
    token = worker["session"].rsplit("-", 1)[-1]
    _require(re.fullmatch(r"[0-9a-f]{12}", token), "invalid original worker session")
    directory = terminal_open._paths(dep, alias, create=False)
    candidates = list(directory.glob(token + "*.worker")) if directory else []
    _require(len(candidates) == 1, "missing unique original worker receipt")
    proof = terminal_open._read(candidates[0])
    _require(
        proof
        and proof.get("finished") is True
        and proof.get("token") == candidates[0].stem
        and str(proof["pid"]) == str(worker["pid"])
        and not proof.get("writer")
        and worker["session"]
        == "harness-" + store.fingerprint(alias)[:12] + "-" + proof["token"][:12],
        "original worker was admitted or its receipt differs",
    )
    if "qualified_receiver" in packet:
        _require("native_calls" not in packet and "updater" not in packet, "mixed proof types")
        specrow = db.execute(
            "SELECT s.spec FROM launch_specs s JOIN launch_intents i ON s.intent=i.id "
            "WHERE i.lineage=? AND i.epoch=? AND i.phase='adopted'",
            (lineage, epoch),
        ).fetchall()
        _require(len(specrow) == 1, "missing original launch specification")
        spec = json.loads(specrow[0][0])
        startup = {
            k: v["count"]
            for k, v in spec.get("slots", {}).items()
            if v.get("activation") == "startup"
        }
        _require(
            not spec.get("managed_startup_roles") and startup == {"reviewer": 1},
            "original writer did not use the qualified legacy path",
        )
        processes = _q173_processes(packet, witness, proof, opening["build"])
        evidence_kind = "q173-validated-root-and-observed-child"
    else:
        processes = _prompt_processes(packet, lineage, epoch, thread, witness, proof, worker)
        evidence_kind = "direct-native-witness"
    for extra_pid in processes:
        _require(type(extra_pid) is int and extra_pid > 1, "invalid frontend or native PID")
        try:
            os.kill(extra_pid, 0)
        except ProcessLookupError:
            continue
        _require(False, "native frontend or server is still present")
    for pid in (worker["pid"], worker["server_pid"]):
        _require(str(pid).isdigit() and int(pid) > 1, "invalid process identity")
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            continue
        _require(False, "original process may still exist")
    state = graph.cursor(dep.directory)
    current_graph = state.get("current") or {}
    _require(
        current_graph.get("seat") != alias
        or current_graph.get("phase") not in ("reserved", "delivered", "unknown", "denied"),
        "graph delivery requires separate reconciliation",
    )
    for table in ("jobs", "waits", "effects"):
        _require(
            not db.execute(
                f"SELECT 1 FROM {table} WHERE lineage=? AND epoch=? LIMIT 1", (lineage, epoch)
            ).fetchone(),
            "work ledger changed",
        )
    _require(
        not db.execute(
            "SELECT 1 FROM claims WHERE parent=? AND epoch=? AND acked IS NULL", (lineage, epoch)
        ).fetchone(),
        "outstanding mail claim",
    )
    _require(
        not db.execute(
            "SELECT 1 FROM child_slots WHERE lineage=? AND epoch=? AND state='spawn-unknown'",
            (lineage, epoch),
        ).fetchone(),
        "uncertain child",
    )
    family = before["native"]
    _require(family["root"]["id"] == thread, "missing original root")
    ids = {a["id"] for a in family.values()}
    bound = {
        r[0]
        for r in db.execute(
            "SELECT child FROM child_bindings WHERE lineage=? AND epoch=? AND parent=?",
            (lineage, epoch, thread),
        )
    }
    _require(bound <= ids and len(ids) == len(family), "missing bound actor")
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve(strict=True)
    indices = list(home.glob("state_*.sqlite"))
    _require(len(indices) == 1, "unrecognized native index")
    with closing(codex_downgrade._read_db(indices[0])) as native:
        children = {
            r[0]
            for r in native.execute(
                "SELECT child_thread_id FROM thread_spawn_edges WHERE parent_thread_id=? AND status='open'",
                (thread,),
            )
        }
        _require(children == ids - {thread}, "unaccounted or missing native child")
        for actor in ids:
            item = native.execute("SELECT archived FROM threads WHERE id=?", (actor,)).fetchone()
            _require(item == (0,), "missing or archived original actor")
    for actor in family.values():
        _require(
            actor["archived"] is False and (actor["id"] == thread or actor.get("parent") == thread),
            "changed actor",
        )
        _frontier(actor, thread)
    return (
        lineage,
        epoch,
        dict(
            opening=row["seq"],
            attempt=opening["attempt"],
            thread=thread,
            build=opening["build"],
            writer_pid=worker["pid"],
            proof_kind=evidence_kind,
            family=sorted(ids),
        ),
    )


def _unique_fields(pairs):
    record = dict(pairs)
    _require(len(record) == len(pairs), "duplicate fields in original evidence")
    return record


def reconcile(repo, alias, path, digest, apply):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
        info = os.fstat(source.fileno())
        _require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and info.st_nlink == 1
            and info.st_mode & 0o077 == 0,
            "use an owner-private regular evidence file",
        )
        data = source.read(1024 * 1024 + 1)
    _require(
        len(data) <= 1024 * 1024 and hashlib.sha256(data).hexdigest() == digest,
        "independent evidence digest mismatch",
    )
    dep = discovery.deployment_for(repo)
    _require(dep is not None, "unregistered repository")
    try:
        packet = json.loads(data, object_pairs_hook=_unique_fields)
        lineage = str(uuid.UUID(packet["before"]["seat"]["lineage"]))
        with (
            managed.seat_lock(dep.directory, lineage),
            store.connect(dep.directory, dep.id) as db,
            store.transaction(db),
        ):
            _, epoch, detail = _verify(db, dep, repo, alias, packet)
            detail.update(
                evidence_sha256=digest,
                operator_uid=os.getuid(),
                source="independent-operator-witness",
            )
            if apply:
                store.event(db, "codex-writer-opening-reconciled", lineage, epoch, detail)
    except (store.StateConflict, store.UnresolvedEffect):
        raise
    except (
        KeyError,
        TypeError,
        IndexError,
        OSError,
        sqlite3.Error,
        ValueError,
        AttributeError,
        zipfile.BadZipFile,
        OverflowError,
        RecursionError,
    ) as exc:
        raise store.UnresolvedEffect(
            "Independent original-opening evidence is incomplete or unavailable."
        ) from exc
    return {"state": "reconciled" if apply else "verified", "seat": alias, **detail}
