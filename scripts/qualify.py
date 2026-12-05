"""Qualify an installed Harness wheel in disposable repositories without opening Codex sessions."""

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import tomllib
from collections import Counter
from copy import deepcopy
from pathlib import Path, PurePosixPath
from zipfile import BadZipFile, ZipFile

VERSION = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())[
    "project"
]["version"]
SEATS = ("engine", "engine-east", "engine-west", "review")
LEGACY_MODELS = {
    "luna": ("gpt-5.6-luna", ("medium", "high", "low")),
    "engineer": ("gpt-5.6-sol", ("xhigh", "high", "medium")),
    "integrator": ("gpt-5.5", ("high", "medium", "xhigh")),
    "communicator": ("gpt-5.6-terra", ("medium", "low", "high")),
    "deep-review": ("gpt-5.5", ("high", "medium", "xhigh")),
}
NATIVE_ROWS = (
    "independent_native_terminals_and_ready",
    "authenticated_actor_and_writer",
    "in_turn_native_peer_exchange",
    "manual_parent_reentry_and_owned_inspection",
    "guarded_automatic_parent_return",
    "durable_job_and_live_successor",
    "native_retire_and_recreate",
    "independent_maintainer_pilot",
    "cold_process_p95",
)


class QualificationError(RuntimeError):
    """A failed qualification phase, using controlled labels only."""


def check(condition, phase):
    if not condition:
        raise QualificationError(phase)


def run(argv, cwd, env, phase, *, codes=(0,), stdin=None):
    try:
        input_option = {"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}
        proc = subprocess.run(
            argv, cwd=cwd, env=env, capture_output=True, timeout=15, **input_option
        )
    except (OSError, subprocess.TimeoutExpired):
        raise QualificationError(phase) from None
    check(proc.returncode in codes, phase)
    return proc


def parse(data, phase):
    try:
        result = json.loads(data)
    except (ValueError, UnicodeError):
        raise QualificationError(phase) from None
    check(isinstance(result, dict), phase)
    return result


class Pilot:
    def __init__(self, directory, python, *, codex, use_host_codex):
        self.directory = directory
        self.python = [python, "-I", "-B"]
        git_path = shutil.which("git")
        check(bool(git_path), "git-unavailable")
        self.git_path = Path(git_path).absolute()
        tools = directory / "bin"
        tools.mkdir()
        (tools / "git").symlink_to(self.git_path)
        if codex is not None:
            check(
                codex.is_absolute() and codex.is_file() and os.access(codex, os.X_OK),
                "codex-executable",
            )
            (tools / "codex").symlink_to(codex)
        path = str(tools)
        if use_host_codex:
            path += os.pathsep + os.environ.get("PATH", os.defpath)
        self.env = {
            "PATH": path,
            "LANG": "C",
            "XDG_STATE_HOME": str(directory / "state"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        }

    def cli(self, cwd, *args, phase, codes=(0,)):
        proc = run(
            [*self.python, "-m", "harness.cli", *args, "--json"], cwd, self.env, phase, codes=codes
        )
        result = parse(proc.stdout, phase)
        check(result.get("schema") == 1 and result.get("ok") is (proc.returncode == 0), phase)
        return proc.returncode, result

    def git(self, cwd, *args):
        return (
            run(
                [
                    self.git_path,
                    "-c",
                    "user.name=Harness Fixture",
                    "-c",
                    "user.email=fixture@example.invalid",
                    *args,
                ],
                cwd,
                self.env,
                "disposable-git-fixture",
            )
            .stdout.decode("ascii")
            .strip()
        )

    def make_repo(self, name):
        path = self.directory / name
        path.mkdir()
        self.git(path, "init", "-q", "--object-format=sha256", "--initial-branch=main")
        self.git(
            path,
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "fixture base",
        )
        revision = self.git(path, "rev-parse", "--show-object-format", "HEAD").splitlines()
        check(
            len(revision) == 2
            and revision[0] == "sha256"
            and re.fullmatch(r"[0-9a-f]{64}", revision[1]),
            "fixture-revision",
        )
        return path


_INSTALLED_FILES = """import hashlib, importlib.metadata, importlib.util, json, sys
from pathlib import Path
dist = importlib.metadata.distribution('headless-harness')
root = Path(dist.locate_file('harness')).resolve()
spec = importlib.util.find_spec('harness')
if Path(spec.origin).resolve() != root / '__init__.py':
    sys.exit(1)
def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()
names = json.load(sys.stdin)
files = {name: digest(Path(dist.locate_file(name))) for name in names}
package = sorted('harness/' + p.relative_to(root).as_posix() for p in root.rglob('*')
                 if p.is_file() and '__pycache__' not in p.parts)
print(json.dumps({'version': dist.version, 'files': files, 'package': package}))
"""


def wheel_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_install(pilot, wheel, version=VERSION):
    fields = "installed-wheel-payload"
    metadata = f"headless_harness-{version}.dist-info"
    try:
        with ZipFile(wheel) as archive:
            names = [item.filename for item in archive.infolist() if not item.is_dir()]
            check(len(names) == len(set(names)), fields)
            check(
                all(
                    PurePosixPath(name).parts[0] in {"harness", metadata}
                    and all(part not in {"", ".", ".."} for part in name.split("/"))
                    for name in names
                ),
                fields,
            )
            check(
                {
                    f"{metadata}/WHEEL",
                    f"{metadata}/METADATA",
                    "harness/cli.py",
                    "harness/__init__.py",
                }
                <= set(names),
                fields,
            )
            expected = {
                name: hashlib.sha256(archive.read(name)).hexdigest()
                for name in names
                if name != f"{metadata}/RECORD"
            }
    except (OSError, BadZipFile, ValueError, IndexError):
        raise QualificationError(fields) from None
    raw = run(
        [*pilot.python, "-c", _INSTALLED_FILES],
        pilot.directory,
        pilot.env,
        fields,
        stdin=json.dumps(list(expected)).encode(),
    )
    actual = parse(raw.stdout, fields)
    check(actual.get("version") == version and actual.get("files") == expected, fields)
    check(
        actual.get("package") == sorted(name for name in expected if name.startswith("harness/")),
        fields,
    )


def fingerprints(directory):
    return {
        path.relative_to(directory).as_posix(): wheel_digest(path)
        for path in directory.rglob("*")
        if path.is_file()
    }


def model_profile(models, default_code):
    if default_code == 0:
        return "default-catalog" if models else "default-offline", {}
    replacements = {}
    for role, (model, preferred) in LEGACY_MODELS.items():
        supported = models.get(model, [])
        chosen = next((effort for effort in preferred if effort in supported), None)
        check(chosen is not None, "legacy-catalog-models-unavailable")
        replacements[role] = (model, chosen)
    return "legacy-bundled-pilot", replacements


def configure_models(project, replacements):
    if not replacements:
        return
    source = project / ".harness/team.toml"
    text = source.read_text(encoding="utf-8")
    for role, (model, effort) in replacements.items():
        pattern = rf"(?m)(^\[roles\.{re.escape(role)}\]\n[^[]*?^model = )\"[^\"]+\"\n(^effort = )\"[^\"]+\""
        text, replacements_count = re.subn(
            pattern, lambda match: f'{match[1]}"{model}"\n{match[2]}"{effort}"', text, count=1
        )
        check(replacements_count == 1, "legacy-fixture-manifest")
    roles = tomllib.loads(text)["roles"]
    check(
        all(
            (roles[role]["model"], roles[role]["effort"]) == values
            for role, values in replacements.items()
        ),
        "legacy-fixture-manifest",
    )
    source.write_text(text, encoding="utf-8")


def _identity_keys(row):
    return (
        *((kind, row[kind]) for kind in ("alias", "lineage", "parent")),
        *(("message", item["id"]) for item in row["messages"]),
        *(("attempt", item["id"]) for item in row["attempts"]),
        *(("job", item["id"]) for item in row["jobs"]),
        *(("lease", item["lease"]) for item in row["jobs"]),
    )


def predecessor_preview(records, allowed_aliases):
    """Copy synthetic handoffs into a review-only plan, keeping duplicate identities held."""
    rows = deepcopy(records)
    identifiers = Counter(key for row in rows for key in _identity_keys(row))
    plan = {"review": [], "held": []}
    for row in rows:
        reasons = []
        if row["alias"] not in allowed_aliases:
            reasons.append("unmapped-seat")
        if any(identifiers[key] > 1 for key in _identity_keys(row)):
            reasons.append("duplicate-identity")
        if row["writer"] != "released":
            reasons.append("writer-unverified")
        if any(
            item["state"] not in {"pending", "acked", "declined", "expired"}
            for item in row["messages"]
        ):
            reasons.append("message-unresolved")
        if any(item["state"] not in {"confirmed", "denied"} for item in row["attempts"]):
            reasons.append("attempt-unresolved")
        if any(
            (item["owner"], item["epoch"]) != (row["parent"], row["epoch"])
            or item["state"] not in {"finished", "cancelled"}
            for item in row["jobs"]
        ):
            reasons.append("lease-unresolved")
        plan["held" if reasons else "review"].append({"predecessor": row, "reasons": reasons})
    return plan


def pilot_layout(pilot):
    main = pilot.make_repo("pilot")
    linked = pilot.directory / "pilot-linked"
    pilot.git(main, "worktree", "add", "-q", "-b", "linked-fixture", str(linked))
    independent = pilot.make_repo("pilot-import")
    _, host = pilot.cli(main, "doctor", "--host", phase="doctor-host")
    models = host["host"].get("models") or {}
    deployments = [
        pilot.cli(path, "init", phase="first-install")[1]["deployment"]
        for path in (main, linked, independent)
    ]
    check(
        deployments[0] == deployments[1] and deployments[0] != deployments[2],
        "linked-and-independent-deployments",
    )
    before = fingerprints(main / ".harness")
    default_code, default = pilot.cli(
        main, "launch", "engine", "--dry-run", phase="default-launch-preview", codes=(0, 2)
    )
    check(fingerprints(main / ".harness") == before, "default-preview-is-read-only")
    if default_code == 2:
        message = default.get("message", "")
        check(
            models
            and "codex-bundled" in message
            and ("is absent" in message or "not supported" in message),
            "default-catalog-rejection",
        )
    profile, replacements = model_profile(models, default_code)
    for path in (main, linked, independent):
        configure_models(path, replacements)

    pilot.cli(main, "role", "create", "pilot-engineer", "--from", "engineer", phase="create-role")
    pilot.cli(
        main,
        "role",
        "slot",
        "add",
        "pilot-engineer",
        "relay",
        "--role",
        "communicator",
        "--on",
        "startup",
        phase="create-startup-slot",
    )
    pilot.cli(
        main,
        "role",
        "mail",
        "set",
        "pilot-engineer",
        "--primary",
        "relay",
        "--fallback",
        "reviewer",
        phase="create-role-route",
    )
    _, saved = pilot.cli(
        main, "role", "save", "pilot-engineer", "--as", "shared-engineer", phase="save-pinned-role"
    )
    pin = saved["result"]
    check(re.fullmatch(r"shared-engineer@[1-9][0-9]*", pin), "role-pin-format")
    pins = []
    for project in (main, linked, independent):
        before = fingerprints(project / ".harness")
        _, preview = pilot.cli(project, "role", "import", pin, phase="preview-role-import")
        check(
            preview["dry_run"]
            and preview["files"]
            and before == fingerprints(project / ".harness"),
            "role-import-preview-is-read-only",
        )
        pilot.cli(project, "role", "import", pin, "--apply", phase="apply-role-import")
        _, listing = pilot.cli(project, "role", "list", phase="inspect-pinned-role")
        pins.append(listing["role_revisions"]["shared-engineer"])
    check(
        pins[0] == pins[1] == pins[2] and re.fullmatch(r"[0-9a-f]{64}", pins[0]),
        "role-pin-round-trip",
    )

    pilot.cli(main, "root", "set", "engine", "--role", "shared-engineer", phase="configure-engine")
    for seat in ("engine-east", "engine-west"):
        path = os.path.relpath(linked, main) if seat == "engine-east" else "."
        pilot.cli(
            main,
            "root",
            "add",
            seat,
            "--role",
            "shared-engineer",
            "--worktree",
            path,
            phase="configure-additional-engine",
        )
    pilot.cli(
        main,
        "role",
        "slot",
        "add",
        "integrator",
        "specialist",
        "--role",
        "deep-review",
        "--on",
        "demand",
        phase="configure-coordinator-specialist",
    )
    status = pilot.cli(main, "status", phase="inspect-four-roots")[1]
    check(set(status["roots"]) == set(SEATS), "four-pilot-roots")
    check(status["job_mode"] == "session-local", "session-local-jobs")
    before = fingerprints(pilot.directory / "state")
    for seat in SEATS:
        _, preview = pilot.cli(main, "launch", seat, "--dry-run", phase="pilot-launch-preview")
        slots = preview["resolved"]["slots"]
        check(
            status["roots"][seat]["phase"] == "unlaunched"
            and preview["dry_run"]
            and preview["actor_mode"] == "operator-only"
            and preview["wake_mode"] == "manual"
            and (
                slots["reviewer"]["activation"],
                slots["relay"]["activation"],
                slots["specialist"]["activation"],
            )
            == ("startup", "startup", "demand")
            and preview["resolved"]["peer_mail_handlers"] == ["relay", "reviewer"]
            and preview["argv"][-1] == "<advisory startup packet>"
            and Path(preview["worktree"]) == (linked if seat == "engine-east" else main),
            "pilot-roster-and-redaction",
        )
    check(fingerprints(pilot.directory / "state") == before, "pilot-preview-is-read-only")
    return (
        main,
        independent,
        deployments,
        host["host"],
        {
            "profile": profile,
            "default_preview_exit": default_code,
            "seats_previewed": len(SEATS),
            "linked_and_independent_imports": 2,
            "role_revision_pinned": True,
        },
    )


def verify_disabled(pilot, main):
    operations = (
        ("mail", "send", "--to", "review", "--kind", "fixture", "--file", "unused.json"),
        ("inbox", "claim", "fixture"),
        ("inbox", "ack", "fixture"),
        ("child", "request", "specialist"),
        ("job", "start", "--", "unreachable-fixture-command"),
        ("job", "cancel", "fixture"),
        ("handoff", "prepare"),
        *((action, "engine") for action in ("park", "resume", "refresh", "retire")),
    )
    before = fingerprints(pilot.directory / "state")
    for arguments in operations:
        _, output = pilot.cli(main, *arguments, phase="runtime-operation-refusal", codes=(4,))
        check(output.get("category") == "unavailable", "runtime-operation-refusal")
    check(fingerprints(pilot.directory / "state") == before, "runtime-refusal-is-read-only")
    return len(operations)


_INTERRUPT_RESERVATION = """import os
from pathlib import Path
from harness import store
from harness.discovery import discover, deployment_for
repo = discover(Path.cwd())
deployment = deployment_for(repo)
with store.connect(deployment.directory, deployment.id) as db:
    intent = store.reserve_launch(db, 'engine', expected_epoch=0, config_digest='fixture',
                                  role_revision='fixture', worktree=str(repo.worktree))
    store.reserve_effect(db, 'fixture-unknown', intent['lineage'], intent['epoch'], 'fixture', {})
    os._exit(67)
"""


def verify_recovery(pilot, main, independent, deployments):
    baseline, snapshot, restored = (
        pilot.directory / name for name in ("baseline", "held", "recovery")
    )
    pilot.cli(main, "backup", "--to", str(baseline), phase="backup-before-fault")
    run(
        [*pilot.python, "-c", _INTERRUPT_RESERVATION],
        main,
        pilot.env,
        "fixture-abrupt-exit",
        codes=(67,),
    )
    pilot.cli(main, "status", phase="read-only-held-wal", codes=(5,))
    pilot.cli(main, "doctor", "--migrate", phase="checkpoint-original-ledger")
    holds = pilot.cli(main, "doctor", "--ledger", phase="inspect-held-reservations")[1]["result"][
        "held"
    ]
    check(
        Counter((row["kind"], row["state"]) for row in holds)
        == {("launch", "reserved"): 1, ("effect", "unknown"): 1},
        "original-held-reservations",
    )
    pilot.cli(main, "launch", "engine", phase="duplicate-occupied-launch", codes=(3,))
    same = pilot.cli(main, "doctor", "--ledger", phase="check-no-replay")[1]["result"]["held"]
    check(same == holds, "duplicate-removes-no-hold")

    _, compare = pilot.cli(main, "recovery", "compare", str(baseline), phase="compare-older-backup")
    check(
        {"effects", "launch_intents", "generations"} <= set(compare["result"]["changed_tables"]),
        "preserve-newer-ledger",
    )
    pilot.cli(main, "backup", "--to", str(snapshot), phase="backup-held-ledger")
    _, copy = pilot.cli(
        independent, "restore", str(snapshot), "--to", str(restored), phase="isolated-restore"
    )
    _, inspection = pilot.cli(
        independent, "recovery", "inspect", str(restored), phase="inspect-isolated-restore"
    )
    _, equivalent = pilot.cli(
        main, "recovery", "compare", str(restored), phase="compare-isolated-restore"
    )
    _, other = pilot.cli(independent, "doctor", "--ledger", phase="check-independent-deployment")
    check(
        copy["result"]["isolated"] is True
        and copy["result"]["external_mutations"] is False
        and inspection["result"]["deployment"] == deployments[0]
        and inspection["result"]["git_revision"]["algorithm"] == "sha256"
        and equivalent["result"]["changed_tables"] == []
        and other["result"]["held"] == [],
        "restored-original-and-independent-state",
    )
    return {
        "injection": "synthetic-ledger-reservation-and-process-exit",
        "held": len(holds),
        "duplicate_reservation_refused": True,
        "restored_image_isolated": True,
        "independent_state": True,
    }


def preview_example():
    def record(alias, index):
        return {
            "alias": alias,
            "lineage": f"fixture-lineage-{index}",
            "parent": f"fixture-parent-{index}",
            "epoch": 3,
            "writer": "released",
            "messages": [{"id": f"fixture-message-{index}", "state": "acked"}],
            "attempts": [{"id": f"fixture-attempt-{index}", "state": "confirmed"}],
            "jobs": [
                {
                    "id": f"fixture-job-{index}",
                    "lease": f"fixture-lease-{index}",
                    "owner": f"fixture-parent-{index}",
                    "epoch": 3,
                    "state": "finished",
                }
            ],
        }

    rows = [record(seat, index) for index, seat in enumerate(SEATS)]
    rows[1]["attempts"][0]["state"] = "unknown"
    rows[2]["jobs"][0]["state"] = "running"
    rows[3]["jobs"][0]["epoch"] = 2
    original = deepcopy(rows)
    result = predecessor_preview(rows, SEATS)
    check(
        rows == original
        and [item["predecessor"] for group in result.values() for item in group] == original,
        "preserve-predecessor-records",
    )
    check(len(result["review"]) == 1 and len(result["held"]) == 3, "isolate-ambiguous-predecessors")
    return {"reviewable": 1, "held": 3, "record_identity_preserved": True, "imported": 0}


def qualify(pilot, wheel):
    verify_install(pilot, wheel)
    main, independent, deployments, host, layout = pilot_layout(pilot)
    predecessor = preview_example()
    disabled = verify_disabled(pilot, main)
    recovery = verify_recovery(pilot, main, independent, deployments)
    cli_version = host.get("cli_version")
    return {
        "installed_payload_verified": True,
        "version": VERSION,
        "host": {
            "system": {"Darwin": "macos", "Linux": "linux"}.get(platform.system(), "other"),
            "architecture": {"arm64": "arm64", "aarch64": "arm64", "x86_64": "x86_64"}.get(
                platform.machine(), "other"
            ),
            "codex_version": cli_version
            if isinstance(cli_version, str)
            and re.fullmatch(r"\d{1,4}\.\d{1,4}\.\d{1,4}", cli_version)
            else None,
            "codex_local_cli_available": host.get("native_launch_available") is True,
            "bundled_catalog_available": bool(host.get("models")),
        },
        "fixture_object_format": "sha256",
        "runtime_modes": {"actor": "operator-only", "return": "manual", "job": "session-local"},
        "pilot": layout,
        "predecessor_preview": predecessor,
        "unsupported_mutations_exit_4": disabled,
        "recovery": recovery,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--python", type=Path, required=True, help="interpreter with exactly this wheel installed"
    )
    parser.add_argument("--wheel", type=Path, required=True)
    parser.add_argument(
        "--verify-payload-version", help="only compare this installed version against its wheel"
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--codex", type=Path, help="absolute path to a local Codex executable for passive probing"
    )
    source.add_argument("--no-codex", action="store_true", help="run with only Git on PATH")
    args = parser.parse_args(argv)
    report = {
        "schema": 1,
        "mode": "disposable-local-qualification",
        "unobserved": {row: "not-run" for row in NATIVE_ROWS},
    }
    try:
        wheel = args.wheel.absolute()
        report["wheel_sha256"] = wheel_digest(wheel)
        with tempfile.TemporaryDirectory(prefix="harness-qualification-") as tmp:
            pilot = Pilot(
                Path(tmp).resolve(),
                args.python.absolute(),
                codex=args.codex,
                use_host_codex=not args.no_codex,
            )
            if args.verify_payload_version:
                verify_install(pilot, wheel, args.verify_payload_version)
                print("Verified installed pilot payload")
                return 0
            report.update(qualify(pilot, wheel))
        check(report["wheel_sha256"] == wheel_digest(wheel), "wheel-changed-during-qualification")
        report["outcome"] = "reduced-fixture-passed"
    except QualificationError as error:
        report.update(outcome="failed", phase=str(error))
    except (OSError, UnicodeError, KeyError, TypeError, ValueError):
        report.update(outcome="failed", phase="invalid-fixture-or-input")
    print(json.dumps(report, indent=2, sort_keys=True))
    return int(report["outcome"] == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
