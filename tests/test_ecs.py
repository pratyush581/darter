"""ECS Fargate readiness: proxy headers, health routes, logging."""

from __future__ import annotations

import darter
from darter.testing import TestClient


def _echo_app(**kwargs) -> darter.App:
    app = darter.App(docs=False, **kwargs)

    @app.get("/echo")
    async def echo(request):
        return {"client_ip": request.client_ip,
                "scheme": request.scheme,
                "host": request.host,
                "url": request.url}

    return app


_FORWARDED = {
    "x-forwarded-for": "1.2.3.4, 5.6.7.8",
    "x-forwarded-proto": "https",
    "x-forwarded-host": "api.example.com",
    "x-forwarded-port": "443",
    "host": "internal:8000",
}


def test_proxy_headers_off_by_default() -> None:
    with TestClient(_echo_app()) as client:
        body = client.get("/echo", headers=_FORWARDED).json()
    assert body["client_ip"] == "127.0.0.1"  # socket peer, XFF ignored
    assert body["scheme"] == "http"
    assert body["host"] == "internal:8000"


def test_proxy_headers_one_hop_alb() -> None:
    # ALB appends the real client IP: last XFF entry wins, a spoofed
    # earlier entry (1.2.3.4) is ignored with one trusted hop.
    with TestClient(_echo_app(proxy_headers=True)) as client:
        body = client.get("/echo", headers=_FORWARDED).json()
    assert body["client_ip"] == "5.6.7.8"
    assert body["scheme"] == "https"
    assert body["host"] == "api.example.com:443"
    assert body["url"] == "https://api.example.com:443/echo"


def test_proxy_headers_two_hops_and_invalid() -> None:
    with TestClient(_echo_app(proxy_headers=2)) as client:
        body = client.get("/echo", headers=_FORWARDED).json()
        assert body["client_ip"] == "1.2.3.4"
        bad = client.get("/echo", headers={
            "x-forwarded-for": "not-an-ip",
            "x-forwarded-proto": "gopher",
            "x-forwarded-host": "bad host/path",
            "host": "internal:8000"})
        body = bad.json()
    assert body["client_ip"] == "127.0.0.1"  # invalid -> peer fallback
    assert body["scheme"] == "http"
    assert body["host"] == "internal:8000"


def test_rate_limit_uses_proxy_client_ip() -> None:
    app = darter.App(docs=False, proxy_headers=True)
    app.add_rate_limit(limit=1, window=60)

    @app.get("/")
    async def index():
        return {"ok": True}

    with TestClient(app) as client:
        headers = {"x-forwarded-for": "9.9.9.9"}
        assert client.get("/", headers=headers).status_code == 200
        assert client.get("/", headers=headers).status_code == 429
        other = {"x-forwarded-for": "8.8.8.8"}
        assert client.get("/", headers=other).status_code == 200


def test_health_routes_auto_installed_and_opt_out() -> None:
    app = darter.App(docs=False)

    @app.get("/")
    async def index():
        return {"ok": True}

    with TestClient(app) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        ready = client.get("/readyz")
        assert ready.status_code == 200
        assert ready.json()["status"] == "ready"

    opted_out = darter.App(docs=False, health_routes=False)

    @opted_out.get("/")
    async def index2():
        return {"ok": True}

    with TestClient(opted_out) as client:
        assert client.get("/healthz").status_code == 404
        assert client.get("/readyz").status_code == 404


def test_user_health_route_wins() -> None:
    app = darter.App(docs=False)

    @app.get("/healthz")
    async def my_health():
        return {"mine": True}

    with TestClient(app) as client:
        assert client.get("/healthz").json() == {"mine": True}
        assert client.get("/readyz").status_code == 200


def test_log_redaction_and_flush(capsys) -> None:
    records: list[dict] = []
    app = darter.App(docs=False, log_sink=records.append)
    app.logger.info("boot", db_password="hunter2", api_key="k",
                    access_token="t", user="ada")
    record = records[-1]
    assert record["db_password"] == "***"
    assert record["api_key"] == "***"
    assert record["access_token"] == "***"
    assert record["user"] == "ada"

    # Default sink: JSON lines to stdout (container-friendly), flushed.
    default_app = darter.App(docs=False)
    default_app.logger.info("container_log", detail="stdout")
    default_app.logger.flush()
    out = capsys.readouterr().out
    assert '"event": "container_log"' in out


def test_idle_timeout_configured() -> None:
    app = darter.App(docs=False, idle_timeout=90)
    assert app.idle_timeout == 90
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert app._server.idle_timeout == 90
