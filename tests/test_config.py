from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Optional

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
    admin: Optional[str] = None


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
