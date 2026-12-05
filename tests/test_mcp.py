import asyncio
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from harness import store
from harness.discovery import deployment_for, discover
from harness.mcp_server import Binding, InspectionError


def state_files(root):
    return {
        p.relative_to(root): (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).digest())
        for p in root.rglob("*")
        if p.is_file()
    }


@pytest.fixture
def registered(tmp_path, monkeypatch):
    state = tmp_path / "private-state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    repo = tmp_path / "private-worktree"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    deploy = deployment_for(discover(repo), create=True)
    store.initialize(deploy.directory, deploy.id)
    with store.connect(deploy.directory, deploy.id) as db:
        result = store.reserve_launch(
            db,
            "private-alias",
            expected_epoch=0,
            config_digest="private",
            role_revision="private",
            worktree=str(repo),
        )
        store.launch_attempt(db, result)
    return repo, deploy, state


def test_binding_refuses_unregistered_or_replaced_worktree(registered, monkeypatch):
    repo, _, _ = registered
    binding = Binding.resolve(repo)
    repo.rename(repo.with_name("old"))
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    with pytest.raises(InspectionError, match="unregistered|binding_unavailable"):
        binding.inspect("harness_status")
    monkeypatch.setenv("XDG_STATE_HOME", str(repo.parent / "other-state"))
    with pytest.raises(InspectionError, match="unregistered"):
        Binding.resolve(repo)
    other = deployment_for(discover(repo), create=True)
    store.initialize(other.directory, other.id)
    with pytest.raises(InspectionError, match="binding_changed"):
        binding.inspect("harness_status")


def test_registry_wal_does_not_create_sidecars(registered):
    repo, _, state = registered
    binding = Binding.resolve(repo)
    (registry,) = state.rglob("registry.sqlite3")
    db = sqlite3.connect(registry)
    try:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    finally:
        db.close()
    before = state_files(state)
    with pytest.raises(InspectionError, match="binding_unavailable"):
        binding.inspect("harness_status")
    assert state_files(state) == before


def test_stdio_client(registered):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    repo, deploy, state = registered
    if os.environ.get("HARNESS_TEST_INSTALLED_MCP"):
        command = shutil.which("harness-mcp")
        assert command, "The installed console entry point is required"
        args = []
    else:
        command = sys.executable
        args = ["-B", "-m", "harness.mcp_server"]

    async def exchange():
        params = StdioServerParameters(
            command=command,
            args=[*args, "--worktree", str(repo)],
            cwd=repo,
            env={
                "XDG_STATE_HOME": str(state),
                **(
                    {}
                    if not args
                    else {"PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
                ),
            },
        )
        async with (
            stdio_client(params) as (reader, writer),
            ClientSession(reader, writer) as client,
        ):
            reply = await client.initialize()
            assert reply.serverInfo.name == "headless-harness"
            tools = (await client.list_tools()).tools
            assert {tool.name for tool in tools} == {"harness_status", "harness_held_counts"}
            assert all(
                t.annotations.readOnlyHint and not t.inputSchema["additionalProperties"]
                for t in tools
            )
            status = await client.call_tool("harness_status", {})
            assert not status.isError
            assert status.structuredContent == {
                "schema": 1,
                "recorded_seats": 1,
                "actor_mode": "operator-only",
                "return_mode": "manual",
                "job_mode": "session-local",
            }
            held = await client.call_tool("harness_held_counts", {})
            assert not held.isError
            assert held.structuredContent == {
                "schema": 1,
                "total": 1,
                "counts": {
                    "launch": 1,
                    "effect": 0,
                    "notice": 0,
                    "claim": 0,
                    "job": 0,
                    "return": 0,
                    "child": 0,
                    "successor": 0,
                },
            }
            for name, arguments, category in (
                ("harness_status", {"worktree": str(repo.parent)}, "invalid_arguments"),
                ("launch", {}, "unknown_tool"),
            ):
                failed = await client.call_tool(name, arguments)
                assert failed.isError and failed.content[0].text == category
            assert state_files(state) == before
            wal = deploy.directory / "state.sqlite3-wal"
            wal.write_bytes(b"uncheckpointed")
            blocked = state_files(state)
            failed = await client.call_tool("harness_held_counts", {})
            assert failed.isError and failed.content[0].text == "checkpoint_required"
            assert state_files(state) == blocked

    before = state_files(state)
    asyncio.run(exchange())
