"""Load portable manifests and compile their launch settings without side effects."""

import hashlib
import json
import os
import re
import tomllib
from collections.abc import Mapping
from copy import deepcopy
from importlib import resources
from pathlib import Path

from . import claude, qwen

_MODEL_FIELDS = ("model", "effort")
OPERATOR_ADAPTERS = {"claude": claude, "qwen": qwen}
PROVIDERS = ("codex", *OPERATOR_ADAPTERS)
PRESETS = ("small-team", "mixed-team", "claude-team")
_MIXED_CODEX_ASSETS = {"roles/engineer.md", "roles/luna.md", "roles/deep-review.md"}
_FIXTURE_SOURCE = "bundled-fixture"
_FIXTURE_MODELS = {
    "gpt-6-luna": ("medium",),
    "gpt-6.1-terra": ("medium",),
    "gpt-6.2-sol": ("medium", "high", "xhigh"),
    "gpt-6.3-astra": ("high", "xhigh"),
    "gpt-6.2-astra": ("high", "xhigh"),
}


class ConfigError(ValueError):
    """A portable manifest, asset or chosen launch setting is invalid."""


class _CatalogMiss(ConfigError):
    """A model or effort needs a different catalog to validate it."""


def _text(value, label: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ConfigError(f"{label} must be a nonempty string without surrounding whitespace")
    if any(ord(character) < 32 for character in value):
        raise ConfigError(f"{label} contains a control character")
    return value


def _name(value, label: str) -> str:
    name = _text(value, label)
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name) is None:
        raise ConfigError(
            f"{label} must be a name containing letters, digits, hyphens or underscores"
        )
    return name


def _table(value, label: str, allowed=None) -> Mapping:
    if not isinstance(value, Mapping):
        raise ConfigError(f"{label} must be a table")
    if allowed is not None:
        unknown = [key for key in value if key not in allowed]
        if unknown:
            raise ConfigError(f"{label}.{unknown[0]} is not supported by schema 1")
    return value


def _integer(value, label: str, minimum: int = 1) -> int:
    if type(value) is not int or value < minimum:
        raise ConfigError(f"{label} must be an integer of at least {minimum}")
    return value


def _strings(value, label: str) -> list[str]:
    if not isinstance(value, list):
        raise ConfigError(f"{label} must be an array of strings")
    result = [_text(item, label) for item in value]
    if len(result) != len(set(result)):
        raise ConfigError(f"{label} contains duplicate entries")
    return result


def _asset_name(value, label: str) -> str:
    name = _text(value, label)
    if "\\" in name or ":" in name or any(part in {"", ".", ".."} for part in name.split("/")):
        raise ConfigError(
            f"{label} must be a portable relative path inside the configuration bundle"
        )
    return name


def _manifest(source: str) -> dict:
    if not isinstance(source, str):
        raise ConfigError("the configuration bundle needs a text team.toml")
    try:
        manifest = tomllib.loads(source)
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"invalid team.toml: {error}") from error
    if type(manifest.get("schema")) is not int or manifest["schema"] != 1:
        raise ConfigError("team.toml requires schema = 1")
    return manifest


def _instructions(manifest: Mapping) -> dict[str, str]:
    paths = {}
    for name, value in _table(manifest.get("roles"), "roles").items():
        _name(name, "role name")
        role = _table(value, f"roles.{name}")
        paths[name] = _asset_name(role.get("instructions"), f"roles.{name}.instructions")
    return paths


def preset_files(template: str) -> dict[str, str]:
    """Read the built-in preset as portable text files relative to .harness."""
    if template not in PRESETS:
        raise ConfigError(
            f"unknown template {template!r}. Available templates: {', '.join(PRESETS)}"
        )
    bundles = resources.files("harness").joinpath("presets")

    def read(name: str) -> str:
        bundle = (
            "small-team" if template == "mixed-team" and name in _MIXED_CODEX_ASSETS else template
        )
        try:
            return bundles.joinpath(bundle, *name.split("/")).read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            raise ConfigError(f"could not read preset asset {name!r}: {error}") from error

    source = read("team.toml")
    names = sorted(set(_instructions(_manifest(source)).values()) - {"team.toml"})
    return {"team.toml": source, **{name: read(name) for name in names}}


def read_config(directory: Path) -> dict[str, str]:
    """Read the manifest and only its referenced assets from a bounded bundle."""
    if directory.is_symlink():
        raise ConfigError("the configuration directory must not be a symbolic link")
    try:
        base = directory.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise ConfigError(f"could not open configuration directory: {error}") from error
    if not base.is_dir():
        raise ConfigError("configuration path must be a directory")

    def read(name: str) -> str:
        try:
            target = (base / name).resolve(strict=True)
            if not target.is_relative_to(base):
                raise ConfigError(f"configuration asset {name!r} escapes the bundle")
            if not target.is_file():
                raise ConfigError(f"configuration asset {name!r} must be a file")
            return target.read_text(encoding="utf-8")
        except (OSError, RuntimeError, UnicodeError) as error:
            raise ConfigError(f"could not read configuration asset {name!r}: {error}") from error

    source = read("team.toml")
    names = sorted(set(_instructions(_manifest(source)).values()) - {"team.toml"})
    return {"team.toml": source, **{name: read(name) for name in names}}


def _fingerprint(value) -> str:
    serialized = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _model_fields(table: Mapping, label: str) -> dict[str, str]:
    return {key: _text(table[key], f"{label}.{key}") for key in _MODEL_FIELDS if key in table}


def _provider(table, label):
    if "provider" not in table:
        return "codex", "legacy-default"
    source = f"{label}.provider"
    provider = _text(table["provider"], source)
    if provider not in PROVIDERS:
        raise ConfigError(f"{source} must be one of {', '.join(PROVIDERS)}")
    return provider, source


def _root_selection(raw, label):
    choice = _table(
        raw, label, {*_MODEL_FIELDS, "service_tier", "provider", "role", "worktree", "max_children"}
    )
    return choice, _provider(choice, label)


def seat_provider(files, alias):
    """Resolve a seat's adapter without compiling its models or discovering a host."""
    manifest = _manifest(files.get("team.toml"))
    roots = _table(manifest.get("roots", {}), "roots")
    if alias not in roots:
        raise ConfigError(f"Unknown seat {alias!r}")
    return _root_selection(roots[alias], f"roots.{alias}")[1]


def _model_catalog(catalog) -> tuple[Mapping, str, int | None]:
    if catalog is None:
        return _FIXTURE_MODELS, _FIXTURE_SOURCE, None
    data = _table(catalog, "catalog")
    if "models" in data:
        _table(data, "catalog", {"models", "source", "max_children"})
        models = _table(data["models"], "catalog.models")
        source = _text(data.get("source", "injected-catalog"), "catalog.source")
        cap = (
            _integer(data["max_children"], "catalog.max_children", 0)
            if "max_children" in data
            else None
        )
    else:
        models, source, cap = data, "injected-catalog", None
    result = {}
    for model, efforts in models.items():
        _text(model, "catalog model")
        if isinstance(efforts, (str, bytes, Mapping)):
            raise ConfigError(f"catalog efforts for {model!r} must be a collection of strings")
        try:
            result[model] = tuple(
                _text(effort, f"catalog efforts for {model!r}") for effort in efforts
            )
        except TypeError as error:
            raise ConfigError(
                f"catalog efforts for {model!r} must be a collection of strings"
            ) from error
    return result, source, cap


def _validate_pair(
    values: Mapping, provenance: Mapping, models: Mapping, catalog_source: str
) -> None:
    model, effort = values["model"], values["effort"]
    allowed = models.get(model)
    if allowed is None:
        raise _CatalogMiss(
            f"model {model!r} from {provenance['model']} is absent in {catalog_source}"
        )
    if effort not in allowed:
        allowed_text = ", ".join(sorted(set(allowed))) or "none"
        raise _CatalogMiss(
            f"effort {effort!r} from {provenance['effort']} is not supported for model {model!r} "
            f"from {provenance['model']} in {catalog_source}. Available efforts: {allowed_text}"
        )


def _defaults(manifest: Mapping) -> dict:
    raw = _table(
        manifest.get("defaults", {}),
        "defaults",
        {*_MODEL_FIELDS, "reviewer", "wake", "mail", "peer_mail_handlers", "max_children"},
    )
    defaults = {
        **_model_fields(raw, "defaults"),
        "reviewer": _name(raw.get("reviewer", "luna"), "defaults.reviewer"),
        "wake": _text(raw.get("wake", "single-parent"), "defaults.wake"),
        "mail": _text(raw.get("mail", "durable-notice"), "defaults.mail"),
        "peer_mail_handlers": _strings(
            raw.get("peer_mail_handlers", ["reviewer"]), "defaults.peer_mail_handlers"
        ),
    }
    if "max_children" in raw:
        defaults["max_children"] = _integer(raw["max_children"], "defaults.max_children", 0)
    return defaults


def _compile_roles(
    files: Mapping,
    manifest: Mapping,
    defaults: Mapping,
    models: Mapping,
    source: str,
    *,
    validate_codex: bool,
) -> tuple[dict, dict]:
    assets = _instructions(manifest)
    definitions = manifest["roles"]
    roles, revs = {}, {}
    for name, instructions in assets.items():
        label = f"roles.{name}"
        raw = _table(
            definitions[name],
            label,
            {
                *_MODEL_FIELDS,
                "kind",
                "instructions",
                "duties",
                "slots",
                "peer_mail_handlers",
                "sibling_wait_transfer",
                "provider",
            },
        )
        kind = raw.get("kind")
        if kind not in ("root", "child"):
            raise ConfigError(f"{label}.kind must be root or child")
        if (
            kind == "child"
            and {
                "slots",
                "peer_mail_handlers",
                "sibling_wait_transfer",
                "provider",
            }
            & raw.keys()
        ):
            raise ConfigError(
                f"{label} is a child role and cannot define root slots, handlers or providers"
            )
        provider, _ = _provider(raw, label)
        if not isinstance(files.get(instructions), str):
            raise ConfigError(f"{label}.instructions needs the text asset {instructions!r}")
        role = {
            "kind": kind,
            "instructions": instructions,
            "duties": _strings(raw.get("duties", []), f"{label}.duties"),
            **({"provider": provider} if "provider" in raw else {}),
            **_model_fields(raw, label),
        }
        roles[name] = role
        if kind == "child":
            if not all(key in role for key in _MODEL_FIELDS):
                raise ConfigError(f"{label} must specify a fixed model and effort")
            revs[name] = _fingerprint({"role": role, "instructions": files[instructions]})

    has_operator_roles = False
    codex_children = set()
    for name, role in roles.items():
        if role["kind"] == "root":
            label = f"roles.{name}"
            raw = definitions[name]
            provider = role.get("provider", "codex")
            if provider != "codex":
                has_operator_roles = True
                if "effort" in role:
                    raise ConfigError(
                        f"{label}.effort has no qualified {provider.capitalize()} mapping"
                    )
            role.update(_compile_roster(raw, label, defaults, roles, revs, provider=provider))
            if "sibling_wait_transfer" in raw:
                transfer = raw["sibling_wait_transfer"]
                if provider != "codex" and transfer is True:
                    raise ConfigError(
                        f"{label}.sibling_wait_transfer is unavailable for {provider.capitalize()}"
                    )
                if type(transfer) is not bool or (
                    transfer and not any(name != "reviewer" for name in role["peer_mail_handlers"])
                ):
                    raise ConfigError(
                        f"{label}.sibling_wait_transfer requires a boolean and an eligible sibling when enabled"
                    )
                role["sibling_wait_transfer"] = transfer
            if provider == "codex":
                codex_children.update(slot["role"] for slot in role["slots"].values())
                for field in _MODEL_FIELDS:
                    if field in defaults:
                        role.setdefault(field, defaults[field])
            revs[name] = _fingerprint({"role": role, "instructions": files[assets[name]]})
    if validate_codex:
        for name, role in roles.items():
            if role["kind"] == "child" and (not has_operator_roles or name in codex_children):
                label = f"roles.{name}"
                _validate_pair(
                    role, {key: f"{label}.{key}" for key in _MODEL_FIELDS}, models, source
                )
    return roles, revs


def _compile_roster(
    raw: Mapping,
    label: str,
    defaults: Mapping,
    roles: Mapping,
    revisions: Mapping,
    *,
    provider: str,
) -> dict:
    def slot(child_name: str, activation: str, count: int, source: str) -> dict:
        child = roles.get(child_name)
        if child is None or child["kind"] != "child":
            raise ConfigError(f"{source} must reference a child role. Got {child_name!r}")
        return {
            "role": child_name,
            "activation": activation,
            "count": count,
            "model": child["model"],
            "effort": child["effort"],
            "role_revision": revisions[child_name],
        }

    slots = (
        {"reviewer": slot(defaults["reviewer"], "startup", 1, "defaults.reviewer")}
        if provider == "codex"
        else {}
    )
    for name, spec in _table(raw.get("slots", {}), f"{label}.slots").items():
        _name(name, f"{label} slot name")
        slot_path = f"{label}.slots.{name}"
        if name == "reviewer" and provider == "codex":
            raise ConfigError(f"{slot_path} duplicates the implicit reviewer slot")
        spec = _table(spec, slot_path, {"role", "activation", "count"})
        child_name = _name(spec.get("role"), f"{slot_path}.role")
        activation = spec.get("activation")
        if activation not in ("startup", "demand"):
            raise ConfigError(f"{slot_path}.activation must be startup or demand")
        if provider != "codex" and activation == "startup":
            raise ConfigError(
                f"{slot_path} requires a startup child, unavailable for {provider.capitalize()}"
            )
        count = _integer(spec.get("count", 1), f"{slot_path}.count")
        slots[name] = slot(child_name, activation, count, f"{slot_path}.role")

    handler_path = (
        f"{label}.peer_mail_handlers"
        if "peer_mail_handlers" in raw
        else "defaults.peer_mail_handlers"
    )
    inherited_handlers = defaults["peer_mail_handlers"] if provider == "codex" else []
    handlers = _strings(raw.get("peer_mail_handlers", inherited_handlers), handler_path)
    if provider != "codex" and handlers:
        raise ConfigError(
            f"{handler_path} requires managed peer mail, unavailable for {provider.capitalize()}"
        )
    for name in handlers:
        selected = slots.get(name)
        if selected is None:
            raise ConfigError(f"{handler_path} references unknown slot {name!r} for {label}")
        if selected["count"] != 1 or "peer-mail" not in roles[selected["role"]]["duties"]:
            raise ConfigError(
                f"{handler_path} requires slot {name!r} to have one child with the peer-mail duty"
            )
    return {"slots": slots, "peer_mail_handlers": handlers}


def _compile_roots(
    manifest,
    specs,
    roles,
    revisions,
    defaults,
    overrides,
    models,
    source,
    catalog_cap,
    *,
    validate_codex,
) -> dict:
    overrides = _table(overrides if overrides is not None else {}, "overrides")
    for alias in overrides:
        if alias not in specs:
            raise ConfigError(f"overrides references unknown root {alias!r}")
    roots = {}
    for alias, (raw, (provider, provider_source)) in specs.items():
        _name(alias, "root alias")
        label = f"roots.{alias}"
        name = _name(raw.get("role"), f"{label}.role")
        role = roles.get(name)
        if role is None or role["kind"] != "root":
            raise ConfigError(f"{label}.role must reference a root role. Got {name!r}")
        role_provider = role.get("provider", "codex")
        if role_provider != provider:
            raise ConfigError(
                f"{label} selects {provider}, but role {name!r} requires {role_provider}"
            )
        launch_path = f"overrides.{alias}"
        launch = _table(overrides.get(alias, {}), launch_path, _MODEL_FIELDS)
        settings, provenance = {}, {}
        layers = (
            (manifest["roles"][name], f"roles.{name}"),
            (raw, label),
            (launch, launch_path),
        )
        if provider == "codex":
            layers = ((defaults, "defaults"), *layers)
        for values, prefix in layers:
            for key, value in _model_fields(values, prefix).items():
                settings[key], provenance[key] = value, f"{prefix}.{key}"
        if provider == "codex":
            for key in _MODEL_FIELDS:
                if key not in settings:
                    raise ConfigError(f"{label} has no resolved {key}")
            if validate_codex:
                _validate_pair(settings, provenance, models, source)
            child_count = sum(slot["count"] for slot in role["slots"].values())
        else:
            if "effort" in settings:
                raise ConfigError(
                    f"{provenance['effort']} has no qualified {provider.capitalize()} mapping"
                )
            for key in _MODEL_FIELDS:
                if key not in settings:
                    settings[key], provenance[key] = None, "native-default"
            child_count = 0
        if "service_tier" in raw:
            if provider != "codex" or raw["service_tier"] not in ("default", "priority"):
                raise ConfigError(f"{label}.service_tier requires Codex default or priority")
            settings["service_tier"] = raw["service_tier"]
            provenance["service_tier"] = f"{label}.service_tier"
        if "provider" in raw:
            provenance["provider"] = provider_source
        root_cap = (
            _integer(raw["max_children"], f"{label}.max_children", 0)
            if "max_children" in raw
            else None
        )
        provider_cap = catalog_cap if validate_codex and provider == "codex" else None
        for cap, cap_source in (
            (provider_cap, f"{source} max_children"),
            (defaults.get("max_children"), "defaults.max_children"),
            (root_cap, f"{label}.max_children"),
        ):
            if cap is not None and child_count > cap:
                raise ConfigError(
                    f"{label} requests {child_count} children, exceeding {cap_source} ({cap})"
                )
        roots[alias] = {
            "role": name,
            "role_revision": revisions[name],
            "worktree": _text(raw.get("worktree", "."), f"{label}.worktree"),
            **({"provider": provider} if "provider" in raw else {}),
            **settings,
            "provenance": provenance,
            "slots": deepcopy(role["slots"]),
            "peer_mail_handlers": list(role["peer_mail_handlers"]),
            "native_slot_cap": child_count,
            **(
                {
                    "slot_support": {
                        slot: {
                            "status": "unavailable",
                            "reason": f"{provider.capitalize()} operator launch has no qualified native child slots.",
                        }
                        for slot in role["slots"]
                    }
                }
                if provider != "codex"
                else {}
            ),
            **(
                {"sibling_wait_transfer": role["sibling_wait_transfer"]}
                if "sibling_wait_transfer" in role
                else {}
            ),
        }
    return roots


def _routes(manifest: Mapping, roles: Mapping) -> dict:
    raw = _table(manifest.get("routes", {}), "routes", {"by_role"})
    routes = {}
    root_roles = {name for name, role in roles.items() if role["kind"] == "root"}
    for source, destinations in _table(raw.get("by_role", {}), "routes.by_role").items():
        label = f"routes.by_role.{source}"
        targets = _strings(destinations, label)
        if source not in root_roles or any(target not in root_roles for target in targets):
            raise ConfigError(f"{label} must connect root roles")
        for name in (source, *targets):
            provider = roles[name].get("provider", "codex")
            if targets and provider != "codex":
                raise ConfigError(
                    f"{label} requires managed peer mail, unavailable for {provider.capitalize()}"
                )
        routes[source] = targets
    return {"by_role": routes}


def compile_config(
    files: Mapping[str, str], *, overrides=None, catalog=None, validate_codex=True
) -> dict:
    """Compile text assets into JSON-compatible settings with per-field provenance.

    An injected catalog is a mapping of models to efforts, or a table with a
    ``models`` mapping and optional ``source`` and ``max_children``. The latter
    counts native children excluding their parent.
    An operator-only launch may skip validation against the unrelated Codex
    catalog while still checking portable configuration and provider compatibility.
    """
    files = _table(files, "configuration files")
    manifest = _manifest(files.get("team.toml"))
    _table(manifest, "team.toml", {"schema", "team", "defaults", "roles", "roots", "routes"})
    team = _text(manifest.get("team"), "team")
    specs = {
        alias: _root_selection(raw, f"roots.{alias}")
        for alias, raw in _table(manifest.get("roots", {}), "roots").items()
    }
    models, source, catalog_cap = _model_catalog(catalog)
    defaults = _defaults(manifest)
    roles, revisions = _compile_roles(
        files, manifest, defaults, models, source, validate_codex=validate_codex
    )
    compiled = {
        "schema": 1,
        "team": team,
        "defaults": defaults,
        "catalog_source": source,
        "role_revisions": revisions,
        "roles": roles,
        "roots": _compile_roots(
            manifest,
            specs,
            roles,
            revisions,
            defaults,
            overrides,
            models,
            source,
            catalog_cap,
            validate_codex=validate_codex,
        ),
        "routes": _routes(manifest, roles),
    }
    return {**compiled, "digest": _fingerprint(compiled)}


def compile_portable(files, *, project: Path):
    """Resolve editing defaults offline, consulting the installed catalog for additional choices."""
    try:
        return compile_config(files), None
    except _CatalogMiss:
        from . import host

        report = host.host_report()
        return compile_installed(files, report, project=project)


def _effective_catalog(project, report, layout):
    """Check each extra choice where it will run, even for shared child roles."""
    from . import discovery, host

    groups = {}
    bound = set()
    for root in layout["roots"].values():
        if root.get("provider", "codex") != "codex":
            continue
        target = (project / root["worktree"]).resolve()
        choices = groups.setdefault(target, [])
        choices.append((root, root["provenance"]))
        for slot in root["slots"].values():
            role = slot["role"]
            bound.add(role)
            choices.append((slot, {k: f"roles.{role}.{k}" for k in _MODEL_FIELDS}))
    # Roles exported without a seat use the configuration checkout. Preserve
    # provider isolation for children used only by operator-controlled roles.
    mixed = any(r.get("provider", "codex") != "codex" for r in layout["roles"].values())
    codex_children = {
        slot["role"]
        for role in layout["roles"].values()
        if role.get("provider", "codex") == "codex"
        for slot in role.get("slots", {}).values()
    }
    for name, role in layout["roles"].items():
        if role["kind"] == "child" and name not in bound and (not mixed or name in codex_children):
            groups.setdefault(project, []).append(
                (role, {k: f"roles.{name}.{k}" for k in _MODEL_FIELDS})
            )

    bundled = report.get("models") or _FIXTURE_MODELS
    verified = {}
    repo = None
    for target, choices in groups.items():
        models = bundled
        if any(c["effort"] not in bundled.get(c["model"], ()) for c, _ in choices):
            # A sibling can miss the catalog while this roster is fully bundled.
            # Only a worktree-specific probe needs discovery here. Launch still
            # verifies the selected checkout independently.
            if repo is None:
                repo = discovery.discover(project)
                if repo.worktree != project:
                    raise ConfigError("Choose the original configuration worktree.")
            if target not in repo.worktrees:
                raise ConfigError(
                    "Model discovery requires a registered worktree of this repository."
                )
            selected = discovery.discover(target)
            if (selected.worktree, selected.common_dir, selected.device, selected.inode) != (
                target,
                repo.common_dir,
                repo.device,
                repo.inode,
            ):
                raise ConfigError("The model catalog target changed. Review the worktree.")
            identity = target.stat()
            models = host.effective_models(report, worktree=target)
            if not os.path.samestat(target.stat(), identity) or target.resolve() != target:
                raise ConfigError(f"Cannot verify the effective Codex catalog in {target}.")
            if not models:
                # A bundled-only host cannot attest additional choices.
                return None
        for choice, provenance in choices:
            _validate_pair(choice, provenance, models, "codex-effective")
            verified.setdefault(choice["model"], set()).add(choice["effort"])
    # This portable record reproduces the configuration digest. Never consult it
    # as evidence that another checkout supports the same pair.
    return {"source": "codex-effective", "models": {k: sorted(v) for k, v in verified.items()}}


def compile_installed(files, report, *, project: Path, seat=None, **options):
    models = report.get("models")
    catalog = {"source": "codex-bundled", "models": models} if models else None
    try:
        return compile_config(files, catalog=catalog, **options), catalog
    except _CatalogMiss:
        layout = compile_config(files, overrides=options.get("overrides"), validate_codex=False)
        if seat is not None:
            # An unavailable sibling must not prevent an independent launch.
            # Validate the whole structure, but qualify only this roster here.
            if seat not in layout["roots"]:
                raise ConfigError("Select a configured root.") from None
            root = layout["roots"][seat]
            selected = {
                **layout,
                "roots": {seat: root},
                "roles": {
                    name: layout["roles"][name]
                    for name in [root["role"], *(s["role"] for s in root["slots"].values())]
                },
            }
            catalog = _effective_catalog(project, report, selected)
            if catalog is None:
                raise
            return layout, catalog
        catalog = _effective_catalog(project, report, layout)
        if catalog is None:
            raise
        return compile_config(files, catalog=catalog, **options), catalog
