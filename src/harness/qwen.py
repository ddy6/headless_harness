"""Resolve the interactive npm Qwen CLI without starting a session."""

import hashlib
import json
import os
import platform
import re
import selectors
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _probe(argv, home):
    with subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd=home,
        env={"HOME": home, "PATH": os.defpath, "LANG": "C", "NO_COLOR": "1"},
        start_new_session=True,
    ) as proc:
        output = bytearray()
        deadline = time.monotonic() + 5
        try:
            with selectors.DefaultSelector() as reader:
                reader.register(proc.stdout, selectors.EVENT_READ)
                while reader.select(max(0, deadline - time.monotonic())):
                    chunk = os.read(proc.stdout.fileno(), 16384)
                    if not chunk:
                        if proc.wait(timeout=max(0, deadline - time.monotonic())) == 0:
                            return output.decode().strip()
                        break
                    output.extend(chunk)
                    if len(output) > 262144 or time.monotonic() >= deadline:
                        break
            raise ValueError("Qwen host probe failed or exceeded its bounds.")
        finally:
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def operations(available=False, reference=False):
    def record(name, state, reason, evidence="operator-adapter"):
        return {"operation": name, "status": state, "reason": reason, "evidence": evidence}

    rows = [
        record(
            "launch",
            "supported" if available else "unavailable",
            "Interactive interface verified." if available else "Build discovery required.",
            "local-interface",
        ),
        record(
            "authentication-ui",
            "supported" if reference else "unverified",
            "Observed on a disposable PTY." if reference else "No matching fixture.",
            "exact-build-fixture" if reference else "operator-adapter",
        ),
        record(
            "acp-initialize",
            "supported" if reference else "unverified",
            "Protocol 1 advertised loadSession." if reference else "No matching fixture.",
            "exact-build-fixture" if reference else "operator-adapter",
        ),
        record(
            "role-delivery", "unverified", "Appended instructions requested; no native readback."
        ),
        record("effective-model", "unverified", "No authenticated settings readback."),
        record("session-capture", "unverified", "No attested interactive session identity."),
        record(
            "exact-resume", "unavailable", "No verified binding or positive exact-resume probe."
        ),
        record("native-name", "unverified", "TTY title and native session name are separate."),
        record("reattach", "unverified", "Native writer ownership has not been attested."),
    ]
    # Transport evidence is pinned with the launch spec. It does not grant a
    # managed operation or attribute activity to the interactive generation.
    for name, transport, observed in (
        (
            "concurrent-session-access",
            "acp/pty",
            "A second client prompted the loaded session between two successful turns on the original PTY.",
        ),
        ("session-replay", "acp", "Loading the same ID replayed prior session and tool updates."),
        ("tool-events", "acp", "Session updates carried tool IDs, completion and end_turn."),
        ("agent-result", "acp", "The parent tool invocation returned the native agent result."),
        ("shell-result", "acp", "The foreground tool returned command output and exit status."),
        (
            "background-start",
            "acp",
            "The background tool returned a PID and start acknowledgement.",
        ),
        (
            "optional-counters",
            "headless",
            "Supplied counters appeared in the result. Missing counters produced zeros with no total.",
        ),
    ):
        rows.append(
            {
                **record(
                    name,
                    "observed" if reference else "unverified",
                    observed if reference else "No matching fixture.",
                    "exact-build-fixture" if reference else "operator-adapter",
                ),
                "transport": transport,
            }
        )
    for name, reason, probe in (
        (
            "managed-writer",
            "Session identity cannot establish exclusive foreground control.",
            "Bind the interactive endpoint and demonstrate rejection of a second writer.",
        ),
        (
            "managed-access",
            "The operator owns native approval and trust prompts.",
            "Verify effective sandbox and approval settings on the bound writer.",
        ),
        (
            "effort",
            "No effective reasoning setting readback.",
            "Read the applied setting from the bound session.",
        ),
        (
            "children",
            "A parent tool result carries no independent child grant.",
            "Bind both endpoints and verify an addressed return from the authorized child.",
        ),
        (
            "mail",
            "No authenticated Qwen sender or recipient binding.",
            "Verify both endpoints and deliver once across replay and reconnect.",
        ),
        (
            "wait",
            "No bound reviewer and original-handle return.",
            "Demonstrate one authorized wake followed by inspection of the original job.",
        ),
        (
            "jobs",
            "A background start acknowledgement carries no durable completion proof.",
            "Inspect the original handle after disconnect and distinguish exit, cancel and unknown.",
        ),
        (
            "graphs",
            "Managed dispatch requires a bound writer and fresh turn evidence.",
            "Separate live delivery from replay and complete the reserved occurrence once.",
        ),
        (
            "fork",
            "No independent fork with a verified turn boundary.",
            "Verify a distinct session excluding in-flight and later parent turns.",
        ),
        (
            "usage",
            "No covered token observation for a bound interactive turn.",
            "Verify opt-in turn attribution and deduplication with missing counters kept unknown.",
        ),
    ):
        rows.append({**record(name, "unavailable", reason), "next_probe": probe})
    return rows


def host_report():
    search = os.pathsep.join(path for path in os.get_exec_path() if os.path.isabs(path))
    launcher = shutil.which("qwen", path=search) if search else None
    node = shutil.which("node", path=search) if search else None
    build = {
        "adapter": "qwen-operator-v1",
        "platform": platform.platform(),
        "launcher": os.path.abspath(launcher) if launcher else None,
    }
    version = problem = None
    reference = False
    try:
        if not launcher or not node:
            raise ValueError("Qwen and Node must both be available on the terminal PATH.")
        entry, runtime = Path(launcher).resolve(strict=True), Path(node).resolve(strict=True)
        manifest = entry.parent / "package.json"
        metadata = json.loads(manifest.read_bytes())
        if not isinstance(metadata, dict):
            raise ValueError("Unrecognized Qwen package.")
        bins = metadata.get("bin")
        if (
            metadata.get("name") != "@qwen-code/qwen-code"
            or not isinstance(bins, dict)
            or not isinstance(bins.get("qwen"), str)
            or (manifest.parent / bins["qwen"]).resolve() != entry
        ):
            raise ValueError("The selected launcher does not match the Qwen Code npm package.")
        hashes = (digest(entry), digest(runtime), digest(manifest))
        build.update(
            entry=str(entry),
            runtime=str(runtime),
            entry_sha256=hashes[0],
            runtime_sha256=hashes[1],
            manifest_sha256=hashes[2],
        )
        with tempfile.TemporaryDirectory(prefix="harness-host-") as home:
            native = [str(runtime), str(entry)]
            runtime_version = _probe([str(runtime), "--version"], home)
            reported = _probe([*native, "--version"], home)
            if (
                not re.fullmatch(r"v\d+\.\d+\.\d+", runtime_version)
                or not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][\w.-]+)?", reported)
                or reported != metadata.get("version")
            ):
                raise ValueError("Version probe disagrees with the selected package or runtime.")
            help_text = _probe([*native, "--help"], home)
            if (
                "Usage: qwen" not in help_text
                or "--append-system-prompt " not in help_text
                or "--model " not in help_text
            ):
                raise ValueError("Required Qwen interactive options are unavailable.")
        if (
            Path(launcher).resolve() != entry
            or Path(node).resolve() != runtime
            or hashes != (digest(entry), digest(runtime), digest(manifest))
        ):
            raise ValueError("Qwen executable or runtime changed during discovery.")
        version = reported
        build.update(version=version, runtime_version=runtime_version)
        reference = (
            hashes
            == (
                "1c59e53de118f31d0e48c9b5cac68572fb1587c04801465eabeed136fb1264ee",
                "20a18709f0154d668f1bd6f6ea8c2a7ae001447b4b2c339732f22e57a8767a55",
                "bf77c4f6996ff6ae35ad30d2a70e1576785004883e90ecce59d3557fe80a720e",
            )
            and platform.mac_ver()[0] == "26.2"
            and platform.machine() == "arm64"
        )
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        problem = str(exc) if type(exc) is ValueError else "Qwen host files or probe unavailable."
    return {
        "provider": "qwen",
        "cli_path": build["launcher"],
        "cli_version": version,
        "build": build,
        "native_launch_available": problem is None,
        "launch_problem": problem,
        "operations": operations(problem is None, reference),
    }


def launch_argv(build, model, instructions):
    if "\0" in instructions:
        raise ValueError("Qwen instructions cannot contain a NUL character.")
    argv = [build.get("runtime", "node"), build.get("entry", "qwen")]
    if model is not None:
        argv.append("--model=" + model)
    return [*argv, "--append-system-prompt=" + instructions]
