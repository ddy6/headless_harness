"""Install a verified wheel in a local pilot channel and switch future CLI invocations."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import venv
from pathlib import Path

VERSION = r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:\.dev(0|[1-9]\d*))?"
WHEEL = re.compile(rf"headless_harness-(?P<version>{VERSION})-py3-none-any\.whl")
SCHEMA_CHECK = """
import json
from importlib.metadata import version
from harness.discovery import _REGISTRY_SCHEMA
from harness.store import MIGRATIONS, encoded, fingerprint
print(json.dumps([version("headless-harness"), fingerprint(encoded([_REGISTRY_SCHEMA, MIGRATIONS]))]))
"""


def version_key(version):
    match = re.fullmatch(VERSION, version)
    if not match:
        raise ValueError("Expected a Harness release or development version.")
    major, minor, patch, dev = match.groups()
    return int(major), int(minor), int(patch), dev is None, int(dev or 0)


def active_version(home):
    link = home / "bin/harness"
    if not link.is_symlink():
        if link.exists():
            raise ValueError(f"Existing executable occupies {link}.")
        return None
    target = link.readlink()
    if len(target.parts) != 5 or target != Path("../versions") / target.parts[2] / "bin/harness":
        raise ValueError("The channel executable points outside its version selector.")
    version = target.parts[2]
    version_key(version)
    return version


def receipt(home, version):
    path = home / "versions" / version
    record = json.loads((path / "pilot-install.json").read_text())
    if record["version"] != version or not (path / "bin/harness").is_file():
        raise ValueError(f"Incomplete retained installation for {version}.")
    return record


def status(home):
    version = active_version(home)
    executable = home / "bin/harness"
    result = {"active": version, "executable": str(executable)}
    if version:
        record = receipt(home, version)
        result.update(
            sha256=record["sha256"],
            pinned_executable=str(home / "versions" / version / "bin/harness"),
            schema_fingerprint=record["schema_fingerprint"],
        )
    return result


def stage(home, source, digest, version):
    """Build at the final interpreter path. Publish the version only after self-test."""
    data = source.read_bytes()
    if not re.fullmatch(r"[a-f0-9]{64}", digest) or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Wheel SHA-256 differs from the supplied qualification digest.")
    slot = home / "versions" / version
    if slot.exists() or slot.is_symlink():
        if receipt(home, version)["sha256"] != digest:
            raise ValueError("This version already names a different wheel.")
        return
    install = Path(tempfile.mkdtemp(dir=home / "installs", prefix=version + "-"))
    try:
        wheel = install / source.name
        wheel.write_bytes(data)
        venv.EnvBuilder(with_pip=True).create(install)
        python = install / "bin/python"
        subprocess.run(
            [
                python,
                "-I",
                "-m",
                "pip",
                "--isolated",
                "--disable-pip-version-check",
                "install",
                "--no-cache-dir",
                "--no-index",
                "--no-deps",
                wheel,
            ],
            check=True,
            stdout=sys.stderr,
            cwd=install,
        )
        metadata, schema = json.loads(
            subprocess.check_output([python, "-I", "-c", SCHEMA_CHECK], text=True, cwd=install)
        )
        cli = install / "bin/harness"
        if (
            metadata != version
            or subprocess.check_output([cli, "--version"], text=True, cwd=install).strip()
            != f"harness {version}"
        ):
            raise ValueError("Wheel filename, installed metadata and CLI version must agree.")
        subprocess.run(
            [cli, "doctor", "--self-test", "--json"],
            cwd=install,
            check=True,
            stdout=sys.stderr,
        )
        record = {"version": version, "sha256": digest, "schema_fingerprint": schema}
        (install / "pilot-install.json").write_text(json.dumps(record) + "\n")
        slot.symlink_to(Path("../installs") / install.name, target_is_directory=True)
    finally:
        if not slot.is_symlink() or slot.resolve() != install:
            shutil.rmtree(install)


def verify_retained(home, record):
    version = record["version"]
    install = home / "versions" / version
    wheel = install / f"headless_harness-{version}-py3-none-any.whl"
    with wheel.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != record["sha256"]:
            raise ValueError(f"Retained wheel digest differs for {version}.")
    subprocess.run(
        [
            sys.executable,
            "-I",
            Path(__file__).with_name("qualify.py"),
            "--python",
            install / "bin/python",
            "--wheel",
            wheel,
            "--verify-payload-version",
            version,
        ],
        check=True,
        stdout=sys.stderr,
    )


def activate(home, current, target):
    target_record = receipt(home, target)
    if (
        current
        and receipt(home, current)["schema_fingerprint"] != target_record["schema_fingerprint"]
    ):
        raise ValueError(
            "The ledger or registry schema differs. Use a separate channel and state for migration."
        )
    verify_retained(home, target_record)
    if current != target:
        with tempfile.TemporaryDirectory(dir=home / "bin") as scratch:
            link = Path(scratch) / "harness"
            link.symlink_to(Path("../versions") / target / "bin/harness")
            os.replace(link, home / "bin/harness")
    return status(home)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--home", type=Path, required=True, help="dedicated local channel directory"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="show the selected executable and wheel")
    install = commands.add_parser("install", help="install or update from a qualified local wheel")
    install.add_argument("wheel", type=Path)
    install.add_argument("--sha256", required=True, help="exact digest from qualification")
    rollback = commands.add_parser("rollback", help="select a retained older version")
    rollback.add_argument("version")
    args = parser.parse_args(argv)
    home = args.home.expanduser().resolve()
    try:
        if args.command == "status":
            result = status(home)
        else:
            home.mkdir(mode=0o700, parents=True, exist_ok=True)
            with (home / ".channel.lock").open("a") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                for name in ("bin", "installs", "versions"):
                    (home / name).mkdir(mode=0o700, exist_ok=True)
                current = active_version(home)
                if args.command == "install":
                    match = WHEEL.fullmatch(args.wheel.name)
                    if not match:
                        raise ValueError("Expected a versioned headless_harness universal wheel.")
                    target = match["version"]
                    if current and version_key(target) < version_key(current):
                        raise ValueError("Use rollback to select an older retained version.")
                    stage(home, args.wheel, args.sha256, target)
                else:
                    target = args.version
                    if not current or version_key(target) > version_key(current):
                        raise ValueError(
                            "Select an installed version at or below the current version."
                        )
                result = activate(home, current, target)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f"Pilot channel: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
