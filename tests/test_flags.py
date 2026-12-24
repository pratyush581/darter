"""Flags: targeting, rollout, env, reload, kill switch, guard."""

from __future__ import annotations

import json
import threading

import pytest

import darter
from darter.flags import Flags
from darter.http import Headers, Request
from darter.tenancy import tenant_context
from darter.testing import TestClient


def test_basic_definitions_and_unknown():
    flags = Flags({"on": True, "off": False, "half": 50}, environ={})
    assert flags.is_enabled("on")
    assert not flags.is_enabled("off")
    assert not flags.is_enabled("missing")  # unknown = off
    assert flags.metrics()["unknown_evals"] == 1
    assert flags.names() == ["half", "off", "on"]


def test_targeting_deny_beats_allow_beats_rollout():
    flags = Flags({
        "f": {"rollout": 0, "tenants": ["acme"], "users": ["u1"],
              "deny_tenants": ["globex"], "deny_users": ["u2"]},
        "g": {"enabled": False, "tenants": ["acme"]},
    }, environ={})
    assert flags.is_enabled("f", tenant="acme")       # allowlist, 0% rollout
    assert flags.is_enabled("f", user="u1")
    assert not flags.is_enabled("f", tenant="globex", user="u1")  # deny wins
    assert not flags.is_enabled("f", tenant="acme", user="u2")
    assert not flags.is_enabled("f", tenant="other")
    assert flags.is_enabled("g", tenant="acme")       # allowlist beats enabled=False
    assert not flags.is_enabled("g", tenant="other")


def test_rollout_deterministic_monotonic_and_needs_subject():
    subjects = [f"user-{i}" for i in range(400)]
    at = {}
    for percent in (0, 10, 50, 90, 100):
        flags = Flags({"f": {"rollout": percent}}, environ={})
        at[percent] = {s for s in subjects if flags.is_enabled("f", user=s)}
    assert at[0] == set() and at[100] == set(subjects)
    assert at[10] <= at[50] <= at[90]  # raising % only adds subjects
    assert 0.35 < len(at[50]) / len(subjects) < 0.65
    # Same answer across instances/workers (pure hash of flag+subject).
    again = Flags({"f": {"rollout": 50}}, environ={})
    assert {s for s in subjects if again.is_enabled("f", user=s)} == at[50]
    # Partial rollout with nobody to bucket is off.
    assert not again.is_enabled("f")


def test_tenant_defaults_to_contextvar():
    flags = Flags({"f": {"rollout": 0, "tenants": ["acme"]}}, environ={})
    with tenant_context("acme"):
        assert flags.is_enabled("f")
    assert not flags.is_enabled("f")


def test_env_overrides_win():
    environ = {"DARTER_FLAG_A": "off", "DARTER_FLAG_B": "on",
               "DARTER_FLAG_C": "0%", "DARTER_FLAG_D": "kill",
               "DARTER_FLAG_E": '{"rollout": 0, "users": ["u1"]}',
               "UNRELATED": "on"}
    flags = Flags({"a": True, "b": False, "c": True, "d": True, "e": True},
                  environ=environ)
    assert not flags.is_enabled("a")
    assert flags.is_enabled("b")
    assert not flags.is_enabled("c", user="anyone")
    assert not flags.is_enabled("d")  # per-flag kill via env
    assert flags.is_enabled("e", user="u1")
    assert not flags.is_enabled("e", user="u2")
    with pytest.raises(ValueError):
        Flags({"x": True}, environ={"DARTER_FLAG_X": "maybe"})


def test_reload_source_file_and_bad_reload_keeps_old(tmp_path):
    path = tmp_path / "flags.json"
    path.write_text(json.dumps({"f": True}))
    flags = Flags({}, environ={}, source=str(path))
    assert flags.is_enabled("f")
    generation = flags.metrics()["generation"]
    path.write_text(json.dumps({"f": False, "g": True}))
    flags.reload()
    assert not flags.is_enabled("f") and flags.is_enabled("g")
    assert flags.metrics()["generation"] == generation + 1

    path.write_text("{not json")
    with pytest.raises(ValueError):
        flags.reload()
    assert flags.is_enabled("g")  # old set still installed

    flags2 = Flags({"a": True}, environ={})
    flags2.reload({"a": False})
    assert not flags2.is_enabled("a")


def test_kill_switch_global_and_per_flag():
    flags = Flags({"a": True, "b": {"killed": True}}, environ={})
    assert flags.is_enabled("a") and not flags.is_enabled("b")
    flags.kill()
    assert flags.killed and not flags.is_enabled("a")
    flags.unkill()
    assert flags.is_enabled("a")


def test_guard_decorator_sync_async_and_app():
    flags = Flags({"beta": False}, environ={})

    @flags.guard("beta")
    def sync_handler():
        return "ok"

    with pytest.raises(darter.NotFound):
        sync_handler()

    app = darter.App(docs=False)

    @app.get("/beta")
    @flags.guard("beta")
    async def beta(request):
        return {"beta": True}

    with TestClient(app) as client:
        assert client.get("/beta").status_code == 404
        flags.reload({"beta": True})
        resp = client.get("/beta")
        assert resp.status_code == 200 and resp.json() == {"beta": True}


async def test_guard_user_from_auth_state():
    flags = Flags({"beta": {"rollout": 0, "users": ["u1"]}}, environ={})

    @flags.guard("beta")
    async def handler(request):
        return "ok"

    allowed = Request("GET", "/beta", "HTTP/1.1", Headers())
    allowed.state["auth"] = {"sub": "u1"}
    assert await handler(allowed) == "ok"
    denied = Request("GET", "/beta", "HTTP/1.1", Headers())
    with pytest.raises(darter.NotFound):
        await handler(denied)


def test_from_config_snapshot_metrics_and_validation():
    flags = Flags.from_config({"flags": {"a": True}}, environ={})
    assert flags.is_enabled("a")
    snapshot = flags.snapshot()
    assert snapshot["flags"]["a"]["enabled"] is True
    assert flags.metrics()["evals"]["a"] == {"enabled": 1, "disabled": 0}
    with pytest.raises(ValueError):
        Flags({"a": {"rollout": 101}}, environ={})
    with pytest.raises(ValueError):
        Flags({"bad name!": True}, environ={})
    with pytest.raises(ValueError):
        Flags({"a": True, "b": True}, environ={}, max_flags=1)


def test_concurrent_eval_and_reload():
    flags = Flags({"f": {"rollout": 50}}, environ={})
    errors = []

    def evaluate():
        try:
            for i in range(500):
                flags.is_enabled("f", user=f"u{i % 50}")
        except Exception as exc:  # noqa: BLE001 - collected and asserted
            errors.append(exc)

    def reload_loop():
        try:
            for percent in (10, 50, 90, 50):
                flags.reload({"f": {"rollout": percent}})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=evaluate) for _ in range(8)]
    threads.append(threading.Thread(target=reload_loop))
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    evals = flags.metrics()["evals"]["f"]
    assert evals["enabled"] + evals["disabled"] == 4000
