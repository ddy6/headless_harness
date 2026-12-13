import json

import pytest

from harness import mail, store
from harness.config import compile_config, preset_files


@pytest.fixture
def trust_checkout(tmp_path, monkeypatch):
    home = tmp_path / "test-codex-home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("CODEX_HOME", str(home))

    def write(worktree):
        config = home / "config.toml"
        config.write_text(
            f'[projects.{json.dumps(str(worktree.resolve()))}]\ntrust_level = "trusted"\n'
        )
        config.chmod(0o600)
        return config

    return write


@pytest.fixture
def bound_team(tmp_path):
    store.initialize(tmp_path, "team")
    spec = compile_config(preset_files("small-team"))
    with store.connect(tmp_path, "team") as db:
        roots = {}
        for alias in ("engine", "review"):
            resolved = spec["roots"][alias]
            seat = store.reserve_launch(
                db,
                alias,
                expected_epoch=0,
                config_digest="test",
                role_revision=resolved["role_revision"],
                worktree=".",
                spec=resolved,
            )
            children = [
                dict(
                    child=f"{alias}-{name}",
                    parent=alias,
                    slot=name,
                    ordinal=0,
                    duties=spec["roles"][slot["role"]]["duties"],
                    **{k: slot[k] for k in ("role", "model", "effort")},
                )
                for name, slot in resolved["slots"].items()
                if slot["activation"] == "startup"
            ]
            store.launch_attempt(db, seat)
            store.commit_binding(
                db,
                seat,
                parent=alias,
                endpoint="fixture",
                policy={"fixture": True},
                children=children,
            )
            roots[alias] = mail.Root(seat["lineage"], seat["epoch"], alias)
        mail.approve_roles(db, spec["routes"]["by_role"])
    return tmp_path, roots["engine"], roots["review"]


@pytest.fixture
def active(bound_team):
    directory, engine, review = bound_team
    with store.connect(directory, "team") as db:
        yield db, directory, engine, review
