"""Phase 2: route ids, trie precedence, static fast path, lazy Request,
Rust-entry dispatch without re-routing, workers validation."""

from __future__ import annotations

import asyncio

import pytest

import darter
from darter.http import Headers, Request
from darter.router import Router
from tests.conftest import TestClient


def test_router_ids_and_precedence() -> None:
    router = Router()
    param = router.add("/users/{user_id}", "GET", lambda: None)
    literal = router.add("/users/me", "GET", lambda: None)
    static = router.add("/healthz", "GET", None,
                        static=(200, [], b'{"status":"ok"}'))
    assert (param.id, literal.id, static.id) == (0, 1, 2)

    route, params, _ = router.resolve("GET", "/users/me")
    assert route is literal and params == {}
    route, params, _ = router.resolve("GET", "/users/42")
    assert route is param and params == {"user_id": "42"}
    route, _, _ = router.resolve("HEAD", "/healthz")
    assert route is static
    route, _, allowed = router.resolve("DELETE", "/users/me")
    assert route is None and "GET" in allowed
    route, _, allowed = router.resolve("GET", "/nope")
    assert route is None and allowed == []


def test_router_trie_backtracking() -> None:
    router = Router()
    router.add("/a/b/c", "GET", lambda: None)
    param = router.add("/a/{x}/d", "GET", lambda: None)
    route, params, _ = router.resolve("GET", "/a/b/d")
    assert route is param and params == {"x": "b"}


async def test_static_routes_python_engine() -> None:
    app = darter.App()
    app.health_route()

    @app.static("/version")
    def version() -> dict:
        return {"version": "1.2.3"}

    app.static_route("/plain", "hello", headers={"x-test": "1"})

    @app.get("/users/{user_id}")
    async def get_user(user_id: int) -> dict:
        return {"user_id": user_id}

    async with TestClient(app) as client:
        response = await client.request("GET", "/healthz")
        assert response.status == 200
        assert response.json() == {"status": "ok"}
        response = await client.request("GET", "/version")
        assert response.json() == {"version": "1.2.3"}
        response = await client.request("GET", "/plain")
        assert response.text() == "hello"
        assert response.headers["x-test"] == "1"
        response = await client.request("HEAD", "/healthz")
        assert response.status == 200
        response = await client.request("GET", "/users/7")
        assert response.json() == {"user_id": 7}


def test_lazy_request_fields() -> None:
    request = Request("GET", "/x?a=1", "HTTP/1.1",
                      Headers([("cookie", "s=abc")]))
    # Nothing parsed until accessed; then cached.
    assert request._query is None and request._cookies is None
    assert request.query == {"a": "1"}
    assert request.cookies == {"s": "abc"}
    assert request.query is request.query


class _FakePyRequest:
    """Stands in for darter._core.PyRequest (Rust bridge object)."""

    def __init__(self, route_id: int, params: dict) -> None:
        self.route_id = route_id
        self.method = "GET"
        self.path = "/users/42"
        self.raw_query = "limit=5"
        self.query = {"limit": "5"}
        self.params = list(params.items())
        self.headers = [("host", "x"), ("cookie", "s=abc")]
        self._body = b"payload"
        self.body_accesses = 0

    @property
    def body(self) -> bytes:
        self.body_accesses += 1
        return self._body


async def test_rust_entry_uses_route_id_without_rerouting() -> None:
    app = darter.App()
    seen: dict = {}

    @app.get("/users/{user_id}")
    async def get_user(user_id: int, limit: int = 10) -> dict:
        seen["user_id"] = user_id
        return {"user_id": user_id, "limit": limit}

    # Deliberately break Python routing: dispatch must not consult it.
    def boom(*args: object) -> None:
        raise AssertionError("Python re-routed on the Rust engine path")

    app.router.resolve = boom  # type: ignore[method-assign]
    fake = _FakePyRequest(route_id=0, params={"user_id": "42"})
    response = await app._rust_entry(fake)
    # Without the Rust wheel, _rust_response returns the Python Response.
    body = getattr(response, "body", None)
    if isinstance(body, (bytes, bytearray)):
        assert b'"user_id": 42' in bytes(body) or b'"user_id":42' in bytes(body)
    assert seen["user_id"] == 42
    # Body was never copied out of "Rust": handler didn't ask for it.
    assert fake.body_accesses == 0


async def test_rust_entry_bad_route_id_is_404() -> None:
    app = darter.App()

    @app.get("/")
    async def hello() -> dict:
        return {}

    response = await app._rust_entry(_FakePyRequest(99, {}))
    assert response.status == 404


def test_workers_must_be_positive() -> None:
    app = darter.App()
    with pytest.raises(ValueError, match="workers"):
        app.run("127.0.0.1", 0, workers=0)


async def test_python_workers_reuseport_smoke() -> None:
    """Two Python-engine listeners share one port via SO_REUSEPORT."""
    app = darter.App()
    app.health_route()
    servers = []
    try:
        first = await app.serve("127.0.0.1", 0, reuse_port=True)
        servers.append(first)
        port = first.sockets[0].getsockname()[1]
        app2 = darter.App()
        app2.health_route()
        second = await app2.serve("127.0.0.1", port, reuse_port=True)
        servers.append(second)
        for _ in range(6):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"GET /healthz HTTP/1.1\r\nhost: x\r\n"
                         b"connection: close\r\n\r\n")
            await writer.drain()
            raw = await asyncio.wait_for(reader.read(-1), timeout=5)
            writer.close()
            assert b"200" in raw.split(b"\r\n")[0]
            assert b'"status": "ok"' in raw or b'"status":"ok"' in raw
    finally:
        for server in servers:
            server.close()
