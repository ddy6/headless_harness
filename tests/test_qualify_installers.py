import json
from pathlib import Path

import pytest

from scripts import qualify_installers as qualification


def test_bad_release_digest_stops_before_invoking_installer(tmp_path, monkeypatch, capsys):
    old = tmp_path / "headless_harness-0.0.1-py3-none-any.whl"
    old.write_bytes(b"untrusted wheel contents")
    missing = tmp_path / "headless_harness-0.0.2-py3-none-any.whl"

    def unexpected(*args, **kwargs):
        pytest.fail("An installer command ran before both wheel digests were verified")

    monkeypatch.setattr(qualification, "run", unexpected)
    code = qualification.main(["--old-wheel", str(old), "--new-wheel", str(missing)])
    stdout = capsys.readouterr().out
    report = json.loads(stdout)
    assert code == 1
    assert report["failure"] == "release-wheel-sha256"
    assert report["installers"] == {}
    assert str(tmp_path) not in stdout
    assert "untrusted wheel contents" not in stdout


def test_staged_bytes_are_rechecked_before_install(tmp_path):
    changed = tmp_path / "changed.whl"
    changed.write_bytes(b"changed after original input validation")
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir()
    with pytest.raises(qualification.QualificationError, match="staged-wheel-sha256"):
        qualification.stage_wheel(changed, wheelhouse, qualification.RELEASES["0.0.2"])


@pytest.mark.parametrize("name", ["pipx", "uv"])
def test_upgrade_uses_same_unconstrained_requirement(name):
    wheelhouse = Path("/somewhere/wheelhouse")
    install = qualification.installer_args(name, name, "install", wheelhouse)
    upgrade = qualification.installer_args(name, name, "upgrade", wheelhouse)
    downgrade = qualification.installer_args(name, name, "downgrade", wheelhouse)
    assert "install" in install and "upgrade" in upgrade
    assert install[-1] == upgrade[-1] == "headless-harness"
    assert "install" in downgrade and "--force" in downgrade
    assert downgrade[-1] == "headless-harness==0.0.1"
