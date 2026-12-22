"""Env-based config, dead easy: one loader, three formats (YAML/TOML/JSON).

    from darter.config import load_config, apply_env_overrides, validate

    raw = load_config("settings.yaml")           # or .toml or .json
    raw = apply_env_overrides(raw, "DARTER")     # DARTER_DB__URL=... wins
    cfg = validate(raw, AppConfig)               # your dataclass tree
    print(cfg.db.url)

Without a dataclass, `validate(raw)` wraps the tree in `Node` so `cfg.db.url`
works with attribute access anyway.
"""

from __future__ import annotations

import json
import os
from dataclasses import fields, is_dataclass, MISSING
from typing import Any

__all__ = ["load_config", "apply_env_overrides", "validate", "Node", "ConfigError"]


class ConfigError(Exception):
    pass


def load_config(path: str) -> dict[str, Any]:
    """Loads YAML, TOML or JSON by file extension."""
    suffix = os.path.splitext(path)[1].lower()
    with open(path, "rb") as handle:
        data = handle.read()
    if suffix == ".json":
        return json.loads(data)
    if suffix == ".toml":
        import tomllib  # stdlib, 3.11+

        return tomllib.loads(data.decode("utf-8"))
    if suffix in (".yaml", ".yml"):
        try:
            import yaml  # type: ignore[import-untyped]
        except ImportError as exc:  # pragma: no cover
            raise ConfigError(
                "YAML config needs the 'yaml' extra: pip install darter[yaml]"
            ) from exc
        return yaml.safe_load(data.decode("utf-8"))
    raise ConfigError(f"unsupported config format: {path!r} (use .yaml/.toml/.json)")


def apply_env_overrides(raw: dict[str, Any], prefix: str = "DARTER") -> dict[str, Any]:
    """Environment variables override nested keys: PREFIX_A__B=C sets raw['a']['b']."""
    out = _deep_copy(raw)
    prefix_env = f"{prefix}_"
    for key, value in os.environ.items():
        if not key.startswith(prefix_env):
            continue
        path = key[len(prefix_env):].lower().split("__")
        target = out
        for part in path[:-1]:
            node = target.get(part)
            if not isinstance(node, dict):
                node = {}
                target[part] = node
            target = node
        target[path[-1]] = _parse_scalar(value)
    return out


def _parse_scalar(value: str) -> Any:
    lowered = value.strip().lower()
    if lowered in ("true", "false"):
        return lowered == "true"
    if lowered in ("null", "none", ""):
        return None
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        pass
    return value


def _deep_copy(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _deep_copy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_deep_copy(v) for v in value]
    return value


def validate(raw: dict[str, Any], schema: Any = None) -> Any:
    """Maps the raw dict onto a dataclass tree, or wraps it in Node."""
    if schema is None:
        return Node(raw)
    return _build(raw, schema)


def _build(raw: Any, schema: Any) -> Any:
    if schema in (str, int, float, bool):
        if not isinstance(raw, schema):
            raise ConfigError(f"expected {schema.__name__}, got {raw!r}")
        return raw
    if schema is Any:
        return raw
    origin = getattr(schema, "__origin__", None)
    if origin in (list, tuple):
        item_type = schema.__args__[0] if schema.__args__ else Any
        if not isinstance(raw, (list, tuple)):
            raise ConfigError(f"expected a list, got {raw!r}")
        return type(origin)([_build(item, item_type) for item in raw]) if origin is list \
            else tuple([_build(item, item_type) for item in raw])
    if origin is dict:
        if not isinstance(raw, dict):
            raise ConfigError(f"expected a dict, got {raw!r}")
        value_type = schema.__args__[1] if len(schema.__args__) > 1 else Any
        return {k: _build(v, value_type) for k, v in raw.items()}
    if origin is type(None):
        return raw
    if is_dataclass(schema):
        if not isinstance(raw, dict):
            raise ConfigError(f"expected a mapping for {schema.__name__}, got {raw!r}")
        kwargs: dict[str, Any] = {}
        for field in fields(schema):
            if field.name in raw:
                kwargs[field.name] = _build(raw[field.name], field.type)
            elif field.default is not MISSING or field.default_factory is not MISSING:
                continue
            else:
                raise ConfigError(f"missing config key {field.name!r} for {schema.__name__}")
        return schema(**kwargs)
    if isinstance(schema, type) and issubclass(schema, Node):
        return schema(raw)
    # unknown annotation: pass through
    return raw


class Node:
    """Attribute/subscript access over a nested config tree."""

    __slots__ = ("_data",)

    def __init__(self, data: Any) -> None:
        object.__setattr__(self, "_data", data)

    def __getattr__(self, name: str) -> Any:
        data = object.__getattribute__(self, "_data")
        if isinstance(data, dict) and name in data:
            value = data[name]
            return Node(value) if isinstance(value, dict) else value
        raise AttributeError(name)

    def __setattr__(self, name: str, value: Any) -> None:  # pragma: no cover
        raise AttributeError("config is read-only")

    def __getitem__(self, key: Any) -> Any:
        data = object.__getattribute__(self, "_data")
        value = data[key]
        return Node(value) if isinstance(value, dict) else value

    def __contains__(self, key: Any) -> bool:
        return key in object.__getattribute__(self, "_data")

    def get(self, key: str, default: Any = None) -> Any:
        data = object.__getattribute__(self, "_data")
        value = data.get(key, default)
        return Node(value) if isinstance(value, dict) else value

    def __repr__(self) -> str:  # pragma: no cover
        return f"Node({object.__getattribute__(self, '_data')!r})"
