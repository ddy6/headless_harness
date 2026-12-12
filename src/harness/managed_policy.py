"""Requested and effective Codex filesystem permissions for one managed root."""

import hashlib
import json
import os
import stat
import sys
from dataclasses import dataclass, replace
from pathlib import Path

READ_ONLY = ":read-only"
AUTO_REVIEW = "auto_review"
_DEV_GIT_DIRECTORIES = ("objects", "refs/heads", "logs/refs/heads")
_DEV_GIT_FILES = ("index", "index.lock", "COMMIT_EDITMSG", "HEAD.lock", "logs/HEAD")
_SYNC_DIRECTORIES = ("refs/remotes", "logs/refs/remotes")
_SYNC_FILES = ("HEAD", "FETCH_HEAD", "FETCH_HEAD.lock", "ORIG_HEAD", "ORIG_HEAD.lock")
_UNSAFE_DEVELOPMENT_PATH = "Managed development needs a private standalone Git checkout and scratch"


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


def _physical_node(path, *, directory, required=True, private=False):
    try:
        node = path.lstat()
    except FileNotFoundError:
        if not required:
            return False
        raise ValueError(_UNSAFE_DEVELOPMENT_PATH) from None
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (
        not kind(node.st_mode)
        or node.st_uid != os.getuid()
        or (not directory and node.st_nlink != 1)
        or (private and stat.S_IMODE(node.st_mode) != 0o700)
    ):
        raise ValueError(_UNSAFE_DEVELOPMENT_PATH)
    return True


def validate_git_layout(worktree, *, sync=False):
    _validate_development(worktree, None, (), sync=sync)


def _validate_development(worktree, scratch, control_dirs, *, sync=False):
    from .discovery import _git, discover

    git = worktree / ".git"
    try:
        if not worktree.is_absolute() or worktree.resolve(strict=True) != worktree:
            raise ValueError(_UNSAFE_DEVELOPMENT_PATH)
        for directory in (worktree, git):
            _physical_node(directory, directory=True)
        if scratch is not None:
            for directory in (scratch.parent, scratch):
                _physical_node(directory, directory=True, private=True)
        repo = discover(worktree)
        if repo.worktree != worktree or repo.common_dir != git or repo.worktrees != (worktree,):
            raise ValueError(_UNSAFE_DEVELOPMENT_PATH)
        _physical_node(git / "config", directory=False)
        _physical_node(git / "hooks", directory=True, required=False)
        if _git(worktree, "config", "--get", "core.hooksPath", allowed=(0, 1)).returncode == 0:
            raise ValueError("Managed development requires Git's checkout-local hooks directory")

        directories = _DEV_GIT_DIRECTORIES + (_SYNC_DIRECTORIES if sync else ())
        files = _DEV_GIT_FILES + (_SYNC_FILES if sync else ())
        git_writes = tuple(git / path for path in (*directories, *files))
        for control in control_dirs:
            # The repository's expected common directory is protected as a whole with the
            # explicit transaction paths below. No other runtime control can overlap them.
            if control != git and any(
                control.is_relative_to(path) or path.is_relative_to(control)
                for path in (scratch, *git_writes)
            ):
                raise ValueError(_UNSAFE_DEVELOPMENT_PATH)

        for path in git_writes:
            for parent in path.parents:
                if parent == git:
                    break
                _physical_node(parent, directory=True, required=False)
        for name in ("commondir", "objects/info/alternates", "objects/info/http-alternates"):
            if os.path.lexists(git / name):
                raise ValueError(_UNSAFE_DEVELOPMENT_PATH)
        for name in files:
            _physical_node(git / name, directory=False, required=False)
        for name in directories:
            tree = git / name
            if not _physical_node(tree, directory=True, required=False):
                continue
            for parent, directories, files in os.walk(tree, onerror=_raise_walk_error):
                for directory in directories:
                    _physical_node(Path(parent) / directory, directory=True)
                for file in files:
                    _physical_node(Path(parent) / file, directory=False)
    except (OSError, RuntimeError) as error:
        raise ValueError(_UNSAFE_DEVELOPMENT_PATH) from error


def _raise_walk_error(error):
    raise error


def _toml(value):
    if isinstance(value, dict):
        return "{" + ", ".join(json.dumps(k) + "=" + _toml(v) for k, v in value.items()) + "}"
    return json.dumps(value, ensure_ascii=False)


def _declared_profile_matches(actual, expected):
    if not isinstance(actual, dict):
        return False
    normalized = dict(actual)
    # Native config/read materializes these omitted optional settings as null.
    # Preserve every supplied value and reject any other difference.
    for section, keys in (
        (None, ("credentials", "description", "workspace_roots")),
        (
            "network",
            (
                "mitm",
                "mode",
                "proxy_url",
                "socks_url",
                "transparent_tcp",
                "allow_local_binding",
                "allow_upstream_proxy",
                "enable_socks5",
                "enable_socks5_udp",
                "domains",
                "unix_sockets",
                "dangerously_allow_non_loopback_proxy",
                "dangerously_allow_all_unix_sockets",
            ),
        ),
        ("filesystem", ("glob_scan_max_depth",)),
    ):
        fields = normalized
        declared = expected
        if section:
            if not isinstance(normalized.get(section), dict):
                return False
            fields = normalized[section] = dict(normalized[section])
            declared = expected[section]
        for key in keys:
            if key not in declared and fields.get(key) is None:
                fields.pop(key, None)
    return json.dumps(normalized, sort_keys=True) == json.dumps(expected, sort_keys=True)


@dataclass(frozen=True)
class RootPermissions:
    worktree: Path
    name: str = READ_ONLY
    control_dirs: tuple[Path, ...] = ()
    development: bool = False
    domain_names: tuple[str, ...] = ()
    domain_revision: int = 0
    base_name: str | None = None
    prior_actor_profiles: tuple[tuple[str, str], ...] = ()

    git_sync: bool = False
    child_scope: "RootPermissions | None" = None

    def read_only_root(self):
        if self.name == READ_ONLY or self.narrowed:
            return self
        return RootPermissions(
            self.worktree, (self.base_name or self.name) + "_readonly", development=self.development
        )

    @property
    def narrowed(self):
        return self.name.endswith("_readonly")

    def narrow_declaration(self):
        return {
            "extends": READ_ONLY,
            "filesystem": {str(self.worktree / name): "deny" for name in (".env", ".aws")},
            "network": {"enabled": False},
        }

    def narrow_config_matches(self, config):
        actual = (config.get("config", {}).get("permissions") or {}).get(self.name)
        return _declared_profile_matches(actual, self.narrow_declaration())

    def with_domains(self, revision, names, prior=()):
        if self.name == READ_ONLY or not revision:
            return self
        # A persisted thread must attest a distinct native profile on removal too.
        name = f"{self.name}_domains_{revision}"
        return replace(
            self,
            name=name,
            base_name=self.name,
            domain_revision=revision,
            domain_names=tuple(names),
            prior_actor_profiles=tuple(prior),
        )

    def for_seat(self, access):
        if not access or self.name == READ_ONLY:
            return self
        sync = access["mode"] == "git-sync" and self.development
        names = tuple(sorted(set(self.domain_names) | set(access["domains"])))
        if not sync and names == tuple(sorted(self.domain_names)):
            return self
        if sync:
            _validate_development(self.worktree, self.scratch, self.control_dirs, sync=True)
        suffix = "_seat_" + str(access["revision"])
        return replace(
            self,
            name=self.name + suffix,
            base_name=(self.base_name or self.name) + suffix,
            git_sync=sync,
            domain_names=names,
            child_scope=self,
        )

    def original_profile(self, actor, name):
        if name == self.name or (actor, name) in self.prior_actor_profiles:
            return True
        if self.base_name is None:
            return False
        return name == self.base_name

    @property
    def scratch(self):
        return self.worktree / ".harness-scratch" / "tmp" if self.development else None

    @classmethod
    def for_generation(cls, worktree, reservation, spec, *, control_dirs=(), development=False):
        if development and spec.get("managed_workspace_write") is not True:
            raise ValueError("Managed development requires the workspace-write launch")
        if spec.get("managed_workspace_write") is not True:
            return cls(worktree)
        identity = f"{reservation['lineage']}:{reservation['epoch']}".encode()
        prefix = "harness_development_" if development else "harness_worktree_"
        policy = cls(
            worktree,
            prefix + hashlib.sha256(identity).hexdigest()[:32],
            control_dirs,
            development,
        )
        if development:
            _validate_development(worktree, policy.scratch, control_dirs)
        return policy

    def start_params(self, config):
        if self.name == READ_ONLY:
            return {"permissions": self.name, "config": config}
        if self.narrowed:
            return {
                "permissions": self.name,
                "config": {
                    **config,
                    "permissions": {self.name: self.narrow_declaration()},
                    "default_permissions": self.name,
                },
                **({"approvalsReviewer": AUTO_REVIEW} if self.development else {}),
            }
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
        scope = {
            "permissions": self.name,
            "runtimeWorkspaceRoots": [str(path)],
            "config": {"permissions": {self.name: profile}},
        }
        if self.development:
            self._development_scope(scope, profile, files)
        if self.domain_names:
            if not self.development:
                profile["network"] = {
                    "enabled": True,
                    "allow_local_binding": False,
                    "allow_upstream_proxy": False,
                    "enable_socks5": False,
                    "enable_socks5_udp": False,
                    "dangerously_allow_non_loopback_proxy": False,
                    "dangerously_allow_all_unix_sockets": False,
                    "domains": {},
                }
                scope["config"]["features"] = {"network_proxy": True}
            profile["network"]["domains"].update(dict.fromkeys(self.domain_names, "allow"))
        return scope

    def _development_scope(self, scope, profile, files):
        scratch = self.scratch
        assert scratch is not None
        git = self.worktree / ".git"
        files.update(
            {str(git / name): "write" for name in (*_DEV_GIT_DIRECTORIES, *_DEV_GIT_FILES)}
        )
        if self.git_sync:
            files.update({str(git / name): "write" for name in (*_SYNC_DIRECTORIES, *_SYNC_FILES)})
        files[str(git / "objects" / "info")] = "read"
        files.update({str(scratch.parent): "read", str(scratch): "write"})
        profile["network"] = {
            "enabled": True,
            "allow_local_binding": True,
            "allow_upstream_proxy": False,
            "enable_socks5": False,
            "enable_socks5_udp": False,
            "dangerously_allow_non_loopback_proxy": False,
            "dangerously_allow_all_unix_sockets": False,
            "domains": {"127.0.0.1": "allow", "localhost": "allow"},
            "unix_sockets": {str(scratch): "allow"},
        }
        scope["approvalsReviewer"] = AUTO_REVIEW
        scope["config"].update(
            features={"network_proxy": True},
            approvals_reviewer=AUTO_REVIEW,
            shell_environment_policy={"set": {"TMPDIR": str(scratch)}},
        )

    def server_profile_argument(self, profile):
        return f"permissions.{self.name}=" + _toml(profile)

    def restored_config_matches(self, profile, config_reply, requirements):
        effective = config_reply.get("config") if isinstance(config_reply, dict) else None
        if not isinstance(effective, dict) or not isinstance(effective.get("permissions"), dict):
            return False
        profiles = dict(effective["permissions"])
        if not _declared_profile_matches(profiles.pop(self.name, None), profile):
            return False
        return self.development_config_matches(
            {"config": {**effective, "permissions": profiles}}, requirements
        )

    def development_config_matches(self, config_reply, requirements_reply):
        if not self.development and not self.domain_names:
            return True
        # A pre-existing generated profile could be deep-merged with request
        # values. An administrator network envelope can override proxy values.
        if not isinstance(config_reply, dict) or not isinstance(requirements_reply, dict):
            return False
        config = config_reply.get("config")
        if not isinstance(config, dict) or "requirements" not in requirements_reply:
            return False
        features = config.get("features")
        if not isinstance(features, dict) or features.get("network_proxy") is not True:
            return False
        permissions = config.get("permissions")
        if permissions is not None and (
            not isinstance(permissions, dict) or self.name in permissions
        ):
            return False
        requirements = requirements_reply["requirements"]
        return requirements is None or (
            isinstance(requirements, dict)
            and "network" in requirements
            and requirements["network"] is None
        )

    def matches_profile(self, profile):
        if not isinstance(profile, dict) or profile.get("id") != self.name:
            return False
        return self.name == READ_ONLY or profile.get("extends") == READ_ONLY

    def binding(self):
        binding = {"profile": self.base_name or self.name}
        if self.name != READ_ONLY:
            # Scope fingerprints are persisted across upgrades and cold resumes.
            policy = json.dumps(
                replace(
                    self,
                    name=self.base_name or self.name,
                    base_name=None,
                    domain_names=(),
                    domain_revision=0,
                )._workspace_scope(),
                sort_keys=True,
                separators=(",", ":"),
            )
            binding["workspace_scope_sha256"] = hashlib.sha256(policy.encode()).hexdigest()
        if self.development:
            binding.update(development=True, approvals_reviewer=AUTO_REVIEW)
        return binding

    def matches_start(self, result):
        if not self.matches_profile(result.get("activePermissionProfile")):
            return False
        sandbox = result.get("sandbox")
        if not isinstance(sandbox, dict):
            return False
        if self.name == READ_ONLY or self.narrowed:
            return (
                (not self.development or result.get("approvalsReviewer") == AUTO_REVIEW)
                and sandbox.get("type") == "readOnly"
                and sandbox.get("networkAccess", False) is False
            )
        roots = sandbox.get("writableRoots")
        path = str(self.worktree)
        if self.development:
            return self._matches_development_start(result, sandbox, roots)
        return (
            result.get("runtimeWorkspaceRoots") == [path]
            and sandbox.get("type") == "workspaceWrite"
            and roots in ([], [path])
            and sandbox.get("networkAccess") is bool(self.domain_names)
            and sandbox.get("excludeSlashTmp") is True
            and sandbox.get("excludeTmpdirEnvVar") is True
        )

    def _matches_development_start(self, result, sandbox, roots):
        git = self.worktree / ".git"
        writable = {str(git / name) for name in (*_DEV_GIT_DIRECTORIES, *_DEV_GIT_FILES)}
        if self.git_sync:
            writable.update(str(git / name) for name in (*_SYNC_DIRECTORIES, *_SYNC_FILES))
        writable.add(str(self.scratch))
        return (
            result.get("runtimeWorkspaceRoots") == [str(self.worktree)]
            and isinstance(roots, list)
            and len(roots) == len(writable)
            and all(isinstance(root, str) for root in roots)
            and set(roots) == writable
            and sandbox.get("type") == "workspaceWrite"
            and sandbox.get("networkAccess") is True
            and sandbox.get("excludeSlashTmp") is True
            and sandbox.get("excludeTmpdirEnvVar") is True
            and result.get("approvalPolicy") == "on-request"
            and result.get("approvalsReviewer") == AUTO_REVIEW
        )
