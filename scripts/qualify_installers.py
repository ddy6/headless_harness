#!/usr/bin/env python3
"""Exercise real tool installers using two verified release wheels and disposable state."""

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path

PACKAGE = "headless-harness"
RELEASES = {
    "0.0.1": "51eec219a3d441868a18f3c05cdb48a3bd32b8283a257ff90a4b63080e31fe36",
    "0.0.2": "0ab88a16d45cc1dba31e670ba2f5608d2c50a84b1f3ed4d00b8177a3f31ad1f8",
}
OLD, NEW = RELEASES
PIP_SEED = "pip-26.0.1-py3-none-any.whl"
PIP_SEED_SHA256 = "bdb1b08f4274833d62c1aa29e20907365a2ceb950410df15fc9521bad440122b"

# Seed the same legacy reservation and snapshots as launch, without asking the
# host to launch anything or creating a native identity, child or receipt.
SEED_LEGACY = """
from pathlib import Path
from harness import config, launch, store
from harness.discovery import deployment_for, discover

project = Path.cwd()
files = config.read_config(project / '.harness')
compiled = config.compile_config(files)
spec = compiled['roots']['engine']
deployment = deployment_for(discover(project))
names = {spec['role'], *(slot['role'] for slot in spec['slots'].values())}
assets = {
    deployment.directory / 'role-snapshots' / compiled['role_revisions'][name] / (name + '.md'):
        files[compiled['roles'][name]['instructions']]
    for name in names
}
launch._materialize(deployment.directory, assets)
with store.connect(deployment.directory, deployment.id) as db:
    reservation = store.reserve_launch(
        db, 'engine', expected_epoch=0, config_digest=compiled['digest'],
        role_revision=spec['role_revision'], worktree=str(project), spec=spec,
    )
    store.launch_attempt(db, reservation)
"""

INSTALLED_FILES = """
import hashlib, json, sys
from importlib.metadata import distribution

dist = distribution('headless-harness')
names = json.load(sys.stdin)
print(json.dumps({
    'version': dist.version,
    'files': {name: hashlib.sha256(dist.locate_file(name).read_bytes()).hexdigest()
              for name in names},
}))
"""

READER_ARGV = """
import json, sys
from pathlib import Path
from harness import host
from harness.discovery import deployment_for, discover

project = Path.cwd()
spec = json.load(sys.stdin)
base = deployment_for(discover(project)).directory / 'role-snapshots'
revisions = {spec['role']: spec['role_revision']}
revisions.update((slot['role'], slot['role_revision']) for slot in spec['slots'].values())
paths = {role: base / revision / (role + '.md') for role, revision in revisions.items()}
argv = host.launch_argv('/codex', project, spec, paths, alias='engine')
packet = json.loads(argv[-1].split('Startup packet follows.\\n', 1)[1])
print(json.dumps(next(row['parent_read_argv'] for row in packet['startup_slots']
                      if row['slot'] == 'reviewer')))
"""


class QualificationError(RuntimeError):
    """A redacted qualification failure safe for hosted artifacts."""


def require(condition, check):
    if not condition:
        raise QualificationError(check)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_wheel(path, version):
    require(path.name == f"headless_harness-{version}-py3-none-any.whl", "release-wheel-filename")
    require(path.is_file() and digest(path) == RELEASES[version], "release-wheel-sha256")
    with zipfile.ZipFile(path) as archive:
        return {
            name: hashlib.sha256(archive.read(name)).hexdigest()
            for name in archive.namelist()
            if not name.endswith("/")
            and (name.startswith("harness/") or name.endswith("/METADATA"))
        }


def stage_wheel(path, wheelhouse, expected):
    target = wheelhouse / path.name
    shutil.copyfile(path, target)
    require(digest(target) == expected, "staged-wheel-sha256")


def run(argv, *, cwd, env, expect=0, stdin=None):
    try:
        result = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            input=stdin or "",
            capture_output=True,
            text=True,
            errors="replace",
            timeout=120,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise QualificationError("subprocess-timeout") from None
    except OSError:
        raise QualificationError("subprocess-unavailable") from None
    require(result.returncode == expect, f"subprocess-exit-{result.returncode}-expected-{expect}")
    return result.stdout


def document(output):
    try:
        return json.loads(output)
    except json.JSONDecodeError:
        raise QualificationError("invalid-json") from None


def file_inventory(directory):
    return {
        path.relative_to(directory).as_posix(): digest(path)
        for path in directory.rglob("*")
        if path.is_file()
    }


def ledger(path):
    wal = path.with_name(path.name + "-wal")
    require(not wal.exists() or wal.stat().st_size == 0, "unexpected-wal-contents")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        return {
            "schema": db.execute("PRAGMA user_version").fetchone()[0],
            "deployment": db.execute("SELECT id FROM deployment").fetchone()[0],
            "reservations": db.execute(
                "SELECT id,lineage,epoch,phase FROM launch_intents ORDER BY id"
            ).fetchall(),
        }


def setup_env(root, git):
    tools = root / "operator-bin"
    tools.mkdir()
    (tools / "git").symlink_to(git)
    return {
        "PATH": str(tools),
        "LC_ALL": "C",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "XDG_STATE_HOME": str(root / "state"),
        "XDG_CACHE_HOME": str(root / "cache"),
        "XDG_CONFIG_HOME": str(root / "config"),
        "XDG_DATA_HOME": str(root / "data"),
        "PIP_CONFIG_FILE": os.devnull,
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PIP_NO_CACHE_DIR": "1",
        "PIP_NO_INDEX": "1",
        "PIPX_HOME": str(root / "pipx-venvs"),
        "PIPX_BIN_DIR": str(root / "pipx-bin"),
        "PIPX_MAN_DIR": str(root / "pipx-man"),
        "PIPX_DEFAULT_BACKEND": "pip",
        "PIPX_DISABLE_SHARED_LIBS_AUTO_UPGRADE": "1",
        "UV_TOOL_DIR": str(root / "uv-venvs"),
        "UV_TOOL_BIN_DIR": str(root / "uv-bin"),
        "UV_CACHE_DIR": str(root / "uv-cache"),
    }


def installer_args(name, executable, action, wheelhouse):
    package = PACKAGE if action != "downgrade" else f"{PACKAGE}=={OLD}"
    operation = "upgrade" if action == "upgrade" else "install"
    force = ["--force"] if action == "downgrade" else []
    if name == "pipx":
        return [
            executable,
            operation,
            "--python",
            sys.executable,
            "--fetch-python",
            "never",
            "--backend",
            "pip",
            *force,
            package,
        ]
    return [
        executable,
        "--no-config",
        "--offline",
        "--no-python-downloads",
        "tool",
        operation,
        "--python",
        sys.executable,
        "--no-index",
        "--find-links",
        str(wheelhouse),
        *force,
        package,
    ]


def qualify(name, executable, wheels, payloads, seed, git, root, report):
    project = root / "project"
    wheelhouse = root / "wheelhouse"
    project.mkdir()
    wheelhouse.mkdir()
    env = setup_env(root, git)
    env["PIP_FIND_LINKS"] = wheelhouse.as_uri()
    bin_dir = env["PIPX_BIN_DIR" if name == "pipx" else "UV_TOOL_BIN_DIR"]
    entry = Path(bin_dir) / "harness"
    venvs = Path(env["PIPX_HOME" if name == "pipx" else "UV_TOOL_DIR"])
    if name == "pipx":
        venvs /= "venvs"
    python = venvs / PACKAGE / "bin" / "python"

    def exec_here(*argv, expect=0, stdin=None):
        return run(argv, cwd=project, env=env, expect=expect, stdin=stdin)

    def cli(*argv, expect=0):
        result = document(exec_here(entry, *argv, "--json", expect=expect))
        require(result.get("ok") is (expect == 0), "unexpected-cli-disposition")
        return result

    def verify_version(version):
        require(exec_here(entry, "--version").strip() == f"harness {version}", "console-version")
        files = payloads[version]
        installed = document(
            exec_here(python, "-I", "-B", "-c", INSTALLED_FILES, stdin=json.dumps(list(files)))
        )
        require(installed == {"version": version, "files": files}, "installed-wheel-payload")

    def install(action):
        exec_here(*installer_args(name, executable, action, wheelhouse))

    def phase(name):
        if report["phase"] != "resolve-installer":
            report["completed_phases"].append(report["phase"])
        report["phase"] = name

    phase("tool-bootstrap")
    version = exec_here(executable, "--version").strip()
    match = re.fullmatch(r"(?:uv )?(\d+\.\d+\.\d+)(?: \([0-9a-f]+ [0-9-]+\))?", version)
    require(match is not None, "installer-version")
    report["installer_version"] = match.group(1)
    exec_here(git, "init", "--quiet", "--object-format=sha256", "--initial-branch=main")

    phase("install-v0.0.1")
    if name == "pipx":
        stage_wheel(seed, wheelhouse, PIP_SEED_SHA256)
    stage_wheel(wheels[OLD], wheelhouse, RELEASES[OLD])
    install("install")
    verify_version(OLD)
    initialized = cli("init")
    require(initialized["revision"]["algorithm"] == "sha256", "fixture-git-object-format")
    deployment_id = initialized["deployment"]
    deployment = Path(env["XDG_STATE_HOME"]) / PACKAGE / "deployments" / deployment_id
    db_path = deployment / "state.sqlite3"
    config = project / ".harness"
    original_config = file_inventory(config)
    old_status = cli("status")
    require(old_status["roots"]["engine"]["phase"] == "unlaunched", "initial-seat-state")
    preview = cli("launch", "engine", "--dry-run")
    require(preview["dry_run"] and not preview["cli_available"], "legacy-launch-preview")

    phase("seed-held-legacy-intent")
    exec_here(python, "-I", "-B", "-c", SEED_LEGACY)
    old_status = cli("status")
    baseline = ledger(db_path)
    require(len(baseline["reservations"]) == 1, "legacy-held-intent-count")
    identity = baseline["reservations"][0]
    require(identity[3] == "attempted", "legacy-held-intent-phase")
    pinned_files = file_inventory(deployment / "role-snapshots")
    require(bool(pinned_files), "legacy-pinned-instructions")
    prior_db_digest = digest(db_path)
    report["old_schema"] = baseline["schema"]

    phase("upgrade-v0.0.2")
    stage_wheel(wheels[NEW], wheelhouse, RELEASES[NEW])
    install("upgrade")
    verify_version(NEW)
    refused = cli("status", expect=3)
    require("doctor --migrate" in refused["message"], "missing-explicit-migration")
    require(digest(db_path) == prior_db_digest, "upgrade-mutated-legacy-ledger")

    phase("migrate-and-inspect")
    require(cli("doctor", "--migrate")["deployment"] == deployment_id, "migration-deployment")
    migrated = ledger(db_path)
    require(migrated["schema"] > baseline["schema"], "migration-schema-advanced")
    require(
        migrated["deployment"] == deployment_id
        and migrated["reservations"] == baseline["reservations"],
        "migration-held-intent-preserved",
    )
    copies = list((deployment / "backups").glob("*.sqlite3"))
    require(len(copies) == 1 and ledger(copies[0]) == baseline, "migration-legacy-backup")
    require(file_inventory(config) == original_config, "managed-configuration-preserved")
    require(
        file_inventory(deployment / "role-snapshots") == pinned_files, "role-snapshots-preserved"
    )
    current = cli("status")
    seat = current["roots"]["engine"]
    require(
        current["deployment"] == old_status["deployment"]
        and (seat["lineage"], seat["epoch"]) == identity[1:3],
        "status-deployment-and-generation",
    )
    require(
        seat["binding"] == "unverified" and seat["launch_state"] == "attempted",
        "status-hold-preserved",
    )
    require(
        current["wake_mode"] == "manual" and current["job_mode"] == "session-local",
        "operator-modes",
    )
    duplicate = cli("launch", "engine", expect=3)
    require("unresolved launch" in duplicate["message"], "duplicate-launch-refusal")
    denied = cli("park", "engine", expect=4)
    require(denied["category"] == "unavailable", "operator-actor-refusal")
    held = cli("doctor", "--ledger")["result"]["held"]
    require(
        len(held) == 1 and (held[0]["id"], held[0]["state"]) == (identity[0], "attempted"),
        "ledger-hold",
    )
    report["new_schema"] = migrated["schema"]

    phase("upgraded-preview-and-pinned-reader")
    preview = cli("launch", "engine", "--dry-run")
    require(
        preview["dry_run"]
        and not preview["cli_available"]
        and preview["reservation"] == "attempted",
        "upgraded-launch-preview",
    )
    require("parent_read_argv" not in json.dumps(preview["argv"]), "preview-reveals-command")
    spec = preview["resolved"]
    slot = spec["slots"]["reviewer"]
    reader = document(exec_here(python, "-I", "-B", "-c", READER_ARGV, stdin=json.dumps(spec)))
    require(
        reader
        == [
            str(python),
            "-I",
            "-m",
            "harness.cli",
            "child",
            "instructions",
            "--seat",
            "engine",
            "--slot",
            "reviewer",
            "--json",
        ],
        "reader-argv-uses-installed-interpreter",
    )
    require(shutil.which("harness", path=env["PATH"]) is None, "wrapper-exposed-in-reader-path")
    assignment = document(exec_here(*reader))
    expected_pin = pinned_files[f"{slot['role_revision']}/{slot['role']}.md"]
    require(
        assignment["ok"]
        and assignment["sha256"] == expected_pin
        and hashlib.sha256(assignment["instructions"].encode()).hexdigest() == expected_pin,
        "pinned-legacy-role-instructions",
    )
    require(
        all(assignment[key] == slot[key] for key in ("role", "role_revision", "model", "effort")),
        "pinned-legacy-role-settings",
    )

    phase("backup-and-isolated-restore")
    backup, restore = root / "backup", root / "restore"
    backed_up = cli("backup", "--to", backup)["result"]
    require(backed_up["schema_version"] == migrated["schema"], "backup-current-schema")
    snapshot = cli("recovery", "inspect", backup)["result"]
    require(
        snapshot["harness_version"] == NEW and snapshot["deployment"] == deployment_id,
        "backup-release-and-deployment",
    )
    restored = cli("restore", backup, "--to", restore)["result"]
    require(
        restored["isolated"]
        and not restored["external_mutations"]
        and restored["files"] == backed_up["files"],
        "isolated-recovery-image",
    )
    require(file_inventory(restore) == file_inventory(backup), "backup-files-preserved")
    require(file_inventory(restore / "role-snapshots") == pinned_files, "backup-role-snapshots")
    require(
        all(
            original_config.get(name) == sha
            for name, sha in file_inventory(restore / "managed").items()
        ),
        "backup-managed-files",
    )
    require(ledger(restore / "state.sqlite3") == migrated, "recovery-held-intent-preserved")
    comparison = cli("recovery", "compare", restore)["result"]
    require(
        comparison["changed_tables"] == [] and not comparison["external_mutations"],
        "restored-ledger-comparison",
    )
    report["backup_file_count"] = backed_up["files"]

    phase("reinstall-v0.0.1-and-check-rollback-limit")
    state_before = file_inventory(Path(env["XDG_STATE_HOME"]))
    restored_before = file_inventory(restore)
    (wheelhouse / wheels[NEW].name).unlink()
    install("downgrade")
    verify_version(OLD)
    refused = cli("status", expect=3)
    require("schema" in refused["message"], "old-runtime-new-schema-refusal")
    require(
        file_inventory(Path(env["XDG_STATE_HOME"])) == state_before
        and file_inventory(restore) == restored_before,
        "downgrade-mutated-migrated-state",
    )
    require(file_inventory(config) == original_config, "downgrade-mutated-managed-configuration")
    phase("complete")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--old-wheel", type=Path, required=True)
    parser.add_argument("--new-wheel", type=Path, required=True)
    parser.add_argument("--installer", choices=["pipx", "uv", "both"], default="both")
    parser.add_argument("--pip-seed-wheel", type=Path, help=f"offline pipx seed ({PIP_SEED})")
    parser.add_argument("--pipx", default="pipx", help="pipx executable or absolute path")
    parser.add_argument("--uv", default="uv", help="uv executable or absolute path")
    parser.add_argument("--output", type=Path, help="write the redacted JSON report here")
    args = parser.parse_args(argv)
    report = {
        "schema": 1,
        "platform": {
            "system": platform.system(),
            "architecture": platform.machine(),
            "python": platform.python_version(),
        },
        "wheel_sha256": {},
        "fixture": {
            "git_object_format": "sha256",
            "native_launch": "unexercised",
            "held_launch": "synthetic legacy reservation without a native identity",
            "runtime_actors": "operator refusal only",
        },
        "installers": {},
    }
    try:
        wheels = {OLD: args.old_wheel, NEW: args.new_wheel}
        payloads = {version: read_wheel(path, version) for version, path in wheels.items()}
        report["wheel_sha256"] = RELEASES.copy()
        git = shutil.which("git")
        require(git is not None, "git-unavailable")
        installers = ("pipx", "uv") if args.installer == "both" else (args.installer,)
        seed = args.pip_seed_wheel
        for name in installers:
            row = report["installers"][name] = {
                "phase": "resolve-installer",
                "completed_phases": [],
                "ok": False,
            }
            try:
                executable = shutil.which(getattr(args, name))
                require(executable is not None, "installer-unavailable")
                if name == "pipx":
                    require(seed is not None and seed.name == PIP_SEED, "pip-seed-wheel-filename")
                    require(
                        seed.is_file() and digest(seed) == PIP_SEED_SHA256, "pip-seed-wheel-sha256"
                    )
                    row["pip_seed_sha256"] = PIP_SEED_SHA256
                with tempfile.TemporaryDirectory(prefix=f"harness-{name}-") as scratch:
                    qualify(
                        name,
                        Path(executable).absolute(),
                        wheels,
                        payloads,
                        seed,
                        git,
                        Path(scratch).resolve(),
                        row,
                    )
                row["ok"] = True
            except QualificationError as error:
                row["failure"] = str(error)
            except (OSError, KeyError, ValueError, sqlite3.Error) as error:
                row["failure"] = type(error).__name__
        report["ok"] = all(row["ok"] for row in report["installers"].values())
    except QualificationError as error:
        report.update(ok=False, failure=str(error))
    except (OSError, zipfile.BadZipFile) as error:
        report.update(ok=False, failure=type(error).__name__)
    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
