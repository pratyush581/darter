# Config & environments

Configuration is the settings your app reads at startup: database URLs, feature flags, ports.
Darter loads them from a file or dict, lets environment variables override them, and hands them to you as `app.config`.

!!! tip "What this means"
    One settings file for defaults, environment variables for deployment differences — the standard twelve-factor pattern, without writing a loader yourself. `DARTER_DB__URL=...` in the environment beats the file, every time.

## How do I…? (the short answers)

| Question | Answer |
|---|---|
| Different settings for dev vs prod? | One file per environment: `App(env="prod", config="config/{env}.toml")`, or select with `DARTER_ENV=prod` — [env-wise files](#environment-wise-config-files) |
| Keep secrets out of the repo? | Never in the file. Set them as `DARTER_DB__URL=...` environment variables; they override the file |
| Read a setting in a handler? | `app.config.db.url` (closure over `app`), or `request.app.config.db.url` |
| Catch a typo'd / missing setting at startup, not at 3 a.m.? | Pass `config_schema=YourDataclassTree`; invalid config raises `ConfigError` before serving |
| Override just one nested key in deployment? | `DARTER_DB__POOL=20` — overrides deep-merge, the rest of `[db]` survives |

**Precedence, highest wins:** `DARTER_*` environment overrides → the
selected environment's config file → dataclass defaults (typed schema
only). Environment *selection*: explicit `env=` argument → `DARTER_ENV`
variable.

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

## Environment-wise config files

> **Phase 4.** `env=` / `{env}` placeholder / `DARTER_ENV` selection is
> the final Phase-4 API. Snippets using it are syntax-checked and marked
> Phase 4; file loading, env overrides and typed validation below run on
> the current build.

One file per environment, selected at startup. The `{env}` placeholder in
the config path is replaced with the selected environment name:

```python
# config/dev.toml, config/staging.toml, config/prod.toml
app = darter.App(env="prod", config="config/{env}.toml")
# loads config/prod.toml
```

```bash
DARTER_ENV=prod python app.py        # select via the environment instead
DARTER_ENV=prod DARTER_DB__URL=postgres://prod/db python app.py
```

```toml
# config/dev.toml
log_level = "debug"
[db]
url = "sqlite:///dev.db"
pool = 1
```

```toml
# config/prod.toml
log_level = "info"
access_log = 0.1
[db]
url = "postgres://db.internal/app"
pool = 20
```

How selection and merging work:

- **Selection precedence:** the explicit `env=` argument wins; otherwise
  the `DARTER_ENV` environment variable. If the path contains `{env}` and
  neither is set, startup fails with `ConfigError` — guessing "dev" in
  production is how incidents happen.
- **Deep merge:** layers combine key by key, not section by section. If
  `prod.toml` sets `[db] pool = 20` and the deployment sets
  `DARTER_DB__URL=postgres://prod/db`, the result has *both* — the override
  replaces the one leaf it names and leaves its siblings untouched.
  Scalars and lists replace wholesale; nested tables/dicts merge.
- Per-environment files hold *shape* (log format/level, pool sizes,
  feature flags); secrets and deployment-specific values still come from
  `DARTER_*` overrides — never commit secrets to TOML.
- A missing file for the selected environment fails fast at startup
  (`ConfigError`), for the same reason: no silent fallback.
- Typical split: `dev.toml` → `log_level = "debug"`, pretty logs;
  `prod.toml` → `log_level = "info"`, JSON logs, sampled `access_log`.
  See [Logging](logging.md#environment-config-summary).

```mermaid
flowchart LR
    A["env= argument"] -->|wins| S{selected env}
    B[DARTER_ENV variable] --> S
    S --> F["config/{env}.toml<br/>shape: levels, pools, flags"]
    F --> M[deep merge]
    E["DARTER_* overrides<br/>secrets, deployment values"] --> M
    M --> C[app.config]
```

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
| `App(env="prod", config="config/{env}.toml")` | Env-wise file (Phase 4); `DARTER_ENV` selects when `env=` is omitted; `env=` wins over `DARTER_ENV` |

The underlying functions are also exported for direct use: `darter.load_config(path)`, `darter.apply_env_overrides(raw, prefix="DARTER")`, `darter.validate(raw, schema=None)`, and `darter.ConfigError`. The `prefix` parameter only applies to direct `apply_env_overrides` calls; `App` always uses `DARTER`.

Three config keys are read by the framework itself: `log_level`, `access_log`, and `debug`.

## Advanced / internals

- TOML uses the standard library on Python ≥3.11 (`tomli` on 3.10). YAML requires the extra: `uv add 'darter[yaml]'`; without PyYAML a `.yaml` config raises `ConfigError`. An unknown extension also raises `ConfigError`.
- `log_level` precedence has a quirk: the `DARTER_LOG_LEVEL` environment variable beats the `App(log_level=...)` argument, but a `log_level` key in config is applied afterwards — only when the argument is `None` — and overwrites the env value. Pick one place to set it.
- `DARTER_ACCESS_LOG` is read separately for the access log and also lands in config as `access_log`.

## Common mistakes

- **Reading `app.config.db` when no config was passed.** `app.config` is `None`, so this raises `AttributeError`. Pass a config (even `{}`) if you read from it.
- **Expecting YAML with zero dependencies.** JSON and TOML are stdlib-only; YAML needs `darter[yaml]`.
- **Expecting coercion.** A quoted `"5"` in TOML/JSON will not become an `int` for a typed field. Fix the file, or set it via the environment where scalars are parsed.
- **An empty YAML file** loads as `None` and then breaks override/validation — there is no guard. Put at least `{}` in it.
- **Committing secrets to the prod config file.** Files hold shape; secrets come from `DARTER_*` env overrides.
- **Single underscore for nesting.** `DARTER_DB_URL` sets a flat `db_url` key; nesting needs `DARTER_DB__URL`.
