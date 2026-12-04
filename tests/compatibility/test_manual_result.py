import json
from pathlib import Path
from subprocess import run
from sys import executable

import pytest

from .evidence import manual_result


@pytest.fixture
def inputs(tmp_path):
    assignment = {"parent": "private-parent", "handle": "private-handle", "job": "private-job"}
    receipt = {
        "schema": 1,
        "assignment": {**assignment, "cycle": "private-cycle"},
        "return_report": {**assignment, "exit_code": 0},
    }
    for name, data in {
        "receipt.json": receipt,
        "anchor.json": {"schema": 1, "job": "private-job", "cycle": "private-cycle"},
        "result.json": {"schema": 1, "job_id": "private-job", "result": "finished"},
    }.items():
        (tmp_path / name).write_text(json.dumps(data), encoding="utf-8")
    return tmp_path / "receipt.json", tmp_path


def test_matching_report_via_cli(inputs):
    proc = run(
        [executable, Path(__file__).with_name("evidence.py"), "manual-result", *inputs],
        capture_output=True,
        text=True,
        check=True,
    )
    report = json.loads(proc.stdout)
    assert report["outcome"] == "matching-manual-result"
    assert report["reported_handle_matches"]
    assert not report["first_inspection_verified"]
    assert not report["primary_pattern_complete"]
    assert "private-" not in proc.stdout


@pytest.mark.parametrize(
    ("filename", "section", "key", "value", "mismatch"),
    [
        ("receipt.json", "return_report", "parent", "another", "reported_parent_matches"),
        ("receipt.json", "return_report", "handle", "another", "reported_handle_matches"),
        ("receipt.json", "return_report", "job", "another", "job_matches"),
        ("receipt.json", "return_report", "exit_code", 1, "reported_exit_zero"),
        ("anchor.json", None, "cycle", "another", "cycle_matches_anchor"),
        ("anchor.json", None, "job", "another", "job_matches"),
        ("result.json", None, "job_id", "another", "job_matches"),
        ("result.json", None, "result", "other", "marker_finished"),
    ],
)
def test_mismatch_preserves_partial_outcome(inputs, filename, section, key, value, mismatch):
    path = inputs[1] / filename
    data = json.loads(path.read_bytes())
    (data[section] if section else data)[key] = value
    path.write_text(json.dumps(data), encoding="utf-8")
    report, code = manual_result(*inputs)
    assert code == 2
    assert report["outcome"] == "manual-result-mismatch"
    assert report[mismatch] is False
    assert report["first_inspection_verified"] is False


@pytest.mark.parametrize("content", [None, b"{", b"[]", b'{"schema": true}'])
def test_unusable_marker_cannot_verify_a_report(inputs, content):
    path = inputs[1] / "result.json"
    if content is None:
        path.unlink()
    else:
        path.write_bytes(content)
    report, code = manual_result(*inputs)
    assert code == 2
    assert report["error"] == ("unreadable-input" if content is None else "invalid-input")
    assert "outcome" not in report
    assert "private-" not in json.dumps(report)
