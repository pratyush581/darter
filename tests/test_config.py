import json
from dataclasses import dataclass, field

import pytest

import darter
import darter.config as dcfg


def test_load_json(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"db": {"url": "postgres://x", "pool": 5}}))
    cfg = dcfg.validate(dcfg.load_config(str(path)))
    assert cfg.db.url == "postgres://x"
    assert cfg.db.pool == 5


def test_load_toml(tmp_path):
    path = tmp_path / "settings.toml"
    path.write_text('title = "app"\n[db]\nurl = "sqlite://"\npool = 3\n')
    cfg = dcfg.validate(dcfg.load_config(str(path)))
    assert cfg.db.url == "sqlite://" and cfg.db.pool == 3


def test_load_yaml(tmp_path):
    try:
        import yaml  # noqa: F401
    except ImportError:
        # the optional 'yaml' extra is not installed; the loader must say so
        try:
            dcfg.load_config(str(tmp_path / "settings.yaml"))
        except dcfg.ConfigError:
            return
        raise AssertionError("expected ConfigError without pyyaml")
    path = tmp_path / "settings.yaml"
    path.write_text("db:\n  url: yaml://ok\n  pool: 7\n")
    cfg = dcfg.validate(dcfg.load_config(str(path)))
    assert cfg.db.url == "yaml://ok" and cfg.db.pool == 7


def test_env_overrides(monkeypatch):
    raw = {"db": {"url": "postgres://x", "pool": 5}, "debug": False}
    monkeypatch.setenv("DARTER_DB__URL", "postgres://override")
    monkeypatch.setenv("DARTER_DB__REPLICA", "yes")
    monkeypatch.setenv("DARTER_DEBUG", "true")
    overridden = dcfg.apply_env_overrides(raw)
    assert overridden["db"]["url"] == "postgres://override"
    assert overridden["db"]["replica"] == "yes"
    assert overridden["debug"] is True
    assert raw["db"]["url"] == "postgres://x"  # original untouched


@dataclass
class DbConfig:
    url: str
    pool: int = 1


@dataclass
class AppConfig:
    db: DbConfig
    features: list[str] = field(default_factory=list)
    admin: str | None = None


def test_typed_validation():
    raw = {"db": {"url": "postgres://typed", "pool": 9}, "features": ["sse", "ws"]}
    cfg = dcfg.validate(raw, AppConfig)
    assert cfg.db.url == "postgres://typed"
    assert cfg.db.pool == 9
    assert cfg.features == ["sse", "ws"]
    assert cfg.admin is None


def test_typed_validation_missing_required():
    try:
        dcfg.validate({"features": []}, AppConfig)
    except dcfg.ConfigError as exc:
        assert "db" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected ConfigError")


# -- env-wise config ---------------------------------------------------------
# Convention: env = App(env=...) > DARTER_ENV > APP_ENV. With an env
# selected, the env file is required and deep-merged over the optional base
# file; DARTER_* variables override both. app.env exposes the selection.


@pytest.fixture
def clean_env(monkeypatch):
    monkeypatch.delenv("DARTER_ENV", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    return monkeypatch


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_env_placeholder_in_directory(tmp_path, clean_env):
    _write(tmp_path / "config" / "config.toml",
           'title = "base"\n[db]\nurl = "base://"\npool = 5\n')
    _write(tmp_path / "config" / "prod.toml", '[db]\nurl = "prod://"\n')
    app = darter.App(config=str(tmp_path / "config" / "{env}.toml"), env="prod")
    assert app.env == "prod"
    assert app.config.env == "prod"
    assert app.config.title == "base"       # base-only key survives
    assert app.config.db.url == "prod://"   # env file wins
    assert app.config.db.pool == 5          # nested deep merge, not replace


def test_env_placeholder_in_filename(tmp_path, clean_env):
    _write(tmp_path / "config.toml", 'title = "base"\n[db]\npool = 5\n')
    _write(tmp_path / "config.dev.toml", 'title = "dev"\n')
    app = darter.App(config=str(tmp_path / "config.{env}.toml"), env="dev")
    assert app.env == "dev"
    assert app.config.title == "dev"
    assert app.config.db.pool == 5


def test_env_arg_auto_selects_cwd_files(tmp_path, clean_env, monkeypatch):
    _write(tmp_path / "config.toml", 'title = "base"\n[db]\npool = 5\n')
    _write(tmp_path / "config.prod.toml", 'title = "prod"\n')
    monkeypatch.chdir(tmp_path)
    app = darter.App(env="prod")
    assert app.env == "prod"
    assert app.config.title == "prod"
    assert app.config.db.pool == 5


def test_darter_env_and_app_env_auto_select(tmp_path, clean_env, monkeypatch):
    _write(tmp_path / "config.prod.toml", 'title = "prod"\n')
    _write(tmp_path / "config.dev.toml", 'title = "dev"\n')
    monkeypatch.chdir(tmp_path)
    clean_env.setenv("APP_ENV", "dev")
    assert darter.App().config.title == "dev"
    clean_env.setenv("DARTER_ENV", "prod")  # DARTER_ENV beats APP_ENV
    app = darter.App()
    assert app.env == "prod" and app.config.title == "prod"
    app = darter.App(env="dev")             # the argument beats both
    assert app.env == "dev" and app.config.title == "dev"
    assert app.config.env == "dev"          # tree agrees with app.env


def test_empty_env_vars_fall_through(tmp_path, clean_env, monkeypatch):
    _write(tmp_path / "config.dev.toml", 'title = "dev"\n')
    monkeypatch.chdir(tmp_path)
    clean_env.setenv("DARTER_ENV", "  ")
    clean_env.setenv("APP_ENV", "Dev")      # normalized to lower case
    app = darter.App()
    assert app.env == "dev" and app.config.title == "dev"


def test_plain_path_with_env_derives_sibling(tmp_path, clean_env):
    _write(tmp_path / "settings.toml", 'title = "base"\n[db]\npool = 5\n')
    _write(tmp_path / "settings.prod.toml", 'title = "prod"\n')
    app = darter.App(config=str(tmp_path / "settings.toml"), env="prod")
    assert app.config.title == "prod" and app.config.db.pool == 5
    # Naming the env file directly pairs with the same base.
    app = darter.App(config=str(tmp_path / "settings.prod.toml"), env="prod")
    assert app.config.title == "prod" and app.config.db.pool == 5


def test_env_file_without_base_loads_alone(tmp_path, clean_env, monkeypatch):
    _write(tmp_path / "config.prod.json", json.dumps({"title": "prod"}))
    monkeypatch.chdir(tmp_path)
    app = darter.App(env="prod")  # .json found when no .toml exists
    assert app.config.title == "prod"


def test_deep_merge_rules():
    base = {"db": {"url": "base://", "pool": 5}, "tags": ["a"], "x": {"y": 1}}
    merged = dcfg.deep_merge(base, {"db": {"url": "prod://"}, "tags": ["b"],
                                    "x": "flat", "new": True})
    assert merged == {"db": {"url": "prod://", "pool": 5}, "tags": ["b"],
                      "x": "flat", "new": True}  # lists replace, never concat
    assert base["db"]["url"] == "base://"        # inputs untouched
    assert base["tags"] == ["a"]


def test_env_var_override_wins_over_env_and_base_files(tmp_path, clean_env,
                                                       monkeypatch):
    _write(tmp_path / "config.toml", '[db]\nurl = "base://"\n')
    _write(tmp_path / "config.prod.toml", '[db]\nurl = "prod://"\n')
    monkeypatch.chdir(tmp_path)
    clean_env.setenv("DARTER_DB__URL", "override://")
    app = darter.App(env="prod")
    assert app.config.db.url == "override://"


def test_missing_env_file_lists_tried_paths(tmp_path, clean_env, monkeypatch):
    _write(tmp_path / "config.toml", 'title = "base"\n')  # base alone: not enough
    monkeypatch.chdir(tmp_path)
    with pytest.raises(dcfg.ConfigError) as excinfo:
        darter.App(env="prod")
    message = str(excinfo.value)
    assert "config.prod.toml" in message
    assert "config.prod.json" in message
    assert "config.toml" in message  # base candidate listed too


def test_missing_placeholder_env_file_lists_tried_paths(tmp_path, clean_env):
    _write(tmp_path / "config" / "config.toml", 'title = "base"\n')
    with pytest.raises(dcfg.ConfigError) as excinfo:
        darter.App(config=str(tmp_path / "config" / "{env}.toml"), env="prod")
    message = str(excinfo.value)
    assert str(tmp_path / "config" / "prod.toml") in message
    assert str(tmp_path / "config" / "config.toml") in message


def test_placeholder_without_env_selected_is_clear_error(tmp_path, clean_env):
    with pytest.raises(dcfg.ConfigError) as excinfo:
        darter.App(config=str(tmp_path / "config" / "{env}.toml"))
    message = str(excinfo.value)
    assert "{env}" in message and "DARTER_ENV" in message and "APP_ENV" in message


def test_invalid_env_name_rejected(clean_env):
    with pytest.raises(dcfg.ConfigError):
        darter.App(env="../prod")  # env names become file paths: no traversal
    clean_env.setenv("DARTER_ENV", "prod/dev")
    with pytest.raises(dcfg.ConfigError):
        darter.App()


def test_no_env_selected_keeps_old_behaviour(tmp_path, clean_env, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write(tmp_path / "config.toml", 'title = "base"\n')
    app = darter.App()  # no env anywhere: nothing auto-loads, as before
    assert app.env is None and app.config is None
    app = darter.App(config={"db": {"url": "sqlite://"}})
    assert app.env is None and app.config.db.url == "sqlite://"
    app = darter.App(config=str(tmp_path / "config.toml"))
    assert app.env is None and app.config.title == "base"


def test_env_key_in_config_labels_app_env(tmp_path, clean_env):
    # No env selected: an "env" key labels app.env but loads no env file.
    app = darter.App(config={"env": "Staging", "title": "x"})
    assert app.env == "staging" and app.config.env == "staging"


def test_dict_config_with_env_never_searches_files(tmp_path, clean_env,
                                                   monkeypatch):
    monkeypatch.chdir(tmp_path)  # empty dir: a file search would fail loudly
    app = darter.App(config={"title": "x"}, env="prod")
    assert app.env == "prod"
    assert app.config.title == "x" and app.config.env == "prod"


def test_env_config_with_typed_schema(tmp_path, clean_env, monkeypatch):
    _write(tmp_path / "config.toml", '[db]\nurl = "base://"\npool = 5\n')
    _write(tmp_path / "config.prod.toml", '[db]\nurl = "prod://"\n')
    monkeypatch.chdir(tmp_path)
    app = darter.App(env="prod", config_schema=AppConfig)
    assert app.env == "prod"
    assert app.config.db.url == "prod://" and app.config.db.pool == 5


def test_resolve_env_precedence(clean_env):
    assert dcfg.resolve_env() is None
    clean_env.setenv("APP_ENV", "dev")
    assert dcfg.resolve_env() == "dev"
    clean_env.setenv("DARTER_ENV", "prod")
    assert dcfg.resolve_env() == "prod"
    assert dcfg.resolve_env("qa") == "qa"
