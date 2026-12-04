"""Sleep for a fixture delay and create exactly one caller-selected result marker."""

import argparse
import json
import math
from pathlib import Path
from time import sleep


def write_marker(path: Path, job_id: str, delay: float) -> None:
    if not math.isfinite(delay) or delay < 0:
        raise ValueError("delay must be finite and nonnegative")
    if not job_id.strip():
        raise ValueError("job ID must be nonempty")
    if path.exists():
        raise FileExistsError(path)
    sleep(delay)
    with path.open("x", encoding="utf-8") as marker:
        marker.write(json.dumps({"schema": 1, "job_id": job_id, "result": "finished"}) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path, help="new marker file inside the disposable fixture")
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--delay", type=float, default=90)
    args = parser.parse_args()
    try:
        write_marker(args.path, args.job_id, args.delay)
    except (OSError, ValueError) as error:
        parser.exit(2, f"marker job failed: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
