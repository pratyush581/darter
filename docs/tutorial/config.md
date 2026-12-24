# Configuration

Configuration is the settings your app reads at startup: database URLs, feature flags, ports.
Darter loads them from a file or dict, lets environment variables override them, and hands them to you as `app.config`.

!!! tip "What this means"
    One settings file for defaults, environment variables for deployment differences — the standard twelve-factor pattern, without writing a loader yourself. `DARTER_DB__URL=...` in the environment beats the file, every time.

## Basic example

```python
import darter

app = darter.App(config={"db": {"url": "sqlite:///dev.db"}})
print(app.config.db.url)      # attribute access into nested dicts
```

Or from a file — JSON, TOML, or YAML, chosen by extension:

```python
app = darter.App(config="settings.toml")
```

Without a schema, `app.config` is a read-only `Node`: `cfg.db.url`, `cfg["db"]`, `cfg.get("db")` and `"db" in cfg` all work; nested dicts wrap in `Node`, lists and scalars come back raw. A missing attribute raises `AttributeError`.

## Environment overrides

Any `DARTER_`-prefixed variable overrides the loaded config. Double underscores nest:

```bash
DARTER_DB__URL=postgres://prod/db python app.py
# app.config.db.url == "postgres://prod/db", whatever the file said
```

Keys are lower-cased and intermediate dicts are created as needed. Values are parsed: `true`/`false` become booleans, `null`/`none`/empty become `None`, then int, then float, else the raw string (`"yes"` stays `"yes"`).

## Typed config with a schema

Pass a dataclass tree as `config_schema` and Darter validates the config into real objects at startup:

```python
from dataclasses import dataclass, field
@dataclass
class DbConfig:
    url: str
    pool: int = 1
@dataclass
class AppConfig:
    db: DbConfig
    features: list[str] = field(default_factory=list)

app = darter.App(config="settings.toml", config_schema=AppConfig)
# DARTER_DB__URL=postgres://override wins over the file
print(app.config.db.url)
```

| Schema feature | Behaviour |
|---|---|
| Field types | `str/int/float/bool/None`, `Optional[X]`, `list[X]`/`tuple`/`set`, `dict[K, V]`, nested dataclasses, `Any` |
| Missing required field | `darter.ConfigError` at startup |
| Wrong scalar type | `ConfigError` (a `bool` is rejected for `int`; an `int` is accepted for `float`) |
| Defaults / `default_factory` | Honoured |
| Extra keys in the file | Silently ignored |
| Type coercion | **None** — `"5"` for an `int` field fails |

Environment values usually pass typed fields because overrides pre-parse scalars before validation.

## Options reference

| Argument | Meaning |
|---|---|
| `App(config="settings.yaml")` | Load from file (`.json`, `.toml`, `.yaml`, `.yml`) |
| `App(config={...})` | Use this dict; env overrides still apply |
| `App(config=..., config_schema=AppConfig)` | Validate into dataclasses |
| `App()` (no config) | `app.config` is `None` |

The underlying functions are also exported for direct use: `darter.load_config(path)`, `darter.apply_env_overrides(raw, prefix="DARTER")`, `darter.validate(raw, schema=None)`, and `darter.ConfigError`. The `prefix` parameter only applies to direct `apply_env_overrides` calls; `App` always uses `DARTER`.

Three config keys are read by the framework itself: `log_level`, `access_log`, and `debug`.

## Advanced / internals

- TOML uses the standard library on Python ≥3.11 (`tomli` on 3.10). YAML requires the extra: `pip install darter[yaml]`; without PyYAML a `.yaml` config raises `ConfigError`. An unknown extension also raises `ConfigError`.
- `log_level` precedence has a quirk: the `DARTER_LOG_LEVEL` environment variable beats the `App(log_level=...)` argument, but a `log_level` key in config is applied afterwards — only when the argument is `None` — and overwrites the env value. Pick one place to set it.
- `DARTER_ACCESS_LOG` is read separately for the access log and also lands in config as `access_log`.

## Common mistakes

- **Reading `app.config.db` when no config was passed.** `app.config` is `None`, so this raises `AttributeError`. Pass a config (even `{}`) if you read from it.
- **Expecting YAML with zero dependencies.** JSON and TOML are stdlib-only; YAML needs `darter[yaml]`.
- **Expecting coercion.** A quoted `"5"` in TOML/JSON will not become an `int` for a typed field. Fix the file, or set it via the environment where scalars are parsed.
- **An empty YAML file** loads as `None` and then breaks override/validation — there is no guard. Put at least `{}` in it.
- **Single underscore for nesting.** `DARTER_DB_URL` sets a flat `db_url` key; nesting needs `DARTER_DB__URL`.
