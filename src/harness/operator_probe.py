"""Bounded, account-free interface checks for operator CLIs."""

import hashlib
import os
import selectors
import signal
import subprocess
import time


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def probe(argv, home, *, env=None):
    with subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd=home,
        env={"HOME": home, "PATH": os.defpath, "LANG": "C", "NO_COLOR": "1", **(env or {})},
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
            raise ValueError("Operator CLI probe failed or exceeded its bounds.")
        finally:
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
