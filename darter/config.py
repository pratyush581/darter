"""Env-based config, dead easy: one loader, three formats (YAML/TOML/JSON).

    from darter.config import load_config, apply_env_overrides, validate

    raw = load_config("settings.yaml")           # or .toml or .json
    raw = apply_env_overrides(raw, "DARTER")     # DARTER_DB__URL=... wins
    cfg = validate(raw, AppConfig)               # your dataclass tree
    print(cfg.db.url)

Without a dataclass, `validate(raw)` wraps the tree in `Node` so `cfg.db.url`
works with attribute access anyway.

Env-wise config (through ``App``; see ``load_env_config``): the environment
name comes from ``App(env="prod")``, else ``DARTER_ENV``, else ``APP_ENV``
(first non-empty wins, lower-cased). With an env selected, the env file is
required and an optional base file is layered under it (deep merge, env
wins, lists/scalars replace wholesale), then ``DARTER_*`` variables override
everything. Conventions, first match wins:

    App(env="prod")                      # ./config.prod.toml over ./config.toml
                                         # (.toml, then .json, .yaml, .yml)
    App(config="config/{env}.toml")      # config/prod.toml over config/config.toml
    App(config="config.{env}.toml")      # config.prod.toml over config.toml
    App(config="settings.toml", env="prod")  # settings.prod.toml over settings.toml

A missing env file raises ``ConfigError`` listing every path tried (the
base file alone is never enough once an env is selected — a typo'd env must
not silently run on base settings). ``app.env`` is the selected env (or
``None``), and ``app.config.env`` mirrors it. With no env selected anywhere
and no ``{env}`` placeholder, ``App(config=...)`` behaves exactly as before.
"""

from __future__ import annotations

import json
import os
import re
import types
from dataclasses import MISSING, fields, is_dataclass
from typing import Any, Union, get_args, get_origin, get_type_hints

__all__ = [
    "ConfigError",
    "Node",
    "apply_env_overrides",
    "deep_merge",
    "load_config",
    "load_env_config",
    "resolve_env",
    "validate",
]

# Env names become part of a file path, so keep them path-safe: no slashes,
# no dots, no traversal. "prod", "dev", "staging-eu", "qa_2" are all fine.
_ENV_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")

# Auto-select search order when only an env is given (App(env="prod")).
_ENV_EXTENSIONS = (".toml", ".json", ".yaml", ".yml")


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
        try:
            import tomllib  # stdlib, 3.11+
        except ImportError:  # Python 3.10: needs the tomli backport
            try:
                import tomli as tomllib  # type: ignore[import-not-found,no-redef]
            except ImportError as exc:  # pragma: no cover
                raise ConfigError(
                    "TOML config on Python 3.10 needs tomli installed"
                ) from exc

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


def resolve_env(env: str | None = None) -> str | None:
    """The selected environment name, or ``None`` when none is selected.

    Precedence: the explicit ``env`` argument, then ``DARTER_ENV``, then
    ``APP_ENV``. Empty/whitespace values are treated as unset and fall
    through. The name is stripped and lower-cased (``" Prod "`` -> ``"prod"``)
    and must be path-safe, since it becomes part of a config file path.
    """
    for candidate in (env, os.environ.get("DARTER_ENV"), os.environ.get("APP_ENV")):
        if candidate is None:
            continue
        if not isinstance(candidate, str):
            raise TypeError(f"env must be a string, got {type(candidate).__name__}")
        normalized = candidate.strip().lower()
        if not normalized:
            continue
        if not _ENV_NAME.fullmatch(normalized):
            raise ConfigError(
                f"invalid env name {candidate!r}: use letters, digits, '-' or '_' "
                "(the env name becomes part of a config file path)")
        return normalized
    return None


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """``override`` layered over ``base``: nested dicts merge recursively
    (override wins per key, base-only keys survive); every non-dict value —
    lists included — replaces wholesale, never concatenates. Neither input
    is mutated."""
    out = _deep_copy(base)
    for key, value in override.items():
        existing = out.get(key)
        if isinstance(existing, dict) and isinstance(value, dict):
            out[key] = deep_merge(existing, value)
        else:
            out[key] = _deep_copy(value)
    return out


def load_env_config(config: str | None, env: str | None) -> dict[str, Any]:
    """Load the layered base + env config files for a selected env.

    ``config`` is the path/pattern from ``App(config=...)`` (or ``None`` for
    auto-select in the current directory) and ``env`` the already-resolved
    env name from :func:`resolve_env`. Returns the merged raw dict; callers
    apply ``DARTER_*`` overrides on top. The env file must exist — a missing
    one raises ``ConfigError`` listing every path tried — while the base
    file is optional. See the module docstring for the path conventions.
    """
    if env is None:
        # Only reachable via a "{env}" placeholder with no env selected.
        raise ConfigError(
            f"config path {config!r} contains an '{{env}}' placeholder but no "
            "env is selected: pass App(env='prod') or set DARTER_ENV / APP_ENV")
    env_paths, base_paths = _env_candidates(config, env)
    env_path = next((p for p in env_paths if os.path.isfile(p)), None)
    if env_path is None:
        tried = [f"{p} (env file, required)" for p in env_paths]
        tried += [f"{p} (base file, optional)" for p in base_paths]
        raise ConfigError(
            f"config file for env {env!r} not found; tried: "
            + ", ".join(tried)
            + ". Create the env file, or select another env via "
            "App(env=...), DARTER_ENV or APP_ENV.")
    base_path = next(
        (p for p in base_paths if p != env_path and os.path.isfile(p)), None)
    raw: dict[str, Any] = {}
    if base_path is not None:
        raw = _load_mapping(base_path)
    return deep_merge(raw, _load_mapping(env_path))


def _env_candidates(config: str | None, env: str) -> tuple[list[str], list[str]]:
    """(env file candidates, base file candidates) for a config argument."""
    if config is None:
        # App(env="prod") / DARTER_ENV / APP_ENV with no path: convention
        # files in the current directory, first existing extension wins.
        return ([f"config.{env}{ext}" for ext in _ENV_EXTENSIONS],
                [f"config{ext}" for ext in _ENV_EXTENSIONS])
    if "{env}" in config:
        env_path = config.replace("{env}", env)
        base_path = _placeholder_base(config)
        return [env_path], [base_path] if base_path and base_path != env_path else []
    stem, ext = os.path.splitext(config)
    if stem.endswith(f".{env}"):
        # Already the env file (config="config.prod.toml", env="prod"):
        # the base is the same name without the env segment.
        return [config], [stem[: -(len(env) + 1)] + ext]
    # Plain path + env: the given file is the base, "<stem>.<env><ext>"
    # next to it is the env overlay (settings.toml -> settings.prod.toml).
    return [f"{stem}.{env}{ext}"], [config]


def _placeholder_base(pattern: str) -> str | None:
    """Base-file sibling of an ``{env}`` pattern, or ``None`` if there is no
    sensible one. ``config.{env}.toml`` -> ``config.toml``;
    ``config/{env}.toml`` -> ``config/config.toml`` (a bare ``{env}`` stem
    pairs with a ``config`` base); ``config/{env}/settings.toml`` ->
    ``config/settings.toml``."""
    directory, filename = os.path.split(pattern)
    stem, ext = os.path.splitext(filename)
    if stem == "{env}":
        stem = "config"
    elif stem.endswith(".{env}"):
        stem = stem[: -len(".{env}")]
    elif stem.startswith("{env}."):
        stem = stem[len("{env}."):]
    elif "{env}" in stem:
        stem = stem.replace("{env}", "").strip(".-_") or "config"
    if "{env}" in directory:
        directory = (directory.replace("{env}/", "").replace("/{env}", "")
                     .replace("{env}", ""))
    base = os.path.join(directory, stem + ext) if directory else stem + ext
    return base if "{env}" not in base else None


def _load_mapping(path: str) -> dict[str, Any]:
    """A layered config file must hold a mapping at the top level; an empty
    file (e.g. empty YAML) counts as an empty mapping."""
    data = load_config(path)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(
            f"config file {path!r} must contain a mapping at the top level, "
            f"got {type(data).__name__}")
    return data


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
    if schema is Any:
        return raw
    if schema in (str, int, float, bool):
        # bool is a subclass of int: reject it for int/float fields, and
        # accept a plain int where a float is declared.
        if schema is float and isinstance(raw, int) and not isinstance(raw, bool):
            return float(raw)
        if not isinstance(raw, schema) or (schema is int and isinstance(raw, bool)):
            raise ConfigError(f"expected {schema.__name__}, got {raw!r}")
        return raw
    if schema is type(None):
        if raw is not None:
            raise ConfigError(f"expected None, got {raw!r}")
        return raw
    origin = get_origin(schema)
    args = get_args(schema)
    if origin is Union or isinstance(schema, types.UnionType):
        # Optional[X] and friends: first arm that validates wins.
        errors: list[str] = []
        for arm in args:
            try:
                return _build(raw, arm)
            except ConfigError as exc:
                errors.append(str(exc))
        raise ConfigError(f"value {raw!r} matches no arm of {schema!r}: {errors}")
    if origin in (list, tuple, set, frozenset):
        item_type = args[0] if args else Any
        if not isinstance(raw, (list, tuple)):
            raise ConfigError(f"expected a list, got {raw!r}")
        items = [_build(item, item_type) for item in raw]
        return origin(items)
    if origin is dict:
        if not isinstance(raw, dict):
            raise ConfigError(f"expected a dict, got {raw!r}")
        key_type = args[0] if args else Any
        value_type = args[1] if len(args) > 1 else Any
        return {_build(k, key_type): _build(v, value_type) for k, v in raw.items()}
    if isinstance(schema, type) and is_dataclass(schema):
        if not isinstance(raw, dict):
            raise ConfigError(f"expected a mapping for {schema.__name__}, got {raw!r}")
        # Resolve string annotations (future-annotations in user code);
        # fall back to the raw field.type when a name is not resolvable.
        try:
            hints = get_type_hints(schema)
        except Exception:  # noqa: BLE001 - unresolvable user annotation
            hints = {}
        kwargs: dict[str, Any] = {}
        for field in fields(schema):
            if field.name in raw:
                kwargs[field.name] = _build(
                    raw[field.name], hints.get(field.name, field.type))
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
