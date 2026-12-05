"""Run Harness from the exact installation named in a launch packet."""

import sys
from pathlib import Path

if __name__ == "__main__":
    if not __package__:
        # An isolated interpreter omits user-site and editable source directories.
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

    from harness.cli import main

    raise SystemExit(main())
