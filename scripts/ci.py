"""Run local and hosted checks, then smoke-test the distributable wheel."""

import argparse
import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from urllib.parse import unquote, urlsplit
from venv import EnvBuilder

ROOT = Path(__file__).resolve().parents[1]


def check_revision(root: Path, event_oid: str | None) -> None:
    object_format, head = subprocess.check_output(
        ["git", "rev-parse", "--show-object-format", "HEAD"], cwd=root, text=True
    ).splitlines()
    if event_oid:
        expected = subprocess.check_output(
            ["git", "rev-parse", "--verify", "--end-of-options", f"{event_oid}^{{commit}}"],
            cwd=root,
            text=True,
        ).strip()
        if head != expected:
            raise ValueError(f"Checked out {head}, event requires {expected}")
    print(f"Checking {object_format} commit {head}", flush=True)


def run(*args: str | Path, cwd: Path = ROOT, env_updates: dict[str, str] | None = None) -> None:
    print("+", *(str(arg) for arg in args), flush=True)
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env.update(env_updates or {})
    subprocess.run(args, cwd=cwd, env=env, check=True)


def check_doc_links(root: Path) -> None:
    listing = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "*.md"],
        cwd=root,
    )
    for item in filter(None, listing.split(b"\x00")):
        page = root / os.fsdecode(item)
        if not page.is_file():
            continue
        fenced = False
        for number, line in enumerate(page.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith(("```", "~~~")):
                fenced = not fenced
                continue
            if fenced:
                continue
            for match in re.finditer(r"\]\((?:<([^>]+)>|([^\s)]+))(?:\s+\"[^\"]*\")?\)", line):
                target = urlsplit(match[1] or match[2])
                if target.scheme or target.netloc or not target.path:
                    continue
                path = unquote(target.path)
                base = root if path.startswith("/") else page.parent
                dest = (base / path.lstrip("/")).resolve()
                if not dest.is_relative_to(root) or not dest.exists():
                    raise ValueError(f"{page.relative_to(root)}:{number}: missing repo link {path}")


def project_version(root: Path, tag: str | None) -> str | None:
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    if "project" not in config:
        if tag or "build-system" in config or (root / "src/harness").exists():
            raise ValueError("Package or release checks require [project] with a version")
        return None
    version = config["project"].get("version")
    if not isinstance(version, str) or not version:
        raise ValueError("Declare a static project version for wheel verification")
    if tag and (not re.fullmatch(r"v\d+\.\d+\.\d+", tag) or tag != f"v{version}"):
        raise ValueError(f"Release tag {tag!r} must match project version {version!r}")
    return version


def smoke_wheel(
    root: Path,
    temp: Path,
    version: str,
    *,
    source_epoch: str | None = None,
    measurements: Path | None = None,
    qualification: Path | None = None,
) -> Path:
    wheels = temp / "wheelhouse"
    run(
        sys.executable,
        "-I",
        "-m",
        "pip",
        "wheel",
        "--no-deps",
        "--no-build-isolation",
        "--wheel-dir",
        wheels,
        root,
        cwd=temp,
        env_updates={"SOURCE_DATE_EPOCH": source_epoch} if source_epoch else None,
    )
    (wheel,) = wheels.glob("*.whl")
    env = temp / "installed"
    EnvBuilder(with_pip=True).create(env)
    python = env / "bin/python"
    run(python, "-I", "-m", "pip", "install", "--disable-pip-version-check", wheel, cwd=temp)
    run(python, "-I", "-m", "pip", "check", cwd=temp)
    name = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["name"]
    run(
        python,
        "-I",
        "-c",
        "from importlib.metadata import version; import sys; "
        "sys.exit(version(sys.argv[1]) != sys.argv[2])",
        name,
        version,
        cwd=temp,
    )
    run(env / "bin/harness", "--help", cwd=temp)
    if name == "headless-harness":
        run(sys.executable, "-I", ROOT / "scripts/scan_wheel.py", wheel, "--source", root, cwd=temp)
        run(python, "-I", root / "scripts/desktop_coverage.py", "--installed", cwd=temp)
        verify_config_cli(env / "bin/harness", temp, version)
        run(env / "bin/harness", "doctor", "--self-test", "--json", cwd=temp)
        if qualification:
            with qualification.open("w", encoding="utf-8") as output:
                subprocess.run(
                    [
                        python,
                        "-I",
                        ROOT / "scripts/qualify.py",
                        "--python",
                        python,
                        "--wheel",
                        wheel,
                    ],
                    cwd=temp,
                    stdout=output,
                    check=True,
                )
        if measurements:
            project = temp / "timing-worktree"
            state = {"XDG_STATE_HOME": str(temp / "timing-state")}
            run("git", "init", "-q", "--object-format=sha256", project)
            run(env / "bin/harness", "init", cwd=project, env_updates=state)
            with measurements.open("w", encoding="utf-8") as output:
                result = subprocess.run(
                    [python, "-I", ROOT / "scripts/measure.py", "--repo", project],
                    env={**os.environ, **state},
                    stdout=output,
                    check=False,
                )
            report = json.loads(measurements.read_text(encoding="utf-8"))
            report["wheel_sha256"] = hashlib.sha256(wheel.read_bytes()).hexdigest()
            measurements.write_text(
                json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            if result.returncode:
                raise ValueError(
                    "The installed-wheel timing gate failed. Inspect the measurement report."
                )
    return wheel


def verify_config_cli(cli: Path, temp: Path, version: str) -> None:
    project = temp / "installed-worktree"
    state_home = temp / "private-state"
    env = {**os.environ, "XDG_STATE_HOME": str(state_home)}
    run("git", "init", "-q", "--object-format=sha256", project, cwd=temp)

    def command(*args: str, expected: int = 0) -> dict:
        completed = subprocess.run(
            [cli, *args, "--json"], cwd=project, capture_output=True, text=True, env=env
        )
        if completed.returncode != expected:
            raise ValueError(
                f"Installed CLI {args} exited {completed.returncode}: {completed.stdout} {completed.stderr}"
            )
        result = json.loads(completed.stdout)
        if result["schema"] != 1 or result["ok"] != (expected == 0):
            raise ValueError(f"Installed CLI returned an invalid result for {args}")
        return result

    installed = subprocess.check_output([cli, "--version"], cwd=project, text=True).strip()
    if installed != f"harness {version}":
        raise ValueError("Installed CLI reports a different version from the wheel")
    help_text = subprocess.check_output(
        [cli.with_name("python"), "-I", "-m", "harness.cli", "child", "instructions", "--help"],
        cwd=temp,
        env={**env, "PATH": ""},
        text=True,
    )
    if "--seat SEAT" not in help_text or "--slot SLOT" not in help_text:
        raise ValueError("The installed parent assignment reader is unavailable")
    planned = command("init", "--template", "small-team", "--dry-run")
    if (
        set(os.listdir(project)) != {".git"}
        or state_home.exists()
        or planned["deployment"] is not None
    ):
        raise ValueError("Installed CLI preview wrote files")
    applied = command("init", "--template", "small-team")
    if not applied["deployment"] or applied["revision"] != {"algorithm": "sha256", "commit": None}:
        raise ValueError("Installed init failed to register the unborn SHA-256 worktree")
    if planned["files"] != applied["files"] or planned["digest"] != applied["digest"]:
        raise ValueError("Installed CLI applied a different configuration from its preview")
    roles = command("role", "list")
    if (
        roles["digest"] != applied["digest"]
        or not {"engineer", "integrator", "luna"} <= roles["roles"].keys()
    ):
        raise ValueError("Installed CLI could not read back the team roles")
    overview = json.loads(subprocess.check_output([cli, "teams", "--json"], cwd=temp, env=env))[
        "teams"
    ]
    if (
        len(overview["teams"]) != 1
        or overview["teams"][0]["deployment"] != applied["deployment"]
        or overview["teams"][0]["counts"]["configured"] != 2
    ):
        raise ValueError("Installed Teams inventory failed to identify the registered pilot")
    if any(row["action"] != "unchanged" for row in command("init")["files"]):
        raise ValueError("Installed CLI rewrote an unchanged team")
    if command("peers")["peers"] or command("inbox", "list")["messages"]:
        raise ValueError("A new deployment has unexpected peer or mail records")
    command("inbox", "claim", "fixture", expected=4)
    command("mail", "send", "--to", "review", "--kind", "review", "--file", "absent", expected=4)
    if command("jobs")["jobs"] or command("lineage", "history", "engine")["history"]:
        raise ValueError("Unexpected workload or history before launch")
    command("job", "status", "unknown", expected=3)
    command("job", "cancel", "unknown", expected=4)
    command("refresh", "engine", expected=4)
    snapshot, restored = temp / "snapshot", temp / "restored"
    command("backup", "--to", str(snapshot))
    command("restore", str(snapshot), "--to", str(restored))
    command("recovery", "inspect", str(restored))
    comparison = command("recovery", "compare", str(restored))["result"]
    if comparison["changed_tables"] or comparison["external_mutations"]:
        raise ValueError("Isolated restoration differs from the new deployment")
    if (
        command("doctor", "--ledger")["result"]["held"]
        or command("compact")["result"]["candidates"]
    ):
        raise ValueError("New deployment reported held or retired work")
    roster = command("root", "list")
    if set(roster["roots"]) != {"engine", "review"}:
        raise ValueError("Installed root list did not show both seats")
    info = command("doctor", "--host")["host"]
    preview = command("launch", "engine", "--dry-run")
    if (
        preview["cli_available"] != info["native_launch_available"]
        or preview["wake_mode"] != "manual"
    ):
        raise ValueError("Installed launch preview disagrees with the host capability report")
    if any(row["phase"] != "unlaunched" for row in command("status")["roots"].values()):
        raise ValueError("Launch preview created a seat reservation")
    command("role", "create", "fixture-analyst", "--from", "engineer", "--dry-run")
    if "fixture-analyst" in command("role", "list")["roles"]:
        raise ValueError("Operator preview changed the portable roles")
    directory = project / ".harness"
    manifest = directory / "team.toml"
    saved = manifest.read_bytes()
    invalid = saved.replace(
        b"[roots.engine]\n", b'[roots.engine]\neffort = "unsupported-fixture-effort"\n'
    )
    if invalid == saved:
        raise ValueError("Expected an engine seat in the installed small-team preset")
    manifest.write_bytes(invalid)
    command("role", "list", expected=2)
    conflict = command("init", expected=3)
    if manifest.read_bytes() != invalid or conflict["category"] != "conflict":
        raise ValueError("Installed CLI failed to preserve a modified manifest")
    manifest.write_bytes(saved)
    (directory / "roles/luna.md").unlink()
    command("role", "list", expected=2)
    print(
        "Installed preview, apply, repeat, roster, invalid settings, missing asset and conflict checks passed."
    )


def save_pilot_wheel(dist: Path, wheel: Path, qualification: Path) -> None:
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    sums = f"{digest}  {wheel.name}\n"

    def qualified(path):
        report = json.loads(path.read_text())
        return (
            report.get("schema") == 1
            and report.get("version") == dist.name.removeprefix("v")
            and report.get("outcome") == "reduced-fixture-passed"
            and report.get("wheel_sha256") == digest
            and report.get("installed_payload_verified") is True
        )

    if not qualified(qualification):
        raise ValueError(
            "Pilot wheel requires a passing installed qualification for its version and digest"
        )
    dist.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dist.parent) as temporary:
        staged = Path(temporary) / "release"
        staged.mkdir()
        shutil.copyfile(wheel, staged / wheel.name)
        shutil.copyfile(qualification, staged / "qualification.json")
        (staged / "SHA256SUMS").write_text(sums)
        try:
            staged.rename(dist)
        except OSError as error:
            if error.errno not in (errno.EEXIST, errno.ENOTEMPTY) or not dist.is_dir():
                raise
            if (dist / "SHA256SUMS").read_text() != sums or (
                hashlib.sha256((dist / wheel.name).read_bytes()).hexdigest() != digest
            ):
                raise ValueError("Pilot version already has different bytes. Assign a new version.")
            try:
                os.link(staged / "qualification.json", dist / "qualification.json")
            except FileExistsError:
                if not qualified(dist / "qualification.json"):
                    raise ValueError("Retained pilot report differs from its wheel qualification.")
    print(f"Qualified pilot wheel in {dist}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    outputs = parser.add_mutually_exclusive_group()
    outputs.add_argument(
        "--pilot-wheel", action="store_true", help="retain the qualified wheel in dist/vVERSION"
    )
    outputs.add_argument("--release-tag", help="verify vX.Y.Z and place the tested wheel in dist/")
    parser.add_argument("--stage", choices=("all", "source", "wheel"), default="all")
    parser.add_argument(
        "--measurements",
        type=Path,
        help="record 30 cold status and preparation calls against the installed wheel",
    )
    parser.add_argument(
        "--qualification", type=Path, help="run the disposable pilot and write its JSON report"
    )
    args = parser.parse_args()
    if args.stage == "source" and (
        args.release_tag or args.pilot_wheel or args.measurements or args.qualification
    ):
        parser.error("The selected options require the wheel stage")
    check_revision(ROOT, os.environ.get("GITHUB_SHA"))
    version = project_version(ROOT, args.release_tag)
    frozen = args.release_tag or args.pilot_wheel or args.qualification
    if frozen and subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT):
        raise ValueError("Build a release candidate from a clean checkout")
    if args.stage in {"source", "all"}:
        run(sys.executable, "-I", "-m", "ruff", "format", "--check", ".")
        run(sys.executable, "-I", "-m", "ruff", "check", ".")
        run("git", "show", "--format=", "--check", "HEAD")
        run("git", "diff", "--check", "HEAD", "--")
        check_doc_links(ROOT)
        run(sys.executable, "-I", "-m", "pytest", "-q")
    if args.stage == "source":
        return
    if version is None:
        print("Scaffold checks passed. Wheel checks start with the first package.")
        return
    with tempfile.TemporaryDirectory(prefix="harness-ci-") as scratch:
        temp = Path(scratch)
        source = ROOT
        if frozen:
            source = temp / "source"
            source.mkdir()
            archive = temp / "source.tar"
            run("git", "archive", "--format=tar", "-o", archive, "HEAD")
            run("tar", "-xf", archive, "-C", source)
        epoch = subprocess.check_output(
            ["git", "show", "-s", "--format=%ct", "HEAD"], cwd=ROOT, text=True
        ).strip()
        qualification = args.qualification
        if args.pilot_wheel and qualification is None:
            qualification = temp / "qualification.json"
        wheel = smoke_wheel(
            source,
            temp,
            version,
            source_epoch=epoch,
            measurements=args.measurements,
            qualification=qualification,
        )
        if args.pilot_wheel:
            save_pilot_wheel(ROOT / "dist" / f"v{version}", wheel, qualification)
        if args.release_tag:
            dist = ROOT / "dist" / args.release_tag
            dist.mkdir(parents=True, exist_ok=True)
            shutil.copy2(wheel, dist / wheel.name)
            digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
            (dist / "SHA256SUMS").write_text(f"{digest}  {wheel.name}\n", encoding="utf-8")
            print(f"Verified release candidate in {dist.relative_to(ROOT)}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"CI failed: {error}")
