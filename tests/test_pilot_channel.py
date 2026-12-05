import hashlib
import json

import pytest

from scripts import pilot_channel as channel
from scripts.ci import save_pilot_wheel


def installed(home, version, schema="same"):
    path = home / "versions" / version
    (path / "bin").mkdir(parents=True)
    (path / "bin/harness").touch()
    record = {"version": version, "sha256": "a" * 64, "schema_fingerprint": schema}
    (path / "pilot-install.json").write_text(json.dumps(record))
    return path


def test_selector_rollback_and_schema_refusal_preserve_installs(tmp_path, monkeypatch):
    monkeypatch.setattr(channel, "verify_retained", lambda home, record: None)
    (tmp_path / "bin").mkdir()
    old = installed(tmp_path, "0.0.4.dev2")
    new = installed(tmp_path, "0.0.4.dev10")
    installed(tmp_path, "0.0.5", schema="changed")
    channel.activate(tmp_path, None, old.name)
    link = tmp_path / "bin/harness"
    assert link.resolve() == old / "bin/harness"
    assert channel.activate(tmp_path, old.name, new.name)["active"] == new.name
    assert (old / "bin/harness").is_file()
    with pytest.raises(ValueError, match="schema differs"):
        channel.activate(tmp_path, new.name, "0.0.5")
    assert link.resolve() == new / "bin/harness"
    assert channel.main(["--home", str(tmp_path), "rollback", old.name]) == 0
    assert channel.main(["--home", str(tmp_path), "rollback", new.name]) == 1
    assert channel.main(["--home", str(tmp_path), "rollback", "../outside"]) == 1
    assert link.resolve() == old / "bin/harness"


def test_install_refuses_wrong_digest_rebuild_or_foreign_selector(tmp_path):
    (tmp_path / "bin").mkdir()
    version = "0.0.4.dev2"
    installed(tmp_path, version)
    wheel = tmp_path / f"headless_harness-{version}-py3-none-any.whl"
    wheel.write_bytes(b"changed")
    with pytest.raises(ValueError, match="digest"):
        channel.stage(tmp_path, wheel, "0" * 64, version)
    with pytest.raises(ValueError, match="different wheel"):
        channel.stage(tmp_path, wheel, hashlib.sha256(wheel.read_bytes()).hexdigest(), version)
    (tmp_path / "bin/harness").symlink_to(tmp_path / "outside")
    with pytest.raises(ValueError, match="outside"):
        channel.status(tmp_path)


def test_pilot_build_rejects_mismatched_report_and_reused_version(tmp_path):
    wheel = tmp_path / "release.whl"
    wheel.write_bytes(b"original")
    report = tmp_path / "qualification.json"
    retained = tmp_path / "dist/v1.0.0"

    def record():
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        report.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "version": "1.0.0",
                    "outcome": "reduced-fixture-passed",
                    "wheel_sha256": digest,
                    "installed_payload_verified": True,
                }
            )
        )

    record()
    failed = json.loads(report.read_text()) | {"outcome": "failed"}
    report.write_text(json.dumps(failed))
    with pytest.raises(ValueError, match="passing installed qualification"):
        save_pilot_wheel(retained, wheel, report)
    record()
    save_pilot_wheel(retained, wheel, report)
    save_pilot_wheel(retained, wheel, report)
    wheel.write_bytes(b"modified")
    with pytest.raises(ValueError, match="qualification"):
        save_pilot_wheel(retained, wheel, report)
    record()
    with pytest.raises(ValueError, match="different bytes"):
        save_pilot_wheel(retained, wheel, report)
    assert (retained / wheel.name).read_bytes() == b"original"
