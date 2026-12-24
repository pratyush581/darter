"""Documentation snippets, executed.

Every key example in README.md / docs/ appears here as a real app driven
over real sockets (Python engine). If a doc snippet breaks, this fails.
"""

from __future__ import annotations

import darter
from darter.runtime import CircuitBreaker, retry
from tests.conftest import TestClient


async def test_readme_hello_world() -> None:
    app = darter.App()
    app.health_route()

    @app.get("/users/{user_id}")
    async def get_user(user_id: int, limit: int = 10):
        return {"user_id": user_id, "limit": limit}

    async with TestClient(app) as client:
        resp = await client.request("GET", "/users/42?limit=5")
        assert resp.status == 200
        assert resp.json() == {"user_id": 42, "limit": 5}
        resp = await client.request("GET", "/healthz")
        assert resp.json() == {"status": "ok"}


async def test_index_echo() -> None:
    app = darter.App()

    @app.post("/echo")
    async def echo(request):
        return {"got": await request.json()}

    async with TestClient(app) as client:
        resp = await client.request("POST", "/echo", json_body={"hi": 1})
        assert resp.json() == {"got": {"hi": 1}}


async def test_di_and_override() -> None:
    class Database:
        name = "real"

    app = darter.App()
    app.provide(Database, Database, scope="app")

    @app.get("/db")
    async def db_info(db: Database = darter.DI(Database)):  # noqa: B008 - DI marker is the API
        return {"name": db.name}

    async with TestClient(app) as client:
        assert (await client.request("GET", "/db")).json() == {"name": "real"}
        app.override(Database, lambda: type("Fake", (), {"name": "fake"})())
        assert (await client.request("GET", "/db")).json() == {"name": "fake"}
        app.providers.reset_overrides()


async def test_config_env_override(monkeypatch) -> None:
    monkeypatch.setenv("DARTER_DB__URL", "postgres://override")
    app = darter.App(config={"db": {"url": "postgres://file"}})
    assert app.config.db.url == "postgres://override"


async def test_middleware_and_error() -> None:
    class DomainError(Exception):
        pass

    app = darter.App()

    @app.middleware
    async def add_header(request, next_call):
        response = await next_call()
        if not isinstance(response, darter.Response):
            response = darter.Response.json(response)
        response.headers.append(("x-frame-options", "DENY"))
        return response

    @app.error(DomainError)
    async def handle_domain(exc: DomainError):
        return 418, {"domain": str(exc)}

    @app.get("/ok")
    async def ok():
        return {"ok": True}

    @app.get("/boom")
    async def boom():
        raise DomainError("nope")

    async with TestClient(app) as client:
        resp = await client.request("GET", "/ok")
        assert resp.headers.get("x-frame-options") == "DENY"
        resp = await client.request("GET", "/boom")
        assert resp.status == 418
        assert resp.json() == {"domain": "nope"}


async def test_static_routes() -> None:
    app = darter.App()
    app.static_route("/plain", "hello", headers={"x-test": "1"})

    @app.static("/version")
    def version():
        return {"version": "1.2.3"}

    async with TestClient(app) as client:
        resp = await client.request("GET", "/plain")
        assert resp.text() == "hello"
        assert resp.headers.get("x-test") == "1"
        assert (await client.request("GET", "/version")).json() == {
            "version": "1.2.3"}


async def test_sse_events() -> None:
    app = darter.App()

    @app.sse("/events", keepalive=15)
    async def events(request):
        yield darter.SSEEvent(data="one", event="token", id="1")
        yield {"data": "two"}

    async with TestClient(app) as client:
        resp = await client.request("GET", "/events")
        assert resp.status == 200
        assert "event: token" in resp.text()
        assert "data: one" in resp.text()


async def test_websocket_echo_close_tuple() -> None:
    app = darter.App()

    @app.websocket("/ws/{session_id}")
    async def socket(request, ws):
        await ws.accept()
        ws.join(f"chat:{request.path_params['session_id']}")
        while True:
            msg = await ws.receive()
            if msg[0] == "close":  # ("close", code, reason) — 3-tuple
                break
            kind, data = msg
            if kind == "text":
                await ws.send_json({"echo": data})

    async with TestClient(app) as client:
        ws = await client.websocket("/ws/demo")
        await ws.send_text("hi")
        assert '"echo": "hi"' in await ws.recv_text()
        await ws.close()


async def test_send_file_range(tmp_path) -> None:
    target = tmp_path / "data.txt"
    target.write_bytes(b"0123456789")
    app = darter.App()

    @app.get("/files/{name}")
    async def download(request, name: str):
        return await darter.send_file(
            request, str(tmp_path / name), filename=name, download=True)

    async with TestClient(app) as client:
        resp = await client.request(
            "GET", "/files/data.txt", headers={"range": "bytes=5-9"})
        assert resp.status == 206
        assert resp.body == b"56789"


async def test_retry_and_breaker() -> None:
    attempts = {"n": 0}

    async def flaky():
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise RuntimeError("boom")
        return "ok"

    assert await retry(flaky, retries=5, backoff=0.001) == "ok"

    breaker = CircuitBreaker(failure_threshold=2, reset_timeout=60.0)

    async def always_fail():
        raise RuntimeError("down")

    for _ in range(2):
        try:
            await breaker.call(always_fail)
        except RuntimeError:
            pass
    assert breaker.state == "open"
