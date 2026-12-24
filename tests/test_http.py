import asyncio
import json

import darter
from darter import DI, HTTPError, Response
from tests.conftest import TestClient


async def test_all_methods_and_custom():
    app = darter.App()
    seen: list[str] = []

    @app.route("/thing", methods=("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"))
    async def thing(request):
        seen.append(request.method)
        return {"method": request.method}

    @app.route("/sync", methods=("PURGE",))
    async def purge(request):
        return {"ok": True}

    async with TestClient(app) as client:
        for method in ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            response = await client.request(method, "/thing")
            assert response.status == 200
            assert response.json()["method"] == method
        response = await client.request("PURGE", "/sync")
        assert response.status == 200 and response.json()["ok"]


async def test_path_params_and_query():
    app = darter.App()

    @app.get("/users/{user_id}/items")
    async def items(user_id: int, limit: int = 10, q: str = ""):
        return {"user_id": user_id, "limit": limit, "q": q}

    async with TestClient(app) as client:
        response = await client.request("GET", "/users/42/items?limit=3&q=hi")
        assert response.json() == {"user_id": 42, "limit": 3, "q": "hi"}
        response = await client.request("GET", "/users/abc/items")
        assert response.status == 400  # bad int


async def test_headers_cookies_and_body():
    app = darter.App()

    @app.post("/echo")
    async def echo(request):
        return {"cookie": request.cookies.get("session"),
               "ctype": request.content_type,
               "body": json.loads(request.body)}

    @app.get("/set")
    async def set_cookie(request):
        response = Response.json({"ok": True})
        response.set_cookie("session", "abc123", max_age=60)
        return response

    async with TestClient(app) as client:
        response = await client.request(
            "POST", "/echo",
            headers={"cookie": "session=abc123", "content-type": "application/json"},
            body=b'{"x": 1}')
        assert response.json()["cookie"] == "abc123"
        assert response.json()["ctype"] == "application/json"
        response = await client.request("GET", "/set")
        assert response.headers["set-cookie"].startswith("session=abc123")


async def test_exception_mapping_and_custom_handler():
    app = darter.App()

    class DomainError(Exception):
        pass

    @app.get("/boom")
    async def boom():
        raise DomainError("nope")

    @app.error(DomainError)
    def handle_domain_error(exc: Exception):
        return Response.json({"domain": str(exc)}, status=418)

    @app.get("/http")
    async def http_error():
        raise HTTPError("gone", status=410)

    @app.get("/unhandled")
    async def unhandled():
        raise RuntimeError("kaboom")

    async with TestClient(app) as client:
        response = await client.request("GET", "/boom")
        assert response.status == 418 and response.json()["domain"] == "nope"
        response = await client.request("GET", "/http")
        assert response.status == 410
        response = await client.request("GET", "/unhandled")
        assert response.status == 500


async def test_head_options_404_405():
    app = darter.App()

    @app.get("/only")
    async def only():
        return Response.text("hello")

    @app.post("/only")
    async def only_post():
        return {"ok": True}

    async with TestClient(app) as client:
        response = await client.request("HEAD", "/only")
        assert response.status == 200
        assert response.body == b""
        response = await client.request("OPTIONS", "/only")
        assert response.status == 200
        assert "GET" in response.headers["allow"] and "POST" in response.headers["allow"]
        response = await client.request("GET", "/missing")
        assert response.status == 404
        response = await client.request("DELETE", "/only")
        assert response.status == 405


async def test_streaming_response():
    app = darter.App()

    @app.get("/stream")
    async def stream():
        async def source():
            for chunk in (b"hello ", b"streamed"):
                yield chunk
        return Response.stream(source, content_type="text/plain")

    async with TestClient(app) as client:
        response = await client.request("GET", "/stream")
        assert response.body == b"hello streamed"


async def test_dependency_injection():
    app = darter.App()

    class Database:
        def __init__(self) -> None:
            self.calls = 0

    class Service:
        def __init__(self, db: Database) -> None:
            self.db = db

    app.provide(Database, Database, scope="app")
    app.provide(Service, lambda: Service(Database()), scope="request")

    @app.get("/db")
    async def with_db(db: Database):
        db.calls += 1
        return {"calls": db.calls}

    @app.get("/lazy")
    async def lazy_db(db=DI(Database, lazy=True)):  # noqa: B008 - DI marker is the API
        value = await db
        return {"calls": value.calls}
    @app.get("/override")
    async def overridden(db: Database):
        return {"tag": getattr(db, "tag", "real")}

    app.override(Database, lambda: type("Fake", (), {"tag": "fake", "calls": 0})())

    async with TestClient(app) as client:
        first = await client.request("GET", "/db")
        second = await client.request("GET", "/db")
        assert first.json() == {"calls": 1}
        assert second.json() == {"calls": 2}  # app scope: same instance
        response = await client.request("GET", "/lazy")
        # The override inherits the provider's app scope, so lazy
        # resolution sees the same shared fake /db already incremented.
        assert response.json() == {"calls": 2}
        response = await client.request("GET", "/override")
        assert response.json()["tag"] == "fake"


async def test_background_spawn_and_schedule():
    app = darter.App()
    done: list[str] = []

    async def job():
        done.append("ran")

    @app.get("/spawn")
    async def spawn(request):
        app.spawn(job())
        return {"spawned": True}

    async with TestClient(app) as client:
        await client.request("GET", "/spawn")
        for _ in range(50):
            if done:
                break
            await asyncio.sleep(0.02)
        assert done == ["ran"]
