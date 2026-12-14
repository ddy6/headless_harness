"""Root-scoped terminal choices and independently acknowledged user-default edits."""

import json
import os
import re
import stat
import tomllib
from pathlib import Path

from . import store

EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent")
TIERS = (None, "default", "priority")
KINDS = ("thread", "default", "permission", "limitation", "turn")


def model_id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}", value)


def user_config(env):
    env = os.environ if env is None else env
    home = Path(env.get("CODEX_HOME") or Path(env.get("HOME") or Path.home()) / ".codex")
    return home / "config.toml"


def trusted_checkout(worktree):
    """Read the exact user decision. Never infer trust from a parent or another worktree."""
    path = user_config(None)
    try:
        if not path.is_absolute() or worktree.resolve(strict=True) != worktree:
            return False
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
                return False
            raw = f.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            return False
        projects = tomllib.loads(raw.decode()).get("projects")
        entry = projects.get(str(worktree)) if isinstance(projects, dict) else None
        return isinstance(entry, dict) and entry.get("trust_level") == "trusted"
    except (OSError, ValueError, RuntimeError):
        return False


def default_edit(method, params, path):
    """The native save prompt targets the user layer. Never accept caller-selected paths."""
    common = {"expectedVersion", "filePath"}
    if (
        not path.is_absolute()
        or params.get("filePath") not in (None, str(path))
        or (
            params.get("expectedVersion") is not None
            and not isinstance(params["expectedVersion"], str)
        )
    ):
        return None
    if method == "config/batchWrite":
        if (
            set(params) - (common | {"edits", "reloadUserConfig"})
            or type(params.get("reloadUserConfig", False)) is not bool
        ):
            return None
        edits = params.get("edits")
    else:
        edits = [{k: v for k, v in params.items() if k not in common}]
    if not isinstance(edits, list) or not 1 <= len(edits) <= 3:
        return None
    values = {}
    for edit in edits:
        if not isinstance(edit, dict) or set(edit) != {"keyPath", "value", "mergeStrategy"}:
            return None
        key, value = edit["keyPath"], edit["value"]
        if not isinstance(key, str) or key in values or edit["mergeStrategy"] != "replace":
            return None
        if key == "model":
            valid = value is None or model_id(value)
        elif key == "model_reasoning_effort":
            valid = value is None or value in EFFORTS
        elif key == "service_tier":
            valid = value in (None, "fast", "default")
        else:
            return None
        if not valid:
            return None
        values[key] = value
    return values


def default_receipt(path, reply, values):
    result = reply.get("result")
    row = {
        "scope": "user",
        "requested": values,
        "state": "refused" if "error" in reply else "unknown",
    }
    if not isinstance(result, dict) or result.get("filePath") != str(path):
        return row
    if result.get("status") not in ("ok", "okOverridden"):
        return row
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return row
            raw = f.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            return row
        user = tomllib.loads(raw.decode())
    except FileNotFoundError:
        user = {}
    except (OSError, ValueError):
        return row
    if all(user.get(k) == v for k, v in values.items()):
        row.update(state=result["status"], saved=values, version=result.get("version"))
        override = result.get("overriddenMetadata") or {}
        if result["status"] == "okOverridden" and isinstance(override, dict):
            source = ((override.get("overridingLayer") or {}).get("name") or {}).get("type")
            if isinstance(source, str):
                row["overriding_layer"] = source
            if len(values) == 1 and "effectiveValue" in override:
                key = next(iter(values))
                value = override.get("effectiveValue")
                if (
                    default_edit(
                        "config/value/write",
                        {"keyPath": key, "value": value, "mergeStrategy": "replace"},
                        path,
                    )
                    is not None
                ):
                    row["effective_default"] = {key: value}
    return row


def observe_default(receipt, readback, user_path):
    """Join just the edited keys to their native origins in this working directory."""
    if not isinstance(readback, dict) or not isinstance(receipt.get("version"), str):
        return
    config, origins, layers = (readback.get(k) for k in ("config", "origins", "layers"))
    if (
        not isinstance(config, dict)
        or not isinstance(origins, dict)
        or not isinstance(layers, list)
    ):
        return
    layers = [
        layer for layer in layers if isinstance(layer, dict) and isinstance(layer.get("name"), dict)
    ]
    saved = receipt["saved"]
    if not any(
        layer["name"].get("type") == "user"
        and layer["name"].get("file") == str(user_path)
        and layer["name"].get("profile") is None
        and layer.get("version") == receipt.get("version")
        and isinstance(layer.get("config"), dict)
        and all(layer["config"].get(k) == v for k, v in saved.items())
        for layer in layers
    ):
        return
    for key in saved:
        origin = origins.get(key)
        if not isinstance(origin, dict) or key not in config:
            continue
        value = config[key]
        if (
            default_edit(
                "config/value/write",
                {"keyPath": key, "value": value, "mergeStrategy": "replace"},
                user_path,
            )
            is None
        ):
            continue
        for layer in layers:
            source = layer["name"].get("type")
            if (
                isinstance(source, str)
                and layer["name"] == origin.get("name")
                and isinstance(origin.get("version"), str)
                and layer.get("version") == origin["version"]
                and isinstance(layer.get("config"), dict)
                and key in layer["config"]
                and layer["config"][key] == value
            ):
                receipt.setdefault("effective_default", {})[key] = value
                receipt.setdefault("effective_layers", {})[key] = source
                break


def verified_standard(path, readback, expected):
    """Prove the explicit user value, file and scoped native observation agree."""
    layers = readback.get("layers") if isinstance(readback, dict) else None
    if not isinstance(layers, list):
        return None
    users = [
        item
        for item in layers
        if isinstance(item, dict)
        and isinstance(item.get("name"), dict)
        and item["name"].get("type") == "user"
        and item["name"].get("profile") is None
    ]
    if len(users) != 1 or users[0].get("disabledReason"):
        return None
    version = users[0].get("version")
    if not isinstance(version, str) or not version or expected not in (None, version):
        return None
    reply = {"result": {"status": "ok", "filePath": str(path), "version": version}}
    receipt = default_receipt(path, reply, {"service_tier": "default"})
    if "saved" not in receipt:
        return None
    observe_default(receipt, readback, path)
    if receipt.get("effective_default") != {"service_tier": "default"}:
        return None
    receipt["unchanged"] = True
    return reply, receipt


def latest(db, lineage, epoch, thread, kind):
    row = db.execute(
        """SELECT seq,detail FROM events WHERE lineage=? AND epoch=? AND kind=?
        AND json_extract(detail,'$.thread')=? ORDER BY seq DESC LIMIT 1""",
        (lineage, epoch, "terminal-preference-" + kind, thread),
    ).fetchone()
    return {**json.loads(row["detail"]), "revision": row["seq"]} if row else {}


def report(db, lineage, epoch, thread):
    receipts = {k: latest(db, lineage, epoch, thread, k) for k in KINDS} if thread else {}
    result = {k: v for k, v in receipts.items() if v}
    if result:
        fields = []
        if thread_row := result.get("thread"):
            tier = thread_row.get("observedTier", "unknown")
            fields.append(
                f"Last native thread: {thread_row['model']} / {thread_row['effort']} · tier {tier or 'inherited'}"
            )
            if thread_row.get("launch_model"):
                fields.append(
                    f"Launch {thread_row['launch_model']} / {thread_row['launch_effort']}"
                )
            if "serviceTier" in thread_row:
                fields.append(f"Thread choice {thread_row['serviceTier'] or 'inherit'}")
        if saved := result.get("default"):
            fields.append(
                f"Last user default {saved['state']}: "
                + ", ".join(
                    f"{k}={v if v is not None else 'reset'}" for k, v in saved["requested"].items()
                )
            )
            if layers := saved.get("effective_layers"):
                for key in saved["requested"]:
                    if key in layers:
                        value = saved["effective_default"][key]
                        fields.append(
                            f"Effective default {key}={value if value is not None else 'inherited'} ({layers[key]} layer)"
                        )
                    else:
                        fields.append(f"Effective default {key} unknown")
            elif saved["state"] == "okOverridden":
                layer = saved.get("overriding_layer", "unknown layer")
                effective = saved.get("effective_default")
                readback = (
                    ", ".join(
                        f"{k}={v if v is not None else 'reset'}" for k, v in effective.items()
                    )
                    if effective
                    else "effective default unknown"
                )
                fields.append(f"Overridden by {layer} · {readback}")
            elif "saved" in saved:
                fields.append("Effective default unknown")
        if permission := result.get("permission"):
            fields.append(
                f"Root permission {permission['state']}: {permission['requested']} · last effective {permission['effective']} · domain revision {permission['domain_revision']}"
            )
        if issue := result.get("limitation"):
            fields.append(
                (
                    "Resolved limitation: "
                    if issue.get("state") == "resolved"
                    else "Last limitation: "
                )
                + (issue.get("reason") or f"{issue['operation']} ({issue.get('code')})")
            )
        result["summary"] = "; ".join(fields)
    return result


def record(db, root, kind, value):
    store.event(
        db,
        "terminal-preference-" + kind,
        root.lineage,
        root.epoch,
        {**value, "thread": root.thread},
    )


class Unavailable(ValueError):
    pass


def verify_available(transport, settings, tier):
    """Consult the receiving provider before applying an original explicit choice."""
    model, effort = settings
    if tier not in TIERS:
        raise Unavailable("Unsupported service tier.")
    cursor = None
    seen = set()
    found = False
    for _ in range(64):
        params = {"includeHidden": True, "limit": 100}
        if cursor:
            params["cursor"] = cursor
        from .managed_transport import ManagedRPCError

        try:
            page = transport._request("model/list", params)
        except ManagedRPCError as error:
            raise Unavailable(
                f"Receiving model/list refused ({error.code}). Original settings held."
            ) from error
        if not isinstance(page, dict) or not isinstance(page.get("data"), list):
            break
        for row in page["data"]:
            if not isinstance(row, dict):
                raise Unavailable("Invalid receiving catalog.")
            if model not in (row.get("id"), row.get("model")):
                continue
            if found:
                raise Unavailable("Ambiguous receiving model. Keep the original choice.")
            found = True
            if (
                not isinstance(row.get("supportedReasoningEfforts"), list)
                or not all(isinstance(item, dict) for item in row["supportedReasoningEfforts"])
                or not isinstance(row.get("serviceTiers", []), list)
                or not isinstance(row.get("additionalSpeedTiers", []), list)
            ):
                raise Unavailable("Incomplete receiving model.")
            if effort not in [
                item.get("reasoningEffort") for item in row.get("supportedReasoningEfforts", [])
            ]:
                raise Unavailable(
                    f"Receiving model {model} does not attest effort {effort}. Choose an explicit substitute."
                )
            tiers = {
                item["id"]
                for item in row.get("serviceTiers", [])
                if isinstance(item, dict) and isinstance(item.get("id"), str)
            }
            if tier == "priority" and not (
                {"priority", "fast"} & tiers or "fast" in row.get("additionalSpeedTiers", [])
            ):
                raise Unavailable(
                    f"Receiving model {model} does not attest priority service. Choose an explicit substitute."
                )
        cursor = page.get("nextCursor")
        if cursor is None:
            if found:
                return
            raise Unavailable(
                f"Model {model} unavailable on the receiving worker. Choose an explicit substitute."
            )
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            break
        seen.add(cursor)
    raise Unavailable("Receiving model catalog incomplete. The original choice is held.")
