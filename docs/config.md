# Config

One loader for YAML, TOML and JSON, environment overrides with nested keys,
and typed validation against a dataclass tree.

```python
from dataclasses import dataclass, field
from typing import Optional

from darter.config import apply_env_overrides, load_config, validate

@dataclass
class DbConfig:
    url: str
    pool: int = 5

@dataclass
class AppConfig:
    db: DbConfig
    features: list[str] = field(default_factory=list)
    admin: Optional[str] = None
    debug: bool = False
```

## Load, override, validate

```python
raw = load_config("settings.yaml")           # .yaml / .yml / .toml / .json
raw = apply_env_overrides(raw, "DARTER")    # DARTER_DB__URL=... wins
cfg = validate(raw, AppConfig)
print(cfg.db.url)
```

`App(config="settings.yaml", config_schema=AppConfig)` does the same and
stores the validated object on `app.config`. Without `config_schema`, when no
dataclass is supplied, `validate(raw)` wraps the tree in a `Node` so attribute
and mapping access work read-only:

```python
cfg = validate(load_config("settings.toml"))
print(cfg.db.url)
print(cfg["db"]["pool"])
```

## Environment overrides

Variables beginning with the prefix (`DARTER_` by default) override nested
keys. `__` separates levels:

```bash
export DARTER_DB__URL=postgres://localhost/app
export DARTER_DB__POOL=20
export DARTER_DEBUG=true
```

Scalar values are parsed: `true`/`false` become booleans, `null`/`none`/empty
become `None`, integer and float strings become numbers, everything else
stays a string. The original input mapping is not mutated.

## Typed validation

`validate(raw, Schema)` supports:

- `str`, `int`, `float`, `bool`, and `Any`,
- `list[T]`, `tuple[T, ...]` and fixed tuples `tuple[A, B, ...]`,
- `dict[K, V]`,
- `Optional[T]` and `Union[...]` (it tries each candidate),
- nested dataclasses (missing required keys raise `ConfigError`),
- `Node` subclasses (the raw mapping is passed through `Node`).

Postponed annotations (`from __future__ import annotations`) are resolved
with `typing.get_type_hints`.

## Formats

| extension | loader |
|---|---|
| `.json` | standard library `json` |
| `.toml` | `tomllib` (Python 3.11+) or `tomli` on Python 3.10 |
| `.yaml`, `.yml` | PyYAML from the optional `yaml` extra (`pip install darter[yaml]`) |

An unsupported extension or a missing optional YAML dependency raises
`ConfigError`.

When `App` loads a config that has a `log_level` attribute and no explicit
`log_level` argument was passed, the app logger uses that level.
