"""Resolve a seat and hand its original terminal to the selected CLI."""

import hashlib
import json
import os
import subprocess
from contextlib import nullcontext
from functools import cache
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import host, hybrid, maintenance, presence, store, terminal_settings
from .actor import ACTOR_MODE
from .config import (
    OPERATOR_ADAPTERS,
    ConfigError,
    compile_installed,
    compile_portable,
    read_config,
    seat_provider,
)
from .discovery import Repository, deployment_for, discover, for_seat


class LaunchUnavailable(RuntimeError):
    """The operator's host cannot perform this launch."""


def require_project_trust(path):
    if not terminal_settings.trusted_checkout(path):
        raise LaunchUnavailable(
            "Review the exact worktree in the launch preview. If you trust it, open Codex "
            "directly there with the same Codex home, confirm project trust, exit without "
            "starting work, then review the launch again. No managed launch was reserved."
        )


def open_target(path):
    info = path.stat()
    return [str(path), info.st_dev, info.st_ino]


def open_history(db, alias):
    row = db.execute(
        "SELECT id,epoch,retired FROM lineages WHERE alias=? ORDER BY rowid DESC LIMIT 1", (alias,)
    ).fetchone()
    return list(row) if row else None


def open_configuration(deployment, path, digest, spec, history):
    return {
        "deployment": deployment.id,
        "target": open_target(path),
        "config": digest,
        "resolved": store.fingerprint(store.encoded(spec)),
        "history": history,
    }


def _materialize(directory: Path, assets: dict[Path, str]) -> None:
    store.private_dir(directory)
    snapshots = directory / "role-snapshots"
    snapshots.mkdir(mode=0o700, exist_ok=True)
    store.private_dir(snapshots)
    for path, contents in assets.items():
        path.parent.mkdir(mode=0o700, exist_ok=True)
        store.private_dir(path.parent)
        # Link a complete temporary file to an immutable name, even under concurrent launches.
        with NamedTemporaryFile(dir=path.parent, prefix=".role-", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(contents.encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise
        try:
            try:
                os.link(temporary, path)
            except FileExistsError:
                if (
                    path.is_symlink()
                    or not path.is_file()
                    or path.read_bytes() != contents.encode("utf-8")
                ):
                    raise store.StateConflict(
                        "A pinned role instruction differs from its recorded revision."
                    )
        finally:
            temporary.unlink(missing_ok=True)


def launch(
    repo: Repository,
    alias: str,
    *,
    dry_run: bool,
    model: str | None = None,
    effort: str | None = None,
    managed: bool | None = False,
    workspace_write: bool | None = None,
    operator_access: bool = False,
    access_mode: str | None = None,
    development: bool = False,
    delegate_mail: bool = False,
    graph_work: bool = False,
    graph_mode: str | None = None,
    automatic_return: bool = False,
    on_writer=None,
    expected_config=None,
    expected_build=None,
) -> dict:
    config_dir = repo.worktree / ".harness"
    files = read_config(config_dir)
    provider, provider_source = seat_provider(files, alias)
    adapter = OPERATOR_ADAPTERS.get(provider)
    if managed is None:  # Shared opener chooses the configured topology.
        managed = adapter is None
    from . import discovery, repository_access

    repo = for_seat(repo, alias)
    deployment = deployment_for(repo)
    access = None
    migration_review = None
    family_policy = None
    if access_mode is not None:
        if (
            access_mode not in repository_access.MODES
            or adapter
            or development
            or workspace_write is not None
        ):
            raise ValueError("Choose one repository access mode on a Codex seat.")
        managed = True
    if deployment:
        from . import migration

        with store.connect(deployment.directory, deployment.id, readonly=True) as db:
            migration_review = migration.guard(db, alias, repo)
        if migration_review and (
            not managed
            or adapter
            or development
            or workspace_write is not None
            or access_mode
            or delegate_mail
            or model
            or effort
            or graph_mode
            or graph_work
        ):
            raise store.StateConflict("Open the mapped managed seat with its saved settings.")
    if deployment and managed and adapter is None:
        with store.connect(deployment.directory, deployment.id, readonly=True) as db:
            from . import family

            family_policy = family.selected(db, alias)
            desired_access = repository_access.selected(db, repo.worktree, alias)
        if (
            desired_access["default"]
            and workspace_write is None
            and not development
            and access_mode is None
        ):
            _, identity = repository_access._identity(repo, alias)
            if identity != desired_access["identity"]:
                raise store.StateConflict(
                    "The saved seat or checkout changed. Review its repository access."
                )
            access = {**desired_access["default"], "revision": desired_access["revision"]}
            access_mode = access["mode"]
    if access_mode:
        development = access_mode in ("development", "git-sync")
        workspace_write = access_mode != "read-only"
        if access is None:
            access = {"mode": access_mode, "domains": [], "revision": 0}
    if development and discovery.shared(deployment):
        raise store.StateConflict("Shared registrations require protected Git metadata.")
    if repo.partition and (
        not managed
        or adapter
        or development
        or graph_work
        or graph_mode not in (None, "off")
        or delegate_mail
    ):
        raise store.StateConflict(
            "Independent seats require managed Codex outside graph and shared Git grants."
        )
    if adapter and (
        managed
        or workspace_write is not None
        or development
        or graph_work
        or graph_mode
        or delegate_mail
        or automatic_return
    ):
        raise LaunchUnavailable(
            f"{provider.capitalize()} supports operator-controlled access only. Managed settings require Codex."
        )
    if expected_config is not None and not managed and adapter is None:
        raise ValueError("A confirmed Codex launch requires managed access.")
    if operator_access and adapter is None:
        raise LaunchUnavailable("This seat requires managed Codex access in the opener.")
    workspace_write = bool(workspace_write)
    if automatic_return and not managed:
        raise ValueError("--automatic-return requires --managed.")
    if graph_mode and (not managed or graph_work):
        raise ValueError("Choose a single graph mode on a managed launch.")
    if graph_work and not managed:
        raise ValueError("--graph requires --managed.")
    if development:
        if not managed:
            raise ValueError("--development requires --managed.")
        workspace_write = True
    if workspace_write and not managed:
        raise ValueError("--workspace-write requires --managed.")
    if delegate_mail and not managed:
        raise ValueError("--delegate-mail requires --managed.")
    report = adapter.host_report() if adapter else host.host_report()
    overrides = {
        key: value for key, value in {"model": model, "effort": effort}.items() if value is not None
    }
    resolved, _ = compile_installed(
        files,
        report,
        project=repo.worktree,
        overrides={alias: overrides},
        seat=alias,
        validate_codex=adapter is None,
    )
    spec = resolved["roots"][alias]
    path = (repo.worktree / spec["worktree"]).resolve(strict=True)
    if repo.partition and path != repo.worktree:
        raise store.StateConflict("Keep an independent seat on its registered checkout.")
    selected = discover(path)
    if selected.worktree != path or (selected.common_dir, selected.device, selected.inode) != (
        repo.common_dir,
        repo.device,
        repo.inode,
    ):
        raise store.StateConflict(
            "The seat must select an existing worktree of this Git deployment."
        )
    directory = deployment.directory if deployment else Path("/<unregistered-state>")
    if "service_tier" in spec:
        from .root_settings import supported

        supported(spec, host.choices(report, worktree=path))
    names = {spec["role"], *(slot["role"] for slot in spec["slots"].values())}
    role_paths = {
        role: directory / "role-snapshots" / resolved["role_revisions"][role] / f"{role}.md"
        for role in sorted(names)
    }
    spec = {
        **spec,
        "instruction_digests": {
            name: store.fingerprint(files[resolved["roles"][name]["instructions"]])
            for name in names
        },
    }
    if migration_review:
        spec["handoff_review"] = migration_review
    if access:
        spec["repository_access"] = {**access, "configuration": str(repo.worktree)}
    spec["provider"] = provider
    spec["provider_source"] = provider_source
    if adapter:
        spec["provider_build"] = report["build"]
        spec["operations"] = report["operations"]
        spec["topology"] = "operator-terminal"
    else:
        spec["provider_build"] = host.codex_build(report)
        if expected_build is not None and spec["provider_build"] != expected_build:
            raise store.StateConflict("The Codex executable changed after the terminal preview.")
    managed_problem = None
    if managed:
        from . import managed as supervisor

        managed_problem = supervisor.availability(report)
        if workspace_write and not managed_problem:
            from .managed_delegation import profile_names

            startup = {k: v for k, v in spec["slots"].items() if v["activation"] == "startup"}
            if startup and (
                not {"reviewer"} <= startup.keys() <= {"reviewer", "copilot"}
                or any(v["count"] != 1 for v in startup.values())
            ):
                managed_problem = (
                    "Writable startup requires one original reviewer and at most one copilot."
                )
            elif startup:
                spec["managed_startup_roles"] = profile_names(spec, names=tuple(startup))
        if workspace_write and delegate_mail:
            managed_problem = supervisor.WRITABLE_HANDLER_LIMIT
        elif workspace_write and not managed_problem:
            from .managed_policy import runtime_controls

            try:
                runtime_controls(path, report.get("cli_path") or "/codex", selected.common_dir)
            except ValueError as error:
                managed_problem = str(error)
        # This request is immutable per launch. The managed transport separately
        # verifies the effective native policy before admitting mailbox calls.
        spec["managed_workspace_write"] = workspace_write
        if development:
            from . import development as dev_profile

            spec["managed_development"] = True
            if not managed_problem:
                try:
                    dev_profile.require_host(report)
                    if selected.common_dir != path / ".git" or selected.worktrees != (path,):
                        raise store.StateConflict(
                            "Development permissions require a dedicated clone."
                        )
                    if directory.resolve().is_relative_to(path):
                        raise store.StateConflict(
                            "Keep private deployment state outside the development checkout."
                        )
                except store.StateConflict as error:
                    managed_problem = str(error)
        from . import graph

        try:
            pin = graph.enrollment(
                deployment.directory if deployment else None,
                alias,
                "participant" if graph_work else graph_mode or "auto",
            )
        except graph.GraphConflict as error:
            raise store.StateConflict(str(error)) from error
        spec["graph_enrollment"] = pin
        if pin["mode"] in ("participant", "coordinator"):
            spec["managed_graph"] = True
        if family_policy:
            family.validate(family_policy, repo, files, alias, spec)
            if not workspace_write:
                raise store.StateConflict(
                    "An approved family needs explicit writable managed startup. Review repository access."
                )
            automatic_return = True
        enroll = hybrid.configure(spec, resolved, guarded=automatic_return, delegated=delegate_mail)
        if enroll:
            from .managed_delegation import profile_names

            reviewer = spec["slots"].get("reviewer", {})
            if (
                reviewer.get("activation") != "startup"
                or reviewer.get("count") != 1
                or "wait-owner" not in resolved["roles"][reviewer["role"]]["duties"]
            ):
                raise ValueError(
                    "Automatic return requires one declared startup reviewer with the wait-owner duty."
                )
            spec["managed_wait_reviewer"] = profile_names(spec, names=("reviewer",))["reviewer"]
        if delegate_mail and not workspace_write:
            from . import managed_delegation

            spec["managed_mail_handlers"] = managed_delegation.profile_names(spec)
    if adapter:
        instructions = files[resolved["roles"][spec["role"]]["instructions"]]
        argv = adapter.launch_argv(report["build"], spec["model"], instructions)
    else:
        argv = host.launch_argv(
            report.get("cli_path") or "/codex", path, spec, role_paths, alias=alias
        )
    existing = None
    if deployment:
        with store.connect(deployment.directory, deployment.id, readonly=True) as db:
            existing = next((row for row in store.seats(db) if row["alias"] == alias), None)
    if dry_run:
        preview = (
            adapter.launch_argv(report["build"], spec["model"], "<pinned instructions>")
            if adapter
            else host.preview_argv(argv)
        )
        if adapter is None and not report.get("cli_path"):
            preview[0] = "codex"
        if managed:
            at = preview.index("--")
            preview[at:at] = ["--strict-config", "--remote", "<private terminal socket>"]
        return {
            "alias": alias,
            "worktree": str(path),
            "deployment": deployment.id if deployment else None,
            "config_digest": resolved["digest"],
            "role_revision": spec["role_revision"],
            "resolved": spec,
            "catalog_source": resolved["catalog_source"],
            "argv": preview,
            "actor_mode": supervisor.MODE if managed else ACTOR_MODE,
            "managed": managed,
            "wait_policy": hybrid.view(spec),
            "wake_mode": "guarded-dispatch"
            if automatic_return and not managed_problem
            else "manual",
            "policy_source": f"Operator-controlled {provider.capitalize()} settings"
            if adapter
            else "Local Git transactions, localhost sockets and Codex Auto-review"
            if development
            else (
                "Worktree-scoped Codex profile, on-request approvals (explicit opt-in)"
                if managed and workspace_write
                else "Codex :read-only, on-request approvals"
                if managed
                else "inherited from Codex"
            ),
            "workspace_mode": "development"
            if development
            else (
                "workspace-write"
                if managed and workspace_write
                else "read-only"
                if managed
                else "operator-controlled"
            ),
            "workspace_write_requested": bool(managed and workspace_write),
            "workspace_write_available": bool(managed and not managed_problem),
            "cli_version": report.get("cli_version"),
            "cli_available": report["native_launch_available"] and not managed_problem,
            "launch_problem": managed_problem or report.get("launch_problem"),
            "reservation": existing["launch_state"] if existing else None,
            "dry_run": True,
        }
    if not deployment:
        raise LaunchUnavailable("Run harness init in this deployment before launching a seat.")
    if managed_problem:
        raise LaunchUnavailable(managed_problem)
    if existing and existing["launch_state"] != "failed":
        raise store.StateConflict(
            f"Seat {alias} is occupied or has an unresolved launch. Inspect harness status."
        )
    if not report["native_launch_available"]:
        raise LaunchUnavailable(
            f"Interactive {provider} is unavailable ({report.get('launch_problem')}). Run harness doctor --provider {provider}."
        )
    if not os.isatty(0) or not os.isatty(1):
        raise LaunchUnavailable("Launch this seat at its own interactive terminal.")
    if managed:
        target = open_target(path)
        require_project_trust(path)
    if development:
        from .managed_policy import RootPermissions

        dev_profile.prepare_scratch(path)
        RootPermissions.for_generation(
            path,
            {"lineage": "preflight", "epoch": 1},
            spec,
            control_dirs=runtime_controls(path, argv[0], selected.common_dir),
            development=True,
        )
    assets = {
        path: files[resolved["roles"][role]["instructions"]] for role, path in role_paths.items()
    }
    config_guard = nullcontext()
    if expected_config is not None:
        from .edits import PENDING
        from .install import locked_directory

        config_guard = locked_directory(config_dir, create=False)
    with config_guard, store.connect(deployment.directory, deployment.id) as db:
        if expected_config is not None:
            current = next((row for row in store.seats(db) if row["alias"] == alias), None)
            if (
                (current and current["launch_state"] != "failed")
                or os.path.lexists(config_dir / PENDING)
                or read_config(config_dir) != files
                or open_configuration(
                    deployment, path, resolved["digest"], spec, open_history(db, alias)
                )
                != expected_config
            ):
                raise store.StateConflict("The confirmed launch settings or seat changed.")
        if expected_config is not None and managed:
            try:
                current_pin = graph.enrollment(deployment.directory, alias, pin["requested"])
            except graph.GraphConflict as error:
                raise store.StateConflict(str(error)) from error
            if current_pin != pin:
                raise store.StateConflict(
                    "The confirmed graph enrollment changed. Review the seat again."
                )
        if expected_config is not None:
            existing = current
        if managed:
            from . import codex_compat

            try:
                codex_compat.qualify(
                    deployment.directory, spec["provider_build"], spec, development=development
                )
            except codex_compat.Incompatible as error:
                raise LaunchUnavailable(str(error)) from error
        _materialize(deployment.directory, assets)
        if (
            access
            and access["revision"]
            and repository_access.selected(db, repo.worktree, alias)["revision"]
            != access["revision"]
        ):
            raise store.StateConflict("The saved repository default changed before launch.")
        if development and discovery.shared(deployment):
            raise store.StateConflict("The checkout acquired another registration.")
        if deployment_for(for_seat(repo, alias)) != deployment:
            raise store.StateConflict("The seat changed deployments before reservation.")
        if migration.guard(db, alias, repo) != migration_review:
            raise store.StateConflict("The handoff changed. Review it again.")
        if managed:
            if open_target(path) != target or discover(path) != selected:
                raise store.StateConflict("The managed checkout changed. Review the launch again.")
            require_project_trust(path)
        reservation = store.reserve_launch(
            db,
            alias,
            expected_epoch=existing["epoch"] if existing else 0,
            config_digest=resolved["digest"],
            role_revision=spec["role_revision"],
            worktree=str(path),
            spec=spec,
            cli_version=report.get("cli_version"),
            **({"expected_history": expected_config["history"]} if expected_config else {}),
        )
        store.launch_attempt(db, reservation)
    if managed:
        if on_writer is None:
            return supervisor.run(deployment, reservation, alias, path, spec, argv)
        return supervisor.run(deployment, reservation, alias, path, spec, argv, on_writer=on_writer)
    # Operator-only exec has no attested native thread. Label its actual TTY.
    try:
        host.title_current_tty(spec["role"])
    except OSError:
        pass
    try:
        if adapter and on_writer is not None:
            # Keep the pane worker and its one-use lock until the operator exits.
            proc = subprocess.Popen(argv, cwd=path)
        else:
            os.chdir(path)
            os.execv(argv[0], argv)
    except OSError as error:
        with store.connect(deployment.directory, deployment.id) as db:
            store.record_exec_failure(db, reservation, error)
        raise LaunchUnavailable(f"{provider} could not start: {error}") from error
    if adapter and on_writer is not None:
        with proc:
            status = proc.wait()
        return {
            "provider": provider,
            "exit_code": status,
            "binding": "unverified",
            "message": f"{provider.capitalize()} exited with status {status}. Inspect the original launch with harness status {alias}.",
        }
    raise RuntimeError("Interactive exec returned unexpectedly.")


def roster(repo: Repository, *, recover_status: bool = False, seat: str | None = None) -> dict:
    if seat:
        repo = for_seat(repo, seat)
    deploy = deployment_for(repo)
    config_error = None
    try:
        compiled = compile_portable(read_config(repo.worktree / ".harness"), project=repo.worktree)[
            0
        ]
    except ConfigError as error:
        if not recover_status or deploy is None:
            raise
        config_error = str(error)
        compiled = {"roots": {}, "team": None, "digest": None}
    rows = {}
    children = {}
    uncertain = {}
    fork_threads = {}
    pending_waits = []
    transitions = []
    held = []
    settings = {}
    wait_views = {}
    families = {}
    coordination = {}
    startup_issues = {}
    writer_builds = {}
    observed_children = {}
    family_progress = {}
    connected_builds = {}
    preferences = {}
    installed_build = cache(host.installed_build)
    if deploy:
        with store.connect(deploy.directory, deploy.id, readonly=True) as db:
            if seat is None:
                held = maintenance.holds(db) if recover_status else []
                pending_waits = store.pending_returns(db)
                transitions = store.pending_transitions(db)
            settings = {
                (r["lineage"], r["epoch"]): dict(r)
                for r in db.execute("SELECT * FROM observed_settings")
            }
            rows = {r["alias"]: r for r in store.seats(db)}
            from . import family, lanes

            coordination = lanes.views(db)
            for row in rows.values():
                wait_views[row["alias"]] = hybrid.view(row["spec"] or {}, db, row)
                if (row["spec"] or {}).get("family"):
                    families[row["alias"]] = family.view(db, row["lineage"], row["epoch"])
                preferences[row["alias"]] = terminal_settings.report(
                    db, row["lineage"], row["epoch"], row["native_thread"]
                )
                admitted = store.writer_admission(db, row["lineage"], row["epoch"])
                if (
                    recover_status
                    and seat in (None, row["alias"])
                    and row["phase"] == "active"
                    and row["native_thread"]
                    and (row["spec"] or {}).get("provider", "codex") == "codex"
                    and presence.writer_connected(deploy.id, row)
                ):
                    connected_builds[row["alias"]] = host.connected_builds(
                        row, admitted, installed_build()
                    )
                if admitted:
                    writer_builds[row["alias"]] = admitted["build"]
                    if admitted.get("thread") == row.get("native_thread"):
                        observed_children[row["alias"]] = admitted.get(
                            "observed_startup_children", []
                        )
                if (row["spec"] or {}).get("managed_startup_roles"):
                    latest = db.execute(
                        """SELECT detail FROM events WHERE lineage=? AND epoch=? AND kind='managed-family-progress'
                        ORDER BY seq DESC LIMIT 1""",
                        (row["lineage"], row["epoch"]),
                    ).fetchone()
                    if latest:
                        family_progress[row["alias"]] = json.loads(latest["detail"])["stage"]
                if (
                    row["launch_state"] == "attempted"
                    and row["spec"]
                    and "managed_workspace_write" in row["spec"]
                ):
                    issue = db.execute(
                        """SELECT detail FROM events WHERE lineage=? AND epoch=?
                        AND kind='managed-startup-refused' ORDER BY seq DESC LIMIT 1""",
                        (row["lineage"], row["epoch"]),
                    ).fetchone()
                    if issue:
                        startup_issues[row["alias"]] = json.loads(issue["detail"])["reason"]
            fork_threads = {
                row["lineage"]: json.loads(row["receipt"])["thread"]
                for row in db.execute(
                    "SELECT lineage,receipt FROM effects WHERE kind='native-fork' AND status='confirmed'"
                )
            }
            children = store.startup_bindings(db)
            for effect in db.execute(
                "SELECT lineage,COUNT(*) AS n FROM effects WHERE status='unknown' GROUP BY lineage"
            ):
                uncertain[effect["lineage"]] = effect["n"]
        lanes.include_batches(deploy, coordination)
    roots = {}
    aliases = compiled["roots"].keys() | rows.keys()
    if deploy:
        from .discovery import membership

        row = membership(deploy)
        aliases.difference_update(row.get("excluded", ()))
        if "independent" in row:
            aliases.intersection_update([row["independent"]])
    if seat is not None and seat not in aliases:
        if config_error:
            raise ConfigError(config_error)
        raise ValueError(f"Unknown seat {seat!r}. Run harness status to list the seats.")
    selected = [seat] if seat is not None else sorted(aliases)
    for alias in selected:
        current = rows.get(alias)
        requested = (current["spec"] or {}) if current else compiled["roots"][alias]
        startup = store.startup_slots(requested, current, children)
        state = current["launch_state"] if current else None
        next_action = {
            "reserved": "Inspect the original launch reservation before starting another generation.",
            "attempted": "Inspect the original Codex terminal for startup results.",
            "failed": "The exec call failed. Correct the host problem and launch this seat again.",
        }.get(state)
        observed = settings.get((current["lineage"], current["epoch"]), {}) if current else {}
        if current and current["phase"] == "parked":
            next_action = (
                "Inspect the parked handoff and any pending successor before reconnecting."
            )
        if alias in startup_issues:
            next_action = (
                f"Managed startup issue: {startup_issues[alias]}. "
                "The seat remains held. Inspect the original terminal."
            )
        roots[alias] = {
            **(
                {"coordination": coordination[current["lineage"]]}
                if current and current["lineage"] in coordination
                else {}
            ),
            **({"family": families[alias]} if alias in families else {}),
            "graph_enrollment": requested.get("graph_enrollment"),
            "provider": requested.get("provider", "codex"),
            "provider_source": requested.get(
                "provider_source", requested.get("provenance", {}).get("provider", "legacy-default")
            ),
            "provider_build": requested.get("provider_build"),
            **({"connected_builds": connected_builds[alias]} if alias in connected_builds else {}),
            **({"last_writer_build": writer_builds[alias]} if alias in writer_builds else {}),
            "alias": alias,
            "role": requested.get("role"),
            "model": observed.get("model", requested.get("model")),
            "effort": observed.get("effort", requested.get("effort")),
            **({"terminal_preferences": preferences[alias]} if preferences.get(alias) else {}),
            "settings_source": "observed" if observed else "launch-spec",
            "worktree": current["worktree"] if current else requested["worktree"],
            "role_revision": current["role_revision"]
            if current
            else requested.get("role_revision"),
            "phase": current["phase"] if current else "unlaunched",
            "launch_state": current["launch_state"] if current else None,
            "epoch": current["epoch"] if current else None,
            "lineage": current["lineage"] if current else None,
            "native_thread": current["native_thread"] if current else None,
            "binding": "verified" if current and current["native_thread"] else "unverified",
            "config_digest": current["config_digest"] if current else compiled["digest"],
            "startup_slots": startup,
            "unresolved_effect_count": uncertain.get(current["lineage"], 0) if current else 0,
            "next_action": next_action,
        }
        roots[alias]["wait_policy"] = wait_views.get(alias, hybrid.view(requested))
        provider = requested.get("provider")
        if provider in OPERATOR_ADAPTERS:
            roots[alias].update(
                topology="operator-terminal",
                native_session={"provider": provider, "id": None, "disposition": "unverified"},
                operations=requested["operations"]
                if "operations" in requested
                else OPERATOR_ADAPTERS[provider].operations(),
                requested_model=requested.get("model"),
                observed_model=None,
                slot_support=requested.get("slot_support", {}),
            )
            if state == "attempted":
                roots[alias]["next_action"] = (
                    f"Inspect the original {provider.capitalize()} terminal. Native session identity is unverified."
                )
        if current and requested.get("fork"):
            origin = requested["fork"]
            thread = fork_threads.get(current["lineage"])
            stage = "adopted"
            if current["phase"] == "reserved":
                stage = "pending-adoption" if thread else "unresolved"
                roots[alias]["next_action"] = (
                    f"Open harness resume {alias} --managed."
                    if thread
                    else f"Run harness root branch {origin['alias']} --as {alias} --recover."
                )
            roots[alias]["fork"] = {
                "source": origin["alias"],
                "source_thread": origin["thread"],
                "source_lineage": origin["lineage"],
                "source_epoch": origin["epoch"],
                "turn": origin["turn"],
                "thread": thread,
                "state": stage,
            }
        if current and (
            "managed_workspace_write" in requested
            or (current.get("endpoint") or "").startswith("managed-mail:")
        ):
            workspace_write = requested.get("managed_workspace_write") is True
            roots[alias]["workspace_access"] = "workspace-write" if workspace_write else "read-only"
            if json.loads(current.get("policy") or "{}").get("development"):
                roots[alias]["workspace_access"] = "development"
            roots[alias]["workspace_policy"] = (
                "verified-at-enrollment"
                if current.get("native_thread")
                and (current.get("endpoint") or "").startswith("managed-mail:")
                else "pending-native-verification"
            )
        if (permission := preferences.get(alias, {}).get("permission")) and permission[
            "effective"
        ] == ":read-only":
            roots[alias]["workspace_access"] = "read-only"
            roots[alias]["workspace_policy"] = "last verified on original root"
        if current and (current.get("endpoint") or "").startswith("managed-mail:"):
            roots[alias]["actor_mode"] = "managed-root-mail"
            stage = family_progress.get(alias)
            observations = observed_children.get(alias, [])
            roots[alias]["native_startup"] = {
                "stage": stage or "historical",
                "ordinary_reviewer": "verified"
                if stage == "verified" or any(child["slot"] == "reviewer" for child in observations)
                else "unverified",
                **({"observed_children": observations} if observations else {}),
                "mixed_permissions": "verified" if stage == "verified" else "unverified",
                "guarded_return": "enrolled"
                if requested.get("managed_wait_reviewer")
                else "manual",
            }
            if requested.get("managed_mail_handlers"):
                roots[alias]["delegated_mail_slots"] = list(requested["managed_mail_handlers"])
            detached = current["endpoint"] == "managed-mail:disconnected"
            roots[alias]["mail_channel"] = "disconnected" if detached else "recorded"
            if requested.get("managed_wait_reviewer") and not detached:
                roots[alias]["wake_mode"] = roots[alias]["wait_policy"]["effective"]
            if detached:
                roots[alias]["next_action"] = (
                    f"Reconnect the same thread with harness resume {alias} --managed."
                )
            else:
                roots[alias]["next_action"] = (
                    "The channel is recorded. If its terminal was lost, use "
                    f"harness resume {alias} --managed to verify the same thread."
                )
    summary = {
        "deployment": deploy.id if deploy else None,
        "configuration_error": config_error,
        "actor_mode": ACTOR_MODE,
        "wake_mode": "manual",
        "job_mode": "session-local",
    }
    if seat is not None:
        row = roots[seat]
        summary["wake_mode"] = row.get("wake_mode", "manual")
        summary["actor_mode"] = row.get("actor_mode", ACTOR_MODE)
        if row["epoch"] is None:
            row["settings_source"] = "configuration"
        elif row["model"] is None and row["effort"] is None:
            row["settings_source"] = "unavailable"
        return {**summary, "seat": row}
    modes = {root.get("actor_mode", ACTOR_MODE) for root in roots.values()}
    if modes:
        summary["actor_mode"] = next(iter(modes)) if len(modes) == 1 else "mixed"
    wake_modes = {root.get("wake_mode", "manual") for root in roots.values()}
    if wake_modes:
        summary["wake_mode"] = next(iter(wake_modes)) if len(wake_modes) == 1 else "mixed"
    return {
        **summary,
        "held": held,
        "pending_returns": pending_waits,
        "pending_transitions": transitions,
        "team": compiled["team"],
        "roots": roots,
    }


def can_try_retained(problem):
    return (
        problem
        in {"codex-not-found", "version-probe-unavailable", "interactive-options-unavailable"}
        and os.environ.get("HARNESS_CODEX_EXECUTABLE") is None
    )


def resume_hosts(deployment, row):
    """Resolve one cold connection, including an installed CLI that lost its interface."""
    from . import codex_compat, managed

    report = host.host_report()
    problem = managed.availability(report)
    if (row.get("spec") or {}).get("provider", "codex") != "codex":
        raise LaunchUnavailable("Managed reconnect requires an original Codex generation.")
    if problem and not can_try_retained(problem):
        raise LaunchUnavailable(problem)
    installed = {} if problem else host.codex_build(report)
    with store.connect(deployment.directory, deployment.id, readonly=True) as db:
        if row.get("native_thread") and not row.get("pending_fork_thread"):
            codex_compat.check_opening(db, (row["lineage"], row["epoch"]), row["native_thread"])
        retained = codex_compat.retained_writer(db, row, installed)
    if not problem:
        return installed, retained, None
    if not retained:
        raise LaunchUnavailable(f"{problem}. No verified retained Codex executable is available.")
    other = host.interface_report(retained["entry"])
    detail = managed.availability(other)
    actual = other.get("codex_build") or {}
    if detail or any(
        actual.get(k) != retained.get(k) for k in ("entry", "entry_sha256", "version")
    ):
        raise LaunchUnavailable(
            f"{problem}. Retained Codex {retained['entry']}: {detail or 'build changed'}."
        )
    return actual, None, problem


def resume_managed(
    repo,
    alias,
    *,
    substitute=None,
    prompt=None,
    on_writer=None,
    expected_generation=None,
    expected_target=None,
    permission_pin=None,
    expected_build=None,
    fallback_build=None,
    retained_reason=None,
):
    from . import mail, managed

    repo = for_seat(repo, alias)
    deployment = deployment_for(repo)
    if deployment is None:
        raise store.StateConflict("Register this deployment before resuming a managed seat.")
    with store.connect(deployment.directory, deployment.id, readonly=True) as db:
        row = next((r for r in store.seats(db) if r["alias"] == alias), None)
        from . import refresh

        refresh.guard_reconnect(db, row)
    provider = (row["spec"] or {}).get("provider") if row else None
    if provider in OPERATOR_ADAPTERS:
        raise LaunchUnavailable(
            f"{provider.capitalize()} exact resume requires an attested native session and qualified adapter."
        )
    if expected_generation is not None and (
        row is None
        or (row["lineage"], row["epoch"], row["native_thread"]) != tuple(expected_generation)
    ):
        raise store.StateConflict("The saved managed generation changed before resume.")
    pending_fork = row and row["phase"] == "reserved" and (row["spec"] or {}).get("fork")
    if not pending_fork and (
        not row
        or row["phase"] != "active"
        or not (row["endpoint"] or "").startswith(managed.ENDPOINT_PREFIX)
    ):
        raise store.StateConflict("This seat has no current managed generation to resume.")
    build, fallback, reason = resume_hosts(deployment, row)
    if expected_build is not None and (build, fallback, reason) != (
        expected_build,
        fallback_build,
        retained_reason,
    ):
        raise store.StateConflict("The Codex executable changed after the terminal preview.")
    if not os.isatty(0) or not os.isatty(1):
        raise LaunchUnavailable("Resume this seat at an interactive terminal.")
    path = Path(row["worktree"]).resolve(strict=True)
    selected = discover(path)
    if selected.worktree != path or selected.common_dir != repo.common_dir:
        raise store.StateConflict(
            "The original managed worktree no longer matches this deployment."
        )
    if expected_target is not None and (
        selected.device != repo.device
        or selected.inode != repo.inode
        or open_target(path) != expected_target
    ):
        raise store.StateConflict("The confirmed managed worktree changed before resume.")
    if substitute and pending_fork:
        raise ValueError("Preference substitution requires an existing original root.")
    if pending_fork:
        if prompt is not None:
            raise ValueError("First adopt the pending branch with its pinned startup instructions.")
        spec = {**row["spec"], "_connection_build": build}
        revisions = {spec["role"]: spec["role_revision"]}
        revisions.update({s["role"]: s["role_revision"] for s in spec["slots"].values()})
        paths = {
            r: deployment.directory / "role-snapshots" / revision / (r + ".md")
            for r, revision in revisions.items()
        }
        if reason:
            raise LaunchUnavailable("First fork adoption requires the installed host: " + reason)
        argv = host.launch_argv(build["launcher"], path, spec, paths, alias=alias)
        if on_writer is None:
            return managed.run(deployment, row, alias, path, spec, argv)
        return managed.run(deployment, row, alias, path, spec, argv, on_writer=on_writer)
    previous = mail.Root(row["lineage"], row["epoch"], row["native_thread"])
    argv = [
        build.get("entry") or build["launcher"],
        "resume",
        "--cd",
        str(path),
        previous.thread,
    ]
    if prompt is not None:
        if not prompt.strip():
            raise ValueError("Enter a prompt for the resumed terminal.")
        argv += ["--", prompt]
    options = {}
    if on_writer is not None:
        options["on_writer"] = on_writer
    if permission_pin is not None:
        options["permission_pin"] = permission_pin
    return managed.run(
        deployment,
        row,
        alias,
        path,
        {
            **row["spec"],
            "_connection_build": build,
            "_fallback_build": fallback,
            "_retained_reason": reason,
            **({"_substitute": substitute} if substitute else {}),
        },
        argv,
        previous=previous,
        **options,
    )


def child_instructions(repo, alias, slot_name):
    """Read only a configured slot's immutable launch-time assignment for its parent."""
    repo = for_seat(repo, alias)
    deploy = deployment_for(repo)
    if not deploy:
        raise store.StateConflict(
            "Register and launch this seat before requesting its pinned assignment."
        )
    with store.connect(deploy.directory, deploy.id, readonly=True) as db:
        seat = next((r for r in store.seats(db) if r["alias"] == alias), None)
    if not seat or not seat["spec"] or seat["phase"] not in {"active", "reserved"}:
        raise store.StateConflict("The seat needs a current launch specification.")
    spec = seat["spec"]
    slot = spec["slots"].get(slot_name)
    if not slot:
        raise ValueError("Unknown child slot in this launch.")
    role, revision = slot["role"], slot["role_revision"]
    assets = deploy.directory / "role-snapshots"
    store.private_dir(assets)
    folder = assets / revision
    if (
        folder.parent != assets
        or len(revision) != 64
        or any(ch not in "0123456789abcdef" for ch in revision)
    ):
        raise store.StateConflict("Invalid pinned role revision.")
    store.private_dir(folder)
    path = folder / f"{role}.md"
    if path.parent != folder or path.is_symlink() or not path.is_file():
        raise store.StateConflict("The pinned instruction snapshot requires reconciliation.")
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    expected = spec.get("instruction_digests", {}).get(role)
    if expected is None:
        # Earlier launch records retain the role revision. Corroborate the bytes against
        # the matching portable role before supplying them as an existing child's assignment.
        files = read_config(repo.worktree / ".harness")
        compiled = compile_portable(files, project=repo.worktree)[0]
        if compiled["role_revisions"].get(role) != revision:
            raise store.StateConflict(
                "Restore the original portable role revision to verify this legacy snapshot."
            )
        expected = store.fingerprint(files[compiled["roles"][role]["instructions"]])
    if digest != expected:
        raise store.StateConflict("The instruction snapshot differs from its launch-time pin.")
    return {
        "seat": alias,
        "slot": slot_name,
        "role": role,
        "role_revision": revision,
        "sha256": digest,
        "instructions": raw.decode("utf-8"),
        "model": slot["model"],
        "effort": slot["effort"],
    }
