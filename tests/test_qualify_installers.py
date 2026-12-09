import json
import zipfile
from contextlib import nullcontext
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


def wheel(tmp_path, version):
    path = tmp_path / f"headless_harness-{version}-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(f"headless_harness-{version}.dist-info/METADATA", f"Version: {version}\n")
        archive.writestr("harness/__init__.py", f"__version__ = {version!r}\n")
    return path


@pytest.mark.parametrize("candidate_pin", ["short", "g" * 64, "0" * 64])
def test_candidate_pin_failure_stops_before_resolving_tools(
    tmp_path, monkeypatch, capsys, candidate_pin
):
    old = wheel(tmp_path, "0.0.4")
    new = wheel(tmp_path, "0.0.5")
    monkeypatch.setattr(qualification, "PREVIOUS_STABLE_SHA256", qualification.digest(old))

    def unexpected(*args, **kwargs):
        pytest.fail("Installer resolution began before candidate verification")

    monkeypatch.setattr(qualification.shutil, "which", unexpected)
    code = qualification.main(
        ["--old-wheel", str(old), "--new-wheel", str(new), "--candidate-sha256", candidate_pin]
    )
    report = json.loads(capsys.readouterr().out)
    assert code == 1 and report["installers"] == {}
    assert report["failure"] == (
        "release-wheel-sha256" if candidate_pin == "0" * 64 else "candidate-wheel-sha256-format"
    )


@pytest.mark.parametrize(("old", "new"), [("0.0.1", "0.0.2"), ("0.0.4", "0.0.5")])
def test_resolves_only_the_verified_release_pair(tmp_path, monkeypatch, capsys, old, new):
    paths = {version: wheel(tmp_path, version) for version in (old, new)}
    expected = {version: qualification.digest(path) for version, path in paths.items()}
    for version in expected.keys() & qualification.RELEASES.keys():
        monkeypatch.setitem(qualification.RELEASES, version, expected[version])
    monkeypatch.setattr(qualification.shutil, "which", lambda tool: f"/fixture/{tool}")
    monkeypatch.setattr(
        qualification.tempfile, "TemporaryDirectory", lambda **_: nullcontext(str(tmp_path))
    )

    def qualify(name, executable, wheels, pins, payloads, seed, git, root, report):
        assert name == "uv" and executable == Path("/fixture/uv")
        assert wheels == paths and pins == expected
        for version, manifest in payloads.items():
            assert set(manifest) == {
                "harness/__init__.py",
                f"headless_harness-{version}.dist-info/METADATA",
            }
        report["phase"] = "complete"

    monkeypatch.setattr(qualification, "qualify", qualify)
    args = ["--old-wheel", str(paths[old]), "--new-wheel", str(paths[new]), "--installer", "uv"]
    if new == "0.0.5":
        monkeypatch.setattr(qualification, "PREVIOUS_STABLE_SHA256", expected[old])
        args += ["--candidate-sha256", expected[new].upper()]
    assert qualification.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] and report["installers"]["uv"]["ok"]
    assert report["wheel_sha256"] == expected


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
    assert (
        qualification.installer_args(name, name, "downgrade", wheelhouse, old_version="0.0.2")[-1]
        == "headless-harness==0.0.2"
    )
