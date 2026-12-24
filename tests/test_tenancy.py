"""Tenancy: strategies, policies, context/log binding, config overlay."""

from __future__ import annotations

import asyncio
import base64
import json

import pytest

import darter
from darter.http import Headers, Request, Response
from darter.logs import current_context
from darter.tenancy import (
    Tenant,
    TenantMiddleware,
    current_tenant,
    require_tenant,
    tenant_config,
    tenant_context,
)
from darter.testing import TestClient


def req(path="/", headers=None, state=None):
    request = Request("GET", path, "HTTP/1.1", Headers(list((headers or {}).items())))
    if state:
        request.state.update(state)
    return request


async def run(mw, request, seen=None):
    async def next_call():
        if seen is not None:
            seen["tenant"] = current_tenant()
            seen["config"] = tenant_config()
            seen["log_tenant"] = current_context().get("tenant_id")
        return Response.json({"ok": True})

    return await mw(request, next_call)


async def test_header_resolution_config_overlay_and_log_bind():
    mw = TenantMiddleware(
        tenants={"acme": {"plan": "pro", "limits": {"rps": 500}}},
        base_config={"plan": "free", "limits": {"rps": 100, "burst": 10}})
    seen = {}
    request = req(headers={"x-tenant-id": "ACME"})
    resp = await run(mw, request, seen)
    assert resp.status == 200
    assert seen["tenant"].id == "acme" and seen["tenant"].source == "header"
    assert seen["log_tenant"] == "acme"
    assert seen["config"] == {"plan": "pro",
                              "limits": {"rps": 500, "burst": 10}}
    assert request.state["tenant_id"] == "acme"
    assert current_tenant() is None  # restored after the request
    assert mw.metrics()["resolved"] == 1
    assert mw.metrics()["by_source"]["header"] == 1


async def test_unknown_and_missing_reject_by_default():
    mw = TenantMiddleware(tenants={"acme": {}})
    # Middleware returns the problem response (outer raises would 500).
    resp = await run(mw, req(headers={"x-tenant-id": "nope"}))
    assert resp.status == 404  # existence not leaked
    assert (await run(mw, req())).status == 404
    assert (await run(mw, req(headers={"x-tenant-id": "../etc"}))).status == 404
    assert mw.metrics()["rejected"] == 3


async def test_policies_allow_default_anonymous():
    allow = TenantMiddleware(tenants={"acme": {}}, on_unknown="allow",
                             on_missing="anonymous")
    seen = {}
    await run(allow, req(headers={"x-tenant-id": "newco"}), seen)
    assert seen["tenant"].id == "newco"
    await run(allow, req(), seen)
    assert seen["tenant"] is None

    default = TenantMiddleware(tenants={"acme": {"plan": "pro"}},
                               default_tenant="acme", on_missing="default",
                               on_unknown="default")
    await run(default, req(headers={"x-tenant-id": "ghost"}), seen)
    assert seen["tenant"].id == "acme"
    assert seen["config"] == {"plan": "pro"}

    open_registry = TenantMiddleware()  # no registry: any valid id
    await run(open_registry, req(headers={"x-tenant-id": "whoever"}), seen)
    assert seen["tenant"].id == "whoever"


async def test_subdomain_and_path_strategies():
    sub = TenantMiddleware(tenants={"acme": {}}, strategies=("subdomain",),
                           base_domain="example.com")
    seen = {}
    await run(sub, req(headers={"host": "acme.example.com:8443"}), seen)
    assert seen["tenant"].id == "acme"
    assert (await run(sub, req(headers={"host": "example.com"}))).status == 404
    assert (await run(sub, req(headers={"host": "acme.other.com"}))).status == 404

    path = TenantMiddleware(tenants={"acme": {}}, strategies=("path",))
    await run(path, req(path="/t/acme/orders"), seen)
    assert seen["tenant"].id == "acme" and seen["tenant"].source == "path"


def _jwt(claims):
    def enc(obj):
        return base64.urlsafe_b64encode(
            json.dumps(obj).encode()).decode().rstrip("=")

    return f"{enc({'alg': 'none'})}.{enc(claims)}.sig"


async def test_jwt_claim_state_verifier_and_unverified_opt_in():
    token = _jwt({"tenant_id": "acme"})
    auth = {"authorization": f"Bearer {token}"}
    seen = {}

    # Unverified payloads are ignored unless explicitly opted in.
    strict = TenantMiddleware(tenants={"acme": {}}, strategies=("jwt",))
    assert (await run(strict, req(headers=auth))).status == 404
    lax = TenantMiddleware(tenants={"acme": {}}, strategies=("jwt",),
                           allow_unverified_jwt=True)
    await run(lax, req(headers=auth), seen)
    assert seen["tenant"].id == "acme"

    # Claims already verified upstream into request.state win.
    await run(strict, req(state={"auth": {"tenant_id": "acme"}}), seen)
    assert seen["tenant"].id == "acme"

    # Caller verifier (sync or async); failure = no claim.
    async def verify(tok):
        assert tok == token
        return {"tenant_id": "acme"}

    verified = TenantMiddleware(tenants={"acme": {}}, strategies=("jwt",),
                                jwt_verifier=verify)
    await run(verified, req(headers=auth), seen)
    assert seen["tenant"].id == "acme"
    bad = TenantMiddleware(tenants={"acme": {}}, strategies=("jwt",),
                           jwt_verifier=lambda tok: 1 / 0)
    assert (await run(bad, req(headers=auth))).status == 404


async def test_strategy_order_first_hit_wins_and_exempt_paths():
    mw = TenantMiddleware(tenants={"acme": {}, "globex": {}},
                          strategies=("header", "path"),
                          exempt_paths=("/healthz",))
    seen = {}
    await run(mw, req(path="/t/globex/x", headers={"x-tenant-id": "acme"}), seen)
    assert seen["tenant"].id == "acme"
    resp = await run(mw, req(path="/healthz"), seen)
    assert resp.status == 200 and mw.metrics()["exempt"] == 1


def test_require_tenant_and_tenant_context():
    with pytest.raises(darter.HTTPError) as exc:
        require_tenant()
    assert exc.value.status == 400
    with tenant_context(Tenant("acme", {"plan": "pro"}),
                        config={"plan": "free", "region": "us"}):
        assert require_tenant().id == "acme"
        assert require_tenant(allowed=["acme"]).id == "acme"
        with pytest.raises(darter.Forbidden):
            require_tenant(allowed=["globex"])
        assert tenant_config() == {"plan": "pro", "region": "us"}
        assert current_context()["tenant_id"] == "acme"
    assert current_tenant() is None


def test_invalid_configuration():
    with pytest.raises(ValueError):
        TenantMiddleware(strategies=("cookie",))
    with pytest.raises(ValueError):
        TenantMiddleware(on_unknown="default")  # needs default_tenant
    with pytest.raises(ValueError):
        TenantMiddleware(tenants={"Bad Id!": {}})
    with pytest.raises(ValueError):
        TenantMiddleware(tenants={"a": {}, "b": {}}, max_tenants=1)


async def test_concurrent_requests_do_not_leak_tenants():
    mw = TenantMiddleware(tenants={f"t{i}": {"i": i} for i in range(20)})

    async def one(i):
        seen = {}

        async def next_call():
            await asyncio.sleep(0.001)
            seen["id"] = current_tenant().id
            seen["cfg"] = tenant_config()["i"]
            return Response.json({})

        await mw(req(headers={"x-tenant-id": f"t{i}"}), next_call)
        return seen

    results = await asyncio.gather(*(one(i) for i in range(20)))
    assert results == [{"id": f"t{i}", "cfg": i} for i in range(20)]


def test_app_integration_outer_reject_inner_log_bind():
    records = []
    app = darter.App(docs=False, log_sink=records.append)
    app.add_request_id()
    tenancy = TenantMiddleware(tenants={"acme": {"plan": "pro"}})
    app.add_middleware(tenancy)   # outer: reject before dispatch core
    app.middleware(tenancy)       # inner: re-bind log context

    @app.get("/me")
    async def me(request):
        app.logger.info("handler")
        return {"tenant": require_tenant().id,
                "plan": request.state["tenant_config"]["plan"]}

    with TestClient(app) as client:
        ok = client.get("/me", headers={"x-tenant-id": "acme"})
        assert ok.status_code == 200
        assert ok.json() == {"tenant": "acme", "plan": "pro"}
        assert client.get("/me", headers={"x-tenant-id": "ghost"}).status_code == 404
        assert client.get("/me").status_code == 404
    handler_logs = [r for r in records if r.get("event") == "handler"]
    assert handler_logs and handler_logs[0]["tenant_id"] == "acme"
    assert handler_logs[0]["request_id"]
