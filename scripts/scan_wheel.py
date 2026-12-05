"""Verify candidate file provenance, installed inputs and redacted compatibility exports."""

import argparse
import base64
import csv
import hashlib
import io
import json
import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = re.compile(
    rb"(?:/(?:Users|home)/[A-Za-z0-9._-]+/|(?:10\.\d+\.\d+|192\.168\.\d+)\.\d+\b|"
    rb"\b[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\b|"
    rb"-----BEGIN (?:RSA |EC |OPENSSH |ENCRYPTED )?PRIVATE KEY-----|"
    rb"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}))"
)
# RFC 6455 section 4.2.2 defines this public WebSocket handshake constant.
WEBSOCKET_GUID_DECLARATION = b'_WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"'


def has_private_content(name, data):
    if name == "harness/managed_wire.py":
        return any(
            PRIVATE.search(line) for line in data.splitlines() if line != WEBSOCKET_GUID_DECLARATION
        )
    return PRIVATE.search(data) is not None


def scan(wheel, source):
    package = source / "src/harness"
    allowed = {
        p.relative_to(package.parent).as_posix(): p
        for p in package.rglob("*")
        if p.is_file()
        and "__pycache__" not in p.parts
        and (p.suffix == ".py" or ("presets" in p.parts and p.suffix in {".md", ".toml"}))
    }
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise ValueError("Duplicate archive member")
        (record,) = [name for name in names if name.endswith(".dist-info/RECORD")]
        metadata = record.rsplit("/", 1)[0]
        files = allowed.keys() | {
            f"{metadata}/{n}"
            for n in ("METADATA", "WHEEL", "RECORD", "entry_points.txt", "top_level.txt")
        }
        if set(names) != files:
            raise ValueError(
                "Candidate member set differs from its package and distribution metadata"
            )
        rows = list(csv.reader(io.StringIO(archive.read(record).decode())))
        if len(rows) != len(names) or {r[0] for r in rows} != set(names):
            raise ValueError("Wheel RECORD member mismatch")
        for name, checksum, size in rows:
            data = archive.read(name)
            if has_private_content(name, data):
                raise ValueError(f"Private content signature in {name}")
            if name in allowed and data != allowed[name].read_bytes():
                raise ValueError(f"Package member differs from source: {name}")
            expected = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            if (checksum, size) != (
                ("", "") if name == record else ("sha256=" + expected, str(len(data)))
            ):
                raise ValueError(f"Invalid RECORD checksum or size: {name}")
    reports = sorted((source / "tests/compatibility/results").glob("*.json"))
    for report in reports:
        if PRIVATE.search(report.read_bytes()):
            raise ValueError(f"Private content signature in {report.name}")
        json.loads(report.read_bytes())
    return {
        "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
        "members_verified": len(names),
        "compatibility_exports_checked": len(reports),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    parser.add_argument("--source", type=Path, default=ROOT)
    args = parser.parse_args()
    print(json.dumps(scan(args.wheel, args.source), sort_keys=True))
