"""Admin page: deny-by-default auth, providers, redaction, HTML/JSON."""

from __future__ import annotations

import darter
from darter.admin import collect_admin_snapshot, make_admin_handler, mount_admin
from darter.audit import AuditLog, AuditMiddleware
from darter.flags import Flags
from darter.http import Headers, Request
from darter.tenancy import TenantMiddleware, current_tenant
from darter.testing import TestClient

TOKEN = "s3cr3t-admin-token"


def req(headers=None, path="/admin"):
    return Request("GET", path, "HTTP/1.1", Headers(list((headers or {}).items())),
                   client_addr=("127.0.0.1", 1234))


async def test_deny_by_default_no_token_configured(monkeypatch):
    monkeypatch.delenv("DARTER_ADMIN_TOKEN", raising=False)
    handler = make_admin_handler()
    assert (await handler(req())).status == 404
    assert (await handler(req({"x-admin-token": "anything"}))).status == 404


async def test_token_auth_bearer_and_header_never_query():
    handler = make_admin_handler(token=TOKEN,
                                 providers={"metrics": lambda: {"up": True}})
    assert (await handler(req())).status == 404
    assert (await handler(req({"x-admin-token": "wrong"}))).status == 404
    # Query-string tokens land in logs: not accepted.
    assert (await handler(req(path=f"/admin?token={TOKEN}"))).status == 404
    ok = await handler(req({"authorization": f"Bearer {TOKEN}"}))
    assert ok.status == 200
    ok2 = await handler(req({"x-admin-token": TOKEN}))
    assert ok2.status == 200


async def test_token_from_env(monkeypatch):
    monkeypatch.setenv("DARTER_ADMIN_TOKEN", TOKEN)
    handler = make_admin_handler()
    assert (await handler(req({"x-admin-token": TOKEN}))).status == 200


async def test_json_and_html_negotiation_and_headers():
    handler = make_admin_handler(token=TOKEN,
                                 providers={"metrics": lambda: {"up": True}})
    auth = {"x-admin-token": TOKEN}
    html_resp = await handler(req(auth))
    assert b"<h1>darter admin</h1>" in html_resp.body
    assert b"Metrics" in html_resp.body or b"metrics" in html_resp.body
    headers = dict(html_resp.headers)
    assert headers["cache-control"] == "no-store"
    assert "default-src 'none'" in headers["content-security-policy"]
    assert headers["x-content-type-options"] == "nosniff"

    json_resp = await handler(req({**auth, "accept": "application/json"}))
    assert b'"up":true' in json_resp.body
    json_resp2 = await handler(req(auth, path="/admin?format=json"))
    assert b'"up":true' in json_resp2.body


async def test_providers_redacted_bounded_and_error_isolated():
    async def async_provider():
        return {"workers": 2, "api_key": "sk-live-123"}

    def boom():
        raise RuntimeError("connect failed password=hunter2")

    handler = make_admin_handler(token=TOKEN, providers={
        "metrics": async_provider,
        "broken": boom,
        "huge": lambda: {"items": list(range(500)), "blob": "x" * 5000},
    })
    resp = await handler(req({"x-admin-token": TOKEN,
                              "accept": "application/json"}))
    body = resp.body.decode()
    assert "sk-live-123" not in body and "***" in body
    assert "hunter2" not in body and "RuntimeError" in body
    assert len(body) < 4000  # bounded output


async def test_html_escaping():
    handler = make_admin_handler(
        token=TOKEN, title="<script>alert(1)</script>",
        providers={"metrics": lambda: {"x": "<img src=x onerror=alert(1)>"}})
    resp = await handler(req({"x-admin-token": TOKEN}))
    assert b"<script>alert(1)</script>" not in resp.body
    assert b"&lt;script&gt;" in resp.body
    assert b"<img src=x" not in resp.body


async def test_failure_lockout():
    handler = make_admin_handler(token=TOKEN)
    for _ in range(30):
        assert (await handler(req({"x-admin-token": "wrong"}))).status == 404
    # Even the right token is refused during the lockout window.
    assert (await handler(req({"x-admin-token": TOKEN}))).status == 429
    assert handler.auth_failures.total_failures == 30


async def test_snapshot_defaults_from_app():
    app = darter.App(docs=False, title="shop")

    @app.get("/orders")
    async def orders():
        return []

    snapshot = await collect_admin_snapshot(app)
    paths = {(r["method"], r["path"]) for r in snapshot["routes"]}
    assert ("GET", "/orders") in paths
    assert snapshot["shedder"]["level"] == 0
    assert snapshot["shedder"]["hard_limit"] == app.max_connections
    assert snapshot["connections"]["max_connections"] == app.max_connections
    assert snapshot["workers"]["pid"] > 0
    assert snapshot["metrics"]["title"] == "shop"


def test_mount_admin_integration():
    app = darter.App(docs=False)
    mount_admin(app, path="/admin", token=TOKEN,
                providers={"metrics": lambda: {"up": True}})

    @app.get("/")
    async def index():
        return {"ok": True}

    with TestClient(app) as client:
        assert client.get("/admin").status_code == 404
        resp = client.get("/admin?format=json",
                          headers={"authorization": f"Bearer {TOKEN}"})
        assert resp.status_code == 200
        assert resp.json()["metrics"] == {"up": True}
        assert resp.json()["routes"]  # default provider still present


def test_full_platform_stack_docs_example():
    """The tutorial's combined example, executed."""
    app = darter.App(docs=False)
    app.add_request_id()
    tenancy = TenantMiddleware(
        tenants={"acme": {"plan": "pro"}, "globex": {"plan": "free"}},
        strategies=("header",), base_config={"plan": "free"},
        exempt_paths=("/admin", "/healthz"))
    audit = AuditLog()
    flags = Flags({"new_checkout": {"rollout": 0, "tenants": ["acme"]}},
                  environ={})
    app.add_middleware(tenancy)
    app.middleware(tenancy)
    app.add_middleware(AuditMiddleware(audit))
    mount_admin(app, token=TOKEN, providers={
        "flags": flags.snapshot, "audit": audit.metrics,
        "tenancy": tenancy.metrics})

    @app.post("/checkout")
    @flags.guard("new_checkout")
    async def checkout(request):
        return {"tenant": current_tenant().id,
                "plan": request.state["tenant_config"]["plan"]}

    with TestClient(app) as client:
        ok = client.post("/checkout", headers={"x-tenant-id": "acme"}, json={})
        assert ok.status_code == 200
        assert ok.json() == {"tenant": "acme", "plan": "pro"}
        # Flag off for globex: 404, and the attempt is audited as failure.
        off = client.post("/checkout", headers={"x-tenant-id": "globex"},
                          json={})
        assert off.status_code == 404
        admin = client.get("/admin?format=json",
                           headers={"x-admin-token": TOKEN})
        assert admin.status_code == 200
        assert admin.json()["flags"]["flags"]["new_checkout"]["tenants"] == ["acme"]
    events = audit.query(action="POST /checkout")
    assert {(e.tenant_id, e.outcome) for e in events} == \
        {("acme", "success"), ("globex", "failure")}
