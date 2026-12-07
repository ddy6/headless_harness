"""Requested and effective Codex filesystem permissions for one managed root."""

import hashlib
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

READ_ONLY = ":read-only"


def runtime_controls(worktree, codex, common_dir):
    if Path("/tmp").resolve().is_relative_to(worktree):
        raise ValueError(
            "The managed terminal socket directory must be outside the writable worktree."
        )
    controls = {
        common_dir.resolve(),
        Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve(),
        Path(__file__).resolve().parent,
        Path(sys.prefix).resolve(),
        Path(codex).resolve().parent,
    }
    if worktree in controls:
        raise ValueError("The writable worktree cannot itself be a runtime control directory.")
    return tuple(sorted(path for path in controls if path.is_relative_to(worktree)))


@dataclass(frozen=True)
class RootPermissions:
    worktree: Path
    name: str = READ_ONLY
    control_dirs: tuple[Path, ...] = ()

    @classmethod
    def for_generation(cls, worktree, reservation, spec, *, control_dirs=()):
        if spec.get("managed_workspace_write") is not True:
            return cls(worktree)
        identity = f"{reservation['lineage']}:{reservation['epoch']}".encode()
        return cls(
            worktree,
            "harness_worktree_" + hashlib.sha256(identity).hexdigest()[:32],
            control_dirs,
        )

    def start_params(self, config):
        if self.name == READ_ONLY:
            return {"permissions": self.name, "config": config}
        scope = self._workspace_scope()
        # Codex reloads the retained config when routing a signed-in model request.
        # That reload sees the named profiles but not the typed thread selection.
        scope["config"] = {**config, **scope["config"], "default_permissions": self.name}
        return scope

    def _workspace_scope(self):
        path = self.worktree
        files = {str(path): "write"}
        files.update(
            {str(path / name): "read" for name in (".git", ".agents", ".codex", ".harness")}
        )
        files.update({str(directory): "read" for directory in self.control_dirs})
        files.update({str(path / name): "deny" for name in (".aws", ".env")})
        profile = {"extends": READ_ONLY, "filesystem": files, "network": {"enabled": False}}
        return {
            "permissions": self.name,
            "runtimeWorkspaceRoots": [str(path)],
            "config": {"permissions": {self.name: profile}},
        }

    def matches_profile(self, profile):
        if not isinstance(profile, dict) or profile.get("id") != self.name:
            return False
        return self.name == READ_ONLY or profile.get("extends") == READ_ONLY

    def binding(self):
        binding = {"profile": self.name}
        if self.name != READ_ONLY:
            # Scope fingerprints are persisted across upgrades and cold resumes.
            policy = json.dumps(self._workspace_scope(), sort_keys=True, separators=(",", ":"))
            binding["workspace_scope_sha256"] = hashlib.sha256(policy.encode()).hexdigest()
        return binding

    def matches_start(self, result):
        if not self.matches_profile(result.get("activePermissionProfile")):
            return False
        sandbox = result.get("sandbox")
        if not isinstance(sandbox, dict):
            return False
        if self.name == READ_ONLY:
            return sandbox.get("type") == "readOnly"
        roots = sandbox.get("writableRoots")
        path = str(self.worktree)
        return (
            result.get("runtimeWorkspaceRoots") == [path]
            and sandbox.get("type") == "workspaceWrite"
            and roots in ([], [path])
            and sandbox.get("networkAccess") is False
            and sandbox.get("excludeSlashTmp") is True
            and sandbox.get("excludeTmpdirEnvVar") is True
        )
