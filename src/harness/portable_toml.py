"""Emit deterministic TOML for the portable manifest's supported value types."""

import json
import re
from collections.abc import Mapping

_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")


def _quoted(value: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeError as error:
        raise ValueError("Portable TOML text must encode as UTF-8") from error
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007F")


def _key(name: str) -> str:
    return name if _BARE_KEY.fullmatch(name) else _quoted(name)


def _value(value: object) -> str:
    if isinstance(value, str):
        return _quoted(value)
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is int:
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_value(item) for item in value) + "]"
    raise ValueError(f"Unsupported portable TOML value type: {type(value).__name__}")


def dumps(data: Mapping[str, object]) -> str:
    """Render nested mappings as tables, with sorted keys and exact array order."""
    if not isinstance(data, Mapping):
        raise ValueError("Portable TOML requires a table")
    lines: list[str] = []

    def table(values: Mapping[str, object], path: tuple[str, ...]) -> None:
        if any(not isinstance(key, str) for key in values):
            raise ValueError("Portable TOML keys must be strings")
        if path:
            if lines:
                lines.append("")
            lines.append("[" + ".".join(_key(part) for part in path) + "]")
        keys = sorted(values)
        for key in keys:
            if not isinstance(values[key], Mapping):
                lines.append(f"{_key(key)} = {_value(values[key])}")
        for key in keys:
            if isinstance(values[key], Mapping):
                table(values[key], (*path, key))

    table(data, ())
    return "\n".join(lines) + "\n" if lines else ""
