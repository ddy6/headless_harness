"""Start one disposable marker job and print its fixed WAIT clock anchors."""

from __future__ import annotations

import argparse
import json
import platform
import subprocess
import time
from pathlib import Path
from uuid import UUID

if __package__:
    from .marker_job import write_marker
else:
    from marker_job import write_marker


def boot_identity() -> str:
    if platform.system() == "Darwin":
        value = subprocess.check_output(
            ["sysctl", "-n", "kern.bootsessionuuid"], text=True, timeout=5
        )
    elif platform.system() == "Linux":
        value = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii")
    else:
        raise ValueError("this fixture needs a supported host boot identity")
    return str(UUID(value.strip()))


def start(directory: Path, cycle: str, job: str, observed_boot: str | None = None) -> None:
    if not cycle.strip() or not job.strip():
        raise ValueError("supply a nonempty cycle and job identity")
    boot = boot_identity() if observed_boot is None else str(UUID(observed_boot))
    # One directory per intent. An interrupted or uncertain launch keeps its reservation.
    directory.mkdir(mode=0o700)
    now = time.monotonic_ns()
    anchor = {
        "schema": 1,
        "cycle": cycle,
        "job": job,
        "clock": time.get_clock_info("monotonic").implementation,
        "boot": boot,
        "boot_source": "host-probe" if observed_boot is None else "caller-observation",
        "start_ns": now,
        "check_ns": now + 95_000_000_000,
        "expiry_ns": now + 240_000_000_000,
        "start_wall_ns": time.time_ns(),
    }
    data = json.dumps(anchor)
    (directory / "anchor.json").write_text(data + "\n", encoding="utf-8")
    print(data, flush=True)
    result = directory / "result.json"
    write_marker(result, job, 90)
    print(result.read_text(encoding="utf-8").strip(), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="new directory within this private fixture")
    parser.add_argument("--cycle", required=True)
    parser.add_argument("--job", required=True)
    parser.add_argument("--observed-boot", help="boot UUID read separately under the same host")
    args = parser.parse_args()
    try:
        start(args.directory, args.cycle, args.job, args.observed_boot)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        parser.exit(2, f"wake fixture: {exc}\n")


if __name__ == "__main__":
    main()
