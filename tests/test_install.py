import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from harness import install as installer


def snapshot(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_preview_install_and_repeat_preserve_unrelated_files(tmp_path):
    unrelated = tmp_path / "AGENTS.md"
    unrelated.write_text("owned by operator\n")
    before = snapshot(tmp_path)
    preview = installer.install(tmp_path, "small-team", dry_run=True)
    assert set(row["action"] for row in preview["files"]) == {"create"}
    assert snapshot(tmp_path) == before
    assert not (tmp_path / ".harness").exists()
    applied = installer.install(tmp_path, "small-team")
    assert applied["files"] == preview["files"]
    initial = snapshot(tmp_path)
    lock = json.loads(initial[".harness/lock.json"])
    assert lock["config_digest"] == applied["digest"]
    assert lock["role_revisions"]
    again = installer.install(tmp_path, "small-team")
    assert all(row["action"] == "unchanged" for row in again["files"])
    assert snapshot(tmp_path) == initial and unrelated.read_text() == "owned by operator\n"


def test_drift_gives_two_diffs_without_writing_any_other_change(tmp_path, monkeypatch):
    installer.install(tmp_path, "small-team")
    manifest = tmp_path / ".harness/team.toml"
    manifest.write_text(manifest.read_text() + "# local override\n")
    previous = installer.preset_files("small-team")
    monkeypatch.setattr(
        installer, "preset_files", lambda _: {k: v + "\n# upstream\n" for k, v in previous.items()}
    )
    before = snapshot(tmp_path)
    for dry_run in [True, False]:
        with pytest.raises(installer.InstallConflict) as exc:
            installer.install(tmp_path, "small-team", dry_run=dry_run)
        row = next(row for row in exc.value.files if row["path"] == "team.toml")
        assert "+# local override" in row["local_diff"] and "+# upstream" in row["incoming_diff"]
        assert snapshot(tmp_path) == before


def test_partial_apply_reconciles_without_duplicate_or_overwrite(tmp_path, monkeypatch):
    real = installer.replace_file
    writes = []

    def interrupted(path, contents):
        writes.append(path)
        if len(writes) == 2:
            raise OSError("simulated interruption")
        real(path, contents)

    with monkeypatch.context() as patch:
        patch.setattr(installer, "replace_file", interrupted)
        with pytest.raises(OSError, match="simulated interruption"):
            installer.install(tmp_path, "small-team")
    assert writes[0].is_file() and not (tmp_path / ".harness/lock.json").exists()
    receipt = installer.install(tmp_path, "small-team")
    assert sum(r["action"] == "unchanged" for r in receipt["files"]) == 1
    assert all(
        r["action"] == "unchanged" for r in installer.install(tmp_path, "small-team")["files"]
    )


@pytest.mark.parametrize("inside", [False, True])
def test_install_refuses_symlinked_output_without_writing_target(tmp_path, inside):
    project, other = tmp_path / "project", tmp_path / "other"
    project.mkdir()
    other.mkdir()
    if inside:
        (project / ".harness").mkdir()
        link = project / ".harness/roles"
    else:
        link = project / ".harness"
    link.symlink_to(other, target_is_directory=True)
    with pytest.raises(installer.InstallConflict):
        installer.install(project, "small-team")
    assert list(other.iterdir()) == []


def test_two_managed_installs_serialize(tmp_path):
    def run():
        return installer.install(tmp_path, "small-team")

    with ThreadPoolExecutor(max_workers=2) as threads:
        futures = [threads.submit(run) for _ in range(2)]
        outcomes = [set(r["action"] for r in future.result()["files"]) for future in futures]
    assert {"create"} in outcomes
    assert {"unchanged"} in outcomes


def test_invalid_lock_preserves_worktree(tmp_path):
    directory = tmp_path / ".harness"
    directory.mkdir()
    lock = directory / "lock.json"
    lock.write_text('{"schema":1,"files":{"../stray":{"text":"base"}}}')
    before = snapshot(tmp_path)
    with pytest.raises(installer.InstallConflict):
        installer.install(tmp_path, "small-team")
    assert snapshot(tmp_path) == before


def test_unmanaged_collision_is_reported_before_new_files_are_created(tmp_path):
    root = tmp_path / ".harness"
    root.mkdir()
    (root / "team.toml").write_text("my hand-written manifest")
    before = snapshot(tmp_path)
    with pytest.raises(installer.InstallConflict) as exc:
        installer.install(tmp_path, "small-team")
    row = next(row for row in exc.value.files if row["path"] == "team.toml")
    assert row["action"] == "conflict"
    assert "+my hand-written manifest" in row["local_diff"]
    assert "\\ No newline at end of file" in row["local_diff"]
    assert snapshot(tmp_path) == before
