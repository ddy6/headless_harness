"""Discover the local Codex CLI and prepare a direct interactive launch."""

import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from .actor import ACTOR_MODE

_VERSION = re.compile(r"codex-cli ([0-9]+\.[0-9]+\.[0-9]+(?:[-+.][A-Za-z0-9.-]+)?)")
_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_ROLE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_PROBE_TIMEOUT = 2


def _probe(cli: str, *arguments: str, cwd: Path | None = None) -> str | None:
    try:
        result = subprocess.run(
            [cli, *arguments],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT,
            check=False,
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def _bundled_models(cli: str) -> dict[str, list[str]] | None:
    return _models(_probe(cli, "debug", "models", "--bundled"))


def _effective_raw(report, *, worktree: Path):
    """Ask the selected native CLI for its configured catalog without starting a thread."""
    build = report.get("codex_build")
    if not build or not report.get("native_launch_available"):
        return None
    try:
        entry = Path(report["cli_path"]).resolve(strict=True)
        actual = {"cli_path": report["cli_path"], "cli_version": report["cli_version"]}
        if codex_build(actual) != build:
            return None
        models = _probe(str(entry), "debug", "models", cwd=worktree)
        if codex_build(actual) == build and Path(report["cli_path"]).resolve(strict=True) == entry:
            return models
    except (OSError, RuntimeError):
        pass
    return None


def effective_models(report, *, worktree: Path):
    return _models(_effective_raw(report, worktree=worktree))


def choices(report, *, worktree: Path):
    """Use the pinned worker and actual target. Expose only supported setting fields."""
    raw = _effective_raw(report, worktree=worktree)
    efforts = _models(raw)
    if not efforts:
        raise ValueError("Cannot verify the Codex catalog here. Check the selected worker.")
    result = {}
    for item in json.loads(raw)["models"]:
        name = item["slug"]
        tiers = item.get("service_tiers", [])
        speeds = item.get("additional_speed_tiers", [])
        if (
            not isinstance(tiers, list)
            or not isinstance(speeds, list)
            or not all(isinstance(t, dict) and isinstance(t.get("id"), str) for t in tiers)
            or not all(isinstance(t, str) for t in speeds)
        ):
            raise ValueError("Invalid native tier catalog.")
        options = ["inherit", "default"]
        if "fast" in speeds or any(t["id"] in {"priority", "fast"} for t in tiers):
            options.append("priority")
        result[name] = dict(efforts=efforts[name], tiers=options)
    return result


def _models(raw):
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    models = value.get("models") if isinstance(value, dict) else None
    if not isinstance(models, list) or not models:
        return None
    catalog = {}
    for entry in models:
        if not isinstance(entry, dict):
            return None
        name = entry.get("slug")
        levels = entry.get("supported_reasoning_levels")
        if not isinstance(name, str) or not _SLUG.fullmatch(name) or name in catalog:
            return None
        if not isinstance(levels, list):
            return None
        efforts = [level.get("effort") if isinstance(level, dict) else None for level in levels]
        if any(not isinstance(effort, str) or not _SLUG.fullmatch(effort) for effort in efforts):
            return None
        catalog[name] = list(dict.fromkeys(efforts))
    return catalog


def codex_build(report):
    if "codex_build" in report:
        return dict(report["codex_build"])
    build = {
        "adapter": "codex-v1",
        "version": report.get("cli_version"),
        "platform": platform.platform(),
        "launcher": report.get("cli_path"),
    }
    if build["launcher"]:
        try:
            path = Path(build["launcher"]).resolve(strict=True)
            with path.open("rb") as stream:
                build.update(
                    entry=str(path), entry_sha256=hashlib.file_digest(stream, "sha256").hexdigest()
                )
        except OSError:
            pass
    return build


def _installed_cli():
    # A legacy saved team opener prepends the private pilot's retained host.
    # Retained copies are selected explicitly, independently of shell PATH order.
    pin = os.environ.get("HARNESS_CODEX_EXECUTABLE")
    if pin is not None:
        target = Path(pin)
        if target.is_absolute() and target.is_file() and os.access(target, os.X_OK):
            return str(target)
        return None
    first = shutil.which("codex")
    if not first:
        return None
    path = Path(first)
    if not _retained_bin(path.absolute().parent):
        return first if path.is_absolute() else None
    paths = [p for p in os.get_exec_path() if Path(p).is_absolute() and not _retained_bin(Path(p))]
    return shutil.which("codex", path=os.pathsep.join(paths))


def _retained_bin(directory):
    directory = directory.resolve()
    channel = directory.parent.parent.parent
    return (
        directory.name == "bin"
        and directory.parent.name.startswith("codex-")
        and directory.parent.parent.name == "hosts"
        and (channel / "versions").is_dir()
        and (channel / "installs").is_dir()
    )


def host_report() -> dict:
    """Read the local CLI interface and bundled catalog without opening a session."""
    return interface_report(_installed_cli())


def interface_report(executable):
    cli = str(Path(executable).absolute()) if executable else None
    version = None
    models = None
    problem = "codex-not-found"
    entry = None
    selected_build = None
    if cli is not None:
        try:
            entry = Path(cli).resolve(strict=True)
            identity = entry.stat()
            if (
                not stat.S_ISREG(identity.st_mode)
                or identity.st_uid not in (0, os.getuid())
                or identity.st_mode & 0o022
                or not os.access(entry, os.X_OK)
            ):
                problem, entry = "untrusted-codex-executable", None
        except (OSError, RuntimeError):
            problem = "version-probe-unavailable"
    if entry is not None:
        raw = _probe(str(entry), "--version") or ""
        match = _VERSION.fullmatch(raw.strip())
        problem = "version-probe-unavailable"
        if match is not None:
            version = match.group(1)
            help_text = _probe(str(entry), "--help") or ""
            interactive = re.search(r"(?m)^Usage: .*\[PROMPT\]", help_text)
            required = ("--cd", "--model", "--config")
            if interactive and all(option in help_text for option in required):
                problem = None
                models = _bundled_models(str(entry))
                try:
                    selected_build = codex_build({"cli_version": version, "cli_path": cli})
                    end = entry.stat()
                    if (
                        Path(cli).resolve(strict=True) != entry
                        or identity.st_ctime_ns != end.st_ctime_ns
                        or not os.path.samestat(identity, end)
                    ):
                        problem = "codex-changed-during-discovery"
                except OSError:
                    problem = "codex-changed-during-discovery"
            else:
                problem = "interactive-options-unavailable"

    system = platform.system()
    machine = platform.machine()
    release = platform.mac_ver()[0] if system == "Darwin" else platform.release()
    reference_match = (system, machine, release, version) == ("Darwin", "arm64", "26.2", "0.173.0")
    return {
        **({"codex_build": selected_build} if problem is None and selected_build else {}),
        "cli_path": cli,
        "cli_version": version,
        "native_launch_available": problem is None,
        "launch_evidence": "local-cli-interface" if problem is None else "unavailable",
        "launch_problem": problem,
        "system": system,
        "machine": machine,
        "os_release": release,
        "models": models,
        "models_source": "binary-bundled" if models is not None else "unknown",
        "model_entitlement": "unverified",
        "actor_mode": ACTOR_MODE,
        "actor_attestation": "unverified",
        "loaded_policy": "unverified",
        "writer_attestation": "unverified",
        "startup_profiles": "advisory",
        "native_capacity": "inherited-unverified",
        "wake_mode": "manual-return",
        "job_mode": "session-local",
        "reference": {
            "system": "Darwin",
            "machine": "arm64",
            "os_release": "26.2",
            "cli_version": "0.173.0",
            "matches_host": reference_match,
            "interactive_launch": "observed",
            "clean_startup_luna": "observed",
            "peer_exchange": "operator-authorized-cooperative-fixture",
            "automatic_wake": "unsupported-by-tested-delivery",
            "wake_mode": "manual-return",
            "job_mode": "session-local",
        },
    }


def _token(value, label: str, pattern=_SLUG) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError(f"Invalid {label}")
    return value


def terminal_role(role):
    return _token(role, "terminal role title", _ROLE_NAME)


def title_current_tty(role, fd=1):
    title = terminal_role(role)
    if not os.isatty(fd):
        return False
    # Set only this launcher's own terminal. Never type a command into its input.
    sequence = f"\033]0;{title}\007".encode("ascii")
    return os.write(fd, sequence) == len(sequence)


def _absolute(value: str | Path, label: str) -> str:
    if not isinstance(value, (str, Path)) or not Path(value).is_absolute() or "\0" in str(value):
        raise ValueError(f"{label} needs an absolute path")
    return str(value)


def _profile_label(role: str, revision: str, instructions: str) -> str:
    slug = re.sub(r"[^a-z0-9]", "_", role.lower())[:24]
    identity = hashlib.sha256(json.dumps([role, revision, instructions]).encode()).hexdigest()
    return f"harness_{slug}_{identity}"


def _startup_packet(spec: Mapping, role_paths: Mapping, alias: str) -> dict:
    role = _token(spec.get("role"), "root role", _ROLE_NAME)
    root_instructions = _absolute(role_paths.get(role), "Root instructions")
    cap = spec.get("native_slot_cap")
    slots = spec.get("slots")
    if type(cap) is not int or cap < 0 or not isinstance(slots, Mapping):
        raise ValueError("Launch spec needs slots and a nonnegative native_slot_cap")
    startup = []
    reader = [sys.executable, "-I", str(Path(__file__).resolve().with_name("__main__.py"))]
    planned = 0
    native_profiles = dict(spec.get("managed_mail_handlers", {}))
    if spec.get("managed_wait_reviewer"):
        native_profiles["reviewer"] = spec["managed_wait_reviewer"]
    for name, slot in slots.items():
        _token(name, "slot name", _ROLE_NAME)
        if not isinstance(slot, Mapping):
            raise ValueError(f"Invalid slot {name!r}")
        activation, count = slot.get("activation"), slot.get("count")
        if activation not in ("startup", "demand") or type(count) is not int or count < 1:
            raise ValueError(f"Slot {name!r} needs a known activation and positive count")
        planned += count
        if activation == "startup":
            child_role = _token(slot.get("role"), "child role", _ROLE_NAME)
            revision = _token(slot.get("role_revision"), "child role revision")
            instructions = _absolute(role_paths.get(child_role), "Child instructions")
            startup.append(
                {
                    "slot": name,
                    **(
                        {"native_agent_type": native_profiles[name]}
                        if name in native_profiles
                        else {}
                    ),
                    "activation": activation,
                    "count": count,
                    "profile_label": _profile_label(child_role, revision, instructions),
                    "role": child_role,
                    "model": _token(slot.get("model"), "child model"),
                    "effort": _token(slot.get("effort"), "child effort"),
                    "instruction_path": instructions,
                    "instruction_sha256": spec.get("instruction_digests", {}).get(child_role),
                    "parent_read_argv": [
                        *reader,
                        "child",
                        "instructions",
                        "--seat",
                        alias,
                        "--slot",
                        name,
                        "--json",
                    ],
                }
            )
    if planned > cap:
        raise ValueError("The declared roster exceeds its launch-spec child capacity")
    return {
        "seat": _token(alias, "seat alias", _ROLE_NAME),
        "seat_status_argv": [*reader, "status", alias, "--json"],
        "root_role": role,
        "root_instruction_path": root_instructions,
        "planned_child_capacity": cap,
        "startup_slots": startup,
    }


_STARTUP = """Harness operator startup for this interactive terminal.

Follow the inherited permissions and approval policy. The packet and its profile labels are advisory. The planned child capacity is a roster value. Codex controls the effective limit. Read the pinned root role instructions as context for later operator work. This startup assignment authorizes only the listed startup slots.

For each listed startup slot, use direct native child spawn with clean context (fork_turns none), the exact requested model and reasoning effort, and the slot count. {native_role_guidance}Use the default native agent type where the tool requires a type. Before spawning, read the slot's pinned instructions in this parent terminal using parent_read_argv or the recorded snapshot. Compare the instruction bytes to instruction_sha256 when present. Include the full verified instruction text verbatim in the direct native assignment, with its role and a request to report READY and end the turn. A clean child can read this assignment without filesystem access. If an existing child reported a missing file, use its actual native task identity for one direct follow-up carrying the same verified text. Preserve the original child reservation. Use actual native results and report missing or unverified identity, model and effort accurately. If the tool, required clean context, exact settings or instruction access is unavailable, report the limitation and stop startup.

Leave demand slots unused. Keep work within this terminal and its new children. Automatic wake, dispatch and background jobs are outside this startup assignment. After reporting READY or the actual limitation, end this turn and leave the terminal open for the operator.

{return_guidance}

Startup packet follows.
"""


def launch_argv(
    cli_path: str, worktree: Path, spec: dict, role_paths: dict, *, alias: str
) -> list[str]:
    """Prepare the direct interactive argv without reading assets or changing host policy."""
    packet = _startup_packet(spec, role_paths, alias)
    effort = _token(spec.get("effort"), "root effort")
    native_role_guidance = ""
    if spec.get("managed_mail_handlers") or spec.get("managed_wait_reviewer"):
        native_role_guidance = (
            "For a slot with native_agent_type, use that exact native type and the slot name as "
            "task_name. Its native profile supplies the pinned instructions. Give it a short "
            "assignment to reply exactly READY and end its turn. For every other startup slot, "
            "follow the default procedure. "
        )
    if spec.get("managed_wait_reviewer"):
        return_guidance = (
            "For a later operator-authorized running job, retain its original session ID. "
            "Call harness_wait with action prepare, that handle as a string, and due_in_seconds. "
            "Only supply latest_dispatch_in_seconds when the assignment calls for a cutoff. "
            "Give the returned packet once to its named reviewer with direct native followup_task. "
            "Instruct the reviewer to wait until due_ns on the given monotonic clock and boot, "
            "then call harness_wait once with action due and that cycle. End your turn after assignment. "
            "If preparation fails, retain the handle for manual return. On return, inspect that handle first."
            " In its guarded return turn, report the observed status with harness_wait for the same cycle and handle."
        )
    else:
        return_guidance = (
            "For a later operator-authorized job, use seat_status_argv from the worktree to inspect "
            "the recorded generation, binding, startup slots and return mode. If the parent or its "
            "reviewer binding is unverified, retain the original job handle, leave the guarded WAIT "
            "unassigned and report manual return to the operator. On manual return inspect the original handle first."
        )
    from . import hybrid

    if spec.get("wait_policy") in ("auto", "open"):
        return_guidance = hybrid.ASSIGN
        if spec["wait_policy"] == "auto" and len(packet["startup_slots"]) == 1:
            return_guidance += (
                " For the sole startup reviewer request exactly one clock.sleep call with "
                "duration_ms 1000, no other tools, then only READY. "
                "End the parent turn after the spawn. On a separate READY return only acknowledge readiness and finish."
            )
    return_guidance = hybrid.guidance() + " " + return_guidance
    if spec.get("fork"):
        return_guidance += (
            " This is the first turn of a separate Harness lineage. Treat the copied conversation"
            " as history. Use this seat's pinned role, fresh children and current operator grants."
            " The source retains ownership of its jobs, handles, mail and return assignments."
        )
    guidance = _STARTUP.format(
        native_role_guidance=native_role_guidance, return_guidance=return_guidance
    )
    return [
        _absolute(cli_path, "Codex executable"),
        "--cd",
        _absolute(worktree, "Worktree"),
        "--model",
        _token(spec.get("model"), "root model"),
        "--config",
        f"model_reasoning_effort={json.dumps(effort)}",
        *(
            [
                "--config",
                'service_tier="fast"'
                if spec["service_tier"] == "priority"
                else 'service_tier="default"',
            ]
            if "service_tier" in spec and "managed_workspace_write" not in spec
            else []
        ),
        "--",
        guidance + json.dumps(packet, indent=2),
    ]


def preview_argv(argv: list[str]) -> list[str]:
    """Redact the launch-only startup packet and all pinned instruction paths."""
    if (
        len(argv) < 2
        or argv[-2] != "--"
        or not argv[-1].startswith(_STARTUP.partition("{native_role_guidance}")[0])
    ):
        raise ValueError("Expected an interactive launch argv with an advisory startup packet")
    return [*argv[:-1], "<advisory startup packet>"]


def installed_build():
    try:
        report = host_report()
        return codex_build(report) if report["native_launch_available"] else None
    except (OSError, ValueError):
        return None


def _deferred(running, installed):
    if not (
        running and installed and running.get("entry_sha256") and installed.get("entry_sha256")
    ):
        return None
    return running["entry_sha256"] != installed["entry_sha256"]


def installed_comparison(running):
    """Informational only. A new installation cannot invalidate an attached writer."""
    if not running:
        return {}
    installed = installed_build()
    return {"installed_build": installed, "upgrade_deferred": _deferred(running, installed)}


def admitted_build(row, admitted):
    if (
        admitted.get("thread") == row["native_thread"]
        and admitted.get("endpoint") == row["endpoint"]
        and row["endpoint"]
    ):
        return admitted.get("build")
    return None


def connected_builds(row, admitted, installed):
    """Describe the admission joined to the endpoint that answered presence."""
    running = admitted_build(row, admitted)
    deferred = _deferred(running, installed)
    disposition = (
        "Unknown"
        if deferred is None
        else ("Deferred until cold reconnect" if deferred else "Current")
    )
    running_version = (running or {}).get("version") or "Unknown"
    installed_version = (installed or {}).get("version") or "Unknown"
    return {
        "running_version": running_version,
        "running_sha256": (running or {}).get("entry_sha256"),
        "installed_version": installed_version,
        "installed_sha256": (installed or {}).get("entry_sha256"),
        "upgrade_deferred": deferred,
        "summary": f"Running {running_version} · Installed {installed_version} · {disposition}",
    }
