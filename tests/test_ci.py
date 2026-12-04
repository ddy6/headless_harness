import subprocess
from pathlib import Path

import pytest

from scripts.ci import check_doc_links, project_version, smoke_wheel


def test_scaffold_cannot_be_released(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[tool.ruff]\n")
    assert project_version(tmp_path, None) is None
    with pytest.raises(ValueError, match=r"\[project\]"):
        project_version(tmp_path, "v0.0.1")
    (tmp_path / "src/harness").mkdir(parents=True)
    with pytest.raises(ValueError, match=r"\[project\]"):
        project_version(tmp_path, None)


def test_release_tag_matches_package(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nversion = '0.0.1'\n")
    assert project_version(tmp_path, "v0.0.1") == "0.0.1"
    with pytest.raises(ValueError, match="must match"):
        project_version(tmp_path, "v0.0.2")


def test_doc_links_in_working_tree(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "guide.md").write_text("# Guide\n")
    page = tmp_path / "README.md"
    page.write_text("[Guide](guide.md#demo)\n```md\n[example](placeholder)\n```\n")
    check_doc_links(tmp_path)
    page.write_text("[Guide](typo.md)\n")
    with pytest.raises(ValueError, match=r"README.md:1: missing repo link typo.md"):
        check_doc_links(tmp_path)


def test_installed_wheel_runs_outside_checkout(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    project = tmp_path / "fixture"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        "[build-system]\n"
        "requires = ['setuptools==80.9.0']\n"
        "build-backend = 'setuptools.build_meta'\n"
        "[project]\nname = 'ci-fixture'\nversion = '0.0.1'\n"
        "[project.scripts]\nharness = 'fixture_cli:main'\n"
        "[tool.setuptools]\npy-modules = ['fixture_cli']\n"
    )
    (project / "fixture_cli.py").write_text(
        "import argparse\ndef main():\n    argparse.ArgumentParser().parse_args()\n"
    )
    scratch = tmp_path / "smoke"
    scratch.mkdir()
    assert smoke_wheel(project, scratch, "0.0.1").name.startswith("ci_fixture-0.0.1-")
