"""Operator-owned future-launch defaults for an exact repository and seat."""

import json
import re
import secrets
import time
from urllib.parse import urlsplit

from . import config, development, discovery, domains, host, presence, store
from .dashboard_config import _current
from .development import require_host, target_identity

MODES = ("read-only", "workspace-write", "development", "git-sync")
HOSTS = ("github.com", "api.github.com")
SAVED = "repository-access-saved"
PREVIEW = "repository-access-preview"
USED = "repository-access-consumed"


def selected(db, tree, alias, *, before=None):
    row = db.execute(
        "SELECT detail FROM events WHERE kind=? AND json_extract(detail,'$.seat')=? "
        "AND json_extract(detail,'$.worktree')=? AND (? IS NULL OR seq < ?) "
        "ORDER BY seq DESC LIMIT 1",
        (SAVED, alias, str(tree), before, before),
    ).fetchone()
    return json.loads(row[0]) if row else {"revision": 0, "default": None}


def _route(value):
    # Display only transport and hostname. URLs may contain credentials in any component.
    if "://" in value:
        try:
            url = urlsplit(value)
            protocol, hostname = url.scheme.lower(), url.hostname
            port = url.port
        except ValueError:
            protocol, hostname, port = "unknown", None, None
    else:
        match = re.fullmatch(r"(?:[^/@:]+@)?([A-Za-z0-9.-]+):.+", value)
        protocol, hostname, port = (
            ("ssh", match[1].lower(), None) if match else ("local", None, None)
        )
    if hostname and not re.fullmatch(r"[A-Za-z0-9.-]+", hostname):
        hostname = None
    return {
        "transport": protocol,
        "host": hostname,
        "port": port,
        "github_https": protocol == "https" and hostname == "github.com" and port in (None, 443),
    }


def topology(repo):
    remotes = {}
    for remote in discovery._git(repo.worktree, "remote").stdout.decode().splitlines():
        if not re.fullmatch(r"[A-Za-z0-9_.][A-Za-z0-9_.-]*", remote):
            raise store.StateConflict("Unsupported remote name in this checkout.")
        remotes[remote] = {}
        for op, extra in (("fetch", []), ("push", ["--push"])):
            raw = discovery._git(
                repo.worktree, "remote", "get-url", *extra, "--all", "--", remote
            ).stdout
            remotes[remote][op] = [_route(value) for value in raw.decode().splitlines()]
    return {
        "common_directory": str(repo.common_dir),
        "worktrees": [str(p) for p in repo.worktrees],
        "remotes": remotes,
    }


def _identity(repo, seat):
    files, _ = _current(repo)
    manifest = config.compile_portable(files, project=repo.worktree)[0]
    if seat not in manifest["roots"]:
        raise store.StateConflict("Choose a configured root in this worktree.")
    root = manifest["roots"][seat]
    target = discovery.discover((repo.worktree / root["worktree"]).resolve(strict=True))
    if (
        target.worktree != (repo.worktree / root["worktree"]).resolve()
        or target.common_dir != repo.common_dir
    ):
        raise store.StateConflict("The configured seat targets a different repository.")
    return target, {
        "checkout": target_identity(target),
        "configuration": target_identity(repo),
        "role": root["role_revision"],
        "team": manifest["team"],
        "provider": config.seat_provider(files, seat)[0],
    }


def inspect(repo, seat):
    repo = discovery.for_seat(repo, seat)
    dep, key = domains.target(repo)
    target, identity = _identity(repo, seat)
    with store.connect(dep.directory, dep.id, readonly=True) as db:
        saved = selected(db, repo.worktree, seat)
        active = next((r for r in store.seats(db) if r["alias"] == seat), None)
        observed = None
        if active:
            last = store.writer_admission(db, active["lineage"], active["epoch"])
            connected = bool(
                last
                and last.get("endpoint") == active["endpoint"]
                and presence.writer_connected(dep.id, active)
            )
            from .terminal_settings import report as terminal_report

            preferences = (
                terminal_report(db, active["lineage"], active["epoch"], active["native_thread"])
                if active["native_thread"]
                else {}
            )
            request = development.latest(db, active["lineage"], active["epoch"]) or {}
            observed = {
                "requested_access": request.get("repository_access"),
                "adoption_pending": bool(
                    request.get("repository_access")
                    and request["repository_access"] != last.get("repository_access")
                )
                or (preferences.get("permission") or {}).get("state") == "pending",
                "permission_selection": preferences.get("permission"),
                "generation": [active["lineage"], active["epoch"], active["native_thread"]],
                "connected": connected,
                "build": last.get("build"),
                "last_verified_profile": json.loads(active["policy"] or "{}").get("profile"),
                "last_admitted_revision": last.get("repository_access_revision"),
                "admitted_access": last.get("repository_access"),
                "last_admitted_permission": active["policy"] and json.loads(active["policy"]),
            }
        team = domains.desired(db)
        actors = domains._actors(db, dep, team["revision"]) if active else []
    if dep.directory.resolve().is_relative_to(target.worktree):
        raise store.StateConflict("Private permission state must be outside the selected checkout.")
    if observed:
        for actor in actors:
            belongs_to_root = actor["actor"] == observed["generation"][2]
            actor["seat_default_applies"] = belongs_to_root
            actor["last_admitted_seat_revision"] = (
                observed["last_admitted_revision"] if belongs_to_root else None
            )
            actor["effective_seat_revision"] = (
                observed["last_admitted_revision"]
                if belongs_to_root
                and observed["connected"]
                and actor["status"] == "effective"
                and actor["observation_attempt"] == last.get("attempt")
                else None
            )
    valid = not saved["default"] or saved.get("identity") == identity
    remote_view = topology(target)
    routes = ", ".join(
        f"{remote} {operation}: "
        + ", ".join(f"{r['transport']} {r['host'] or 'local'}" for r in endpoints)
        for remote, urls in remote_view["remotes"].items()
        for operation, endpoints in urls.items()
    )
    summary = (
        f"Saved: {(saved['default'] or {}).get('mode', 'inherited')} · Next: "
        f"{(saved['default'] or {}).get('mode', 'read-only') if valid else 'target changed'} · "
        f"Writer: {('connected' if observed['connected'] else 'disconnected') if observed else 'unopened'} · "
        f"Last admitted seat revision: {observed.get('last_admitted_revision') if observed else 'none'}. "
        f"Team HTTPS revision {team['revision']}: {', '.join(team['domains']) or 'none'}. {routes}"
    )
    actor_rows = [a for a in actors if active and a["lineage"] == active["lineage"]]
    details = [
        f"Git common directory: {target.common_dir}",
        f"Seat HTTPS hosts on next launch: {', '.join((saved['default'] or {}).get('domains', [])) or 'none'}",
        *[f"Checkout-wide rule: {rule}" for rule in domains._sources(target)],
    ]
    if observed:
        details.append(
            "Current-generation request pending"
            if observed["adoption_pending"]
            else "No pending current-generation request"
        )
        for actor in actor_rows:
            details.append(
                f"{actor['role']} {actor['actor']}: {actor['status']}; profile {actor['observed_profile'] or 'unknown'}, seat revision {actor['effective_seat_revision']}, team revision {actor['effective_revision']}"
            )
    return {
        "operator_summary": summary,
        "operator_details": details,
        "deployment": dep.id,
        "worktree_key": key[1],
        "worktree": str(repo.worktree),
        "seat": seat,
        "identity": identity,
        "topology": remote_view,
        "revision": saved["revision"],
        "default": saved["default"],
        "binding_valid": valid,
        "active": observed,
        "next_launch": (saved["default"] or {"mode": "read-only", "domains": []})
        if valid
        else None,
        "team_policy": team,
        "project_rules": domains._sources(target),
        "actors": actor_rows,
        "scope": "Future starts of this seat. Existing writers retain their admitted profile. Team domains and trusted checkout rules apply independently; administrator policy can restrict them.",
        "git_limits": "Git sync permits local branches, fetch, fast-forward pull and explicit HTTPS push in a standalone checkout. Tags, packed-ref rewrites, hooks, remote edits and first-time upstream configuration remain protected. An upstream save can fail after remote acceptance.",
        "authentication": "Unknown. No credential lookup performed.",
        "remote_authorization": "Unverified.",
    }


def _backend(target, setting):
    if setting is None:
        return None
    if setting["mode"] in ("git-sync", "development"):
        from .managed_policy import validate_git_layout

        validate_git_layout(target.worktree, sync=setting["mode"] == "git-sync")
    if setting["domains"]:
        return domains._capability(target)
    report = host.host_report()
    require_host(report)
    build = host.codex_build(report)
    if not build.get("entry_sha256"):
        raise store.StateConflict("Cannot verify the selected executable.")
    return build


def preview(repo, seat, mode, hosts=()):
    repo = discovery.for_seat(repo, seat)
    if mode in ("development", "git-sync") and discovery.shared(discovery.deployment_for(repo)):
        raise store.StateConflict("Independent seats cannot request shared Git permissions.")
    view = inspect(repo, seat)
    if (
        mode not in (*MODES, "reset", "adopt")
        or not isinstance(hosts, (list, tuple))
        or any(h not in HOSTS for h in hosts)
        or len(set(hosts)) != len(hosts)
    ):
        raise ValueError("Choose a supported repository mode and exact GitHub HTTPS hosts.")
    if mode in ("read-only", "reset") and hosts:
        raise ValueError("This selection cannot include network grants.")
    if mode != "reset" and view["identity"]["provider"] != "codex":
        raise store.StateConflict("Repository grants require the managed Codex adapter.")
    target, _ = _identity(repo, seat)
    after = None if mode == "reset" else {"mode": mode, "domains": sorted(hosts)}
    if mode == "adopt":
        if not view["active"] or not view["binding_valid"]:
            raise store.StateConflict(
                "Choose the original managed generation and its current saved default."
            )
        after = view["next_launch"]
    backend = _backend(target, after)
    proposal = {"before": view, "after": after, "backend": backend, "operation": mode}
    dep, _ = domains.target(repo)
    ticket = secrets.token_urlsafe(32)
    with store.connect(dep.directory, dep.id) as db, store.transaction(db):
        store.event(
            db,
            PREVIEW,
            None,
            None,
            {"key": store.fingerprint(ticket), "proposal": proposal, "expires": time.time() + 120},
        )
    return {"ticket": ticket, "proposal": proposal}


def finish(repo, seat, ticket, *, cancel=False):
    if not isinstance(ticket, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", ticket):
        raise ValueError("Use the ticket from a repository-access preview.")
    repo = discovery.for_seat(repo, seat)
    dep, key = domains.target(repo)
    token = store.fingerprint(ticket)
    with store.connect(dep.directory, dep.id) as db, store.transaction(db):
        found = db.execute(
            "SELECT kind, detail FROM events WHERE kind IN (?,?) AND json_extract(detail,'$.key')=? ORDER BY seq DESC LIMIT 1",
            (PREVIEW, USED, token),
        ).fetchone()
        if not found or found["kind"] != PREVIEW:
            raise store.StateConflict("The repository-access ticket is unavailable or consumed.")
        receipt = json.loads(found["detail"])
        proposal = receipt["proposal"]
        before = proposal["before"]
        if (before["deployment"], before["worktree_key"], before["seat"]) != (*key, seat):
            raise store.StateConflict("The repository-access ticket belongs to another target.")
        store.event(db, USED, None, None, {"key": token})
    if cancel:
        return {"state": "cancelled", "seat": seat, "revision": before["revision"]}
    after = proposal["after"]
    if receipt["expires"] <= time.time() or inspect(repo, seat) != before:
        raise store.StateConflict(
            "The seat, repository, policy or revision changed. Preview again."
        )
    target, _ = _identity(repo, seat)
    if _backend(target, after) != proposal["backend"]:
        raise store.StateConflict("The selected backend changed. Preview again.")
    from contextlib import nullcontext

    from .managed import seat_lock

    adopting = proposal["operation"] == "adopt"
    lock = (
        seat_lock(dep.directory, before["active"]["generation"][0]) if adopting else nullcontext()
    )
    with lock, store.connect(dep.directory, dep.id) as db, store.transaction(db):
        if discovery.deployment_for(discovery.for_seat(repo, seat)) != dep or (
            after and after["mode"] in ("development", "git-sync") and discovery.shared(dep)
        ):
            raise store.StateConflict("Registration changed. Review the seat again.")
        current = selected(db, repo.worktree, seat)
        if (
            current["revision"] != before["revision"]
            or domains.desired(db) != before["team_policy"]
            or receipt["expires"] <= time.time()
        ):
            raise store.StateConflict("Repository or domain revision changed. Preview again.")
        if (
            _identity(repo, seat)[1] != before["identity"]
            or topology(target) != before["topology"]
            or domains._sources(target) != before["project_rules"]
        ):
            raise store.StateConflict(
                "The repository, checkout rules or target role changed. Preview again."
            )
        if adopting:
            return _adopt(db, target, seat, before, after, proposal["backend"])
        if current["default"] == after and (
            not after or current.get("identity") == before["identity"]
        ):
            return {
                "state": "unchanged",
                "seat": seat,
                "revision": current["revision"],
                "default": after,
            }
        detail = {
            "seat": seat,
            "worktree": str(repo.worktree),
            "revision": current["revision"] + 1,
            "default": after,
            "identity": before["identity"],
        }
        store.event(db, SAVED, None, None, detail)
    return {"state": "saved" if after else "reset", **detail}


def _adopt(db, repo, seat, before, after, backend):
    from . import mail, managed, terminal_settings
    from .managed_policy import RootPermissions, runtime_controls

    lineage, epoch, thread = before["active"]["generation"]
    row = next((r for r in store.seats(db) if r["alias"] == seat), None)
    if (
        not row
        or [row["lineage"], row["epoch"], row["native_thread"]] != [lineage, epoch, thread]
        or not thread
        or row["worktree"] != str(repo.worktree)
        or row["endpoint"] != managed.DISCONNECTED
        or row["phase"] != "active"
        or row["launch_state"] != "adopted"
    ):
        raise store.StateConflict(
            "Disconnect and settle the original managed generation before requesting adoption."
        )
    spec = row["spec"] or {}
    if not spec.get("managed_workspace_write") or not spec.get("managed_startup_roles"):
        raise store.StateConflict(
            "This generation has no enrolled writable family for a same-root transition."
        )
    policy = json.loads(row["policy"])
    base_dev = bool(policy.get("development"))
    selection = terminal_settings.latest(db, lineage, epoch, thread, "permission")
    if after["mode"] == "read-only":
        if selection.get("mode") != "read-only":
            terminal_settings.record(
                db,
                mail.Root(lineage, epoch, thread),
                "permission",
                {
                    "mode": "read-only",
                    "scope": "root",
                    "state": "pending",
                    "requested": ":read-only",
                    "effective": selection.get("effective", policy["profile"]),
                    "domain_revision": before["team_policy"]["revision"],
                },
            )
        return {
            "state": "requested",
            "generation": [lineage, epoch, thread],
            "mode": "read-only",
            "scope": "root",
            "revision": before["revision"],
        }
    if base_dev != (after["mode"] in ("git-sync", "development")):
        raise store.StateConflict(
            "This selection changes the enrolled family envelope. Keep it for future starts."
        )
    prior = development.latest(db, lineage, epoch)
    if (
        prior
        and not prior.get("repository_access")
        and not development._includes(policy, prior["to"])
    ):
        raise store.StateConflict("Settle the existing family permission request first.")
    controls = runtime_controls(repo.worktree, backend["entry"], repo.common_dir)
    scope = RootPermissions.for_generation(
        repo.worktree, row, spec, control_dirs=controls, development=base_dev
    )
    team = before["team_policy"]
    scope = scope.with_domains(team["revision"], team["domains"])
    access = {**after, "configuration": before["worktree"], "revision": before["revision"]}
    target = scope.for_seat(access)
    request = {
        "mode": "development" if base_dev else "workspace-write",
        "thread": thread,
        "worktree": target_identity(repo),
        "from": policy,
        "to": target.binding(),
        "repository_access": access,
    }
    if prior != request:
        store.event(db, development.EVENT, lineage, epoch, request)
    return {
        "state": "requested",
        "generation": [lineage, epoch, thread],
        "revision": before["revision"],
        "scope": "root",
        "permission": request["to"],
    }
