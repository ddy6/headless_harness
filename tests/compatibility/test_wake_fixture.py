import json

import pytest

from . import marker_job, wake_fixture


def test_fixture_prints_original_anchors_once(tmp_path, monkeypatch, capsys):
    directory = tmp_path / "cycle-1"
    boot = "55000000-0000-4000-8000-000000000001"
    monkeypatch.setattr(wake_fixture, "boot_identity", lambda: boot)
    sleeps = []
    monkeypatch.setattr(marker_job, "sleep", sleeps.append)
    wake_fixture.start(directory, "cycle-1", "job-1")
    anchor, result = map(json.loads, capsys.readouterr().out.splitlines())
    assert json.loads((directory / "anchor.json").read_text()) == anchor
    assert anchor["boot"] == boot
    assert anchor["boot_source"] == "host-probe"
    assert anchor["check_ns"] - anchor["start_ns"] == 95_000_000_000
    assert anchor["expiry_ns"] - anchor["start_ns"] == 240_000_000_000
    assert result == {"schema": 1, "job_id": "job-1", "result": "finished"}
    with pytest.raises(FileExistsError):
        wake_fixture.start(directory, "cycle-1", "job-1")
    assert sleeps == [90]


def test_boot_probe_failure_leaves_directory_free(tmp_path, monkeypatch):
    def unavailable():
        raise OSError("boot identity unavailable")

    monkeypatch.setattr(wake_fixture, "boot_identity", unavailable)
    with pytest.raises(OSError, match="boot identity"):
        wake_fixture.start(tmp_path / "unused", "cycle-1", "job-1")
    assert list(tmp_path.iterdir()) == []


def test_separately_observed_boot_is_labelled_and_validated(tmp_path, monkeypatch, capsys):
    directory = tmp_path / "cycle-2"
    with pytest.raises(ValueError):
        wake_fixture.start(directory, "cycle-2", "job-2", "unknown-boot")
    assert not directory.exists()
    monkeypatch.setattr(marker_job, "sleep", lambda delay: None)
    boot = "55000000-0000-4000-8000-000000000002"
    wake_fixture.start(directory, "cycle-2", "job-2", boot)
    anchor = json.loads(capsys.readouterr().out.splitlines()[0])
    assert (anchor["boot"], anchor["boot_source"]) == (boot, "caller-observation")
