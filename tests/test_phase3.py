"""Phase 3: msgspec JSON, Rust SSE/multipart parity, WS split halves,
admission tiers, handler loops."""

from __future__ import annotations

import asyncio
import json as stdlib_json
import os
import subprocess
import sys
from dataclasses import dataclass

import pytest

import darter
from darter import _json
from darter.http import Headers, Request, Response
from darter.sse import SSEEvent
from tests.conftest import TestClient

try:
    from darter import _core as rust_core
except ImportError:  # pragma: no cover
    rust_core = None

requires_rust = pytest.mark.skipif(rust_core is None, reason="rust core not built")


# -- JSON -------------------------------------------------------------------

def test_json_round_trip_and_compact() -> None:
    value = {"a": [1, 2.5, "x", True, None], "b": {"c": "héllo"}}
    encoded = _json.dumps(value)
    assert isinstance(encoded, bytes)
    assert b", " not in encoded and b": " not in encoded  # compact
    assert _json.loads(encoded) == value
    assert _json.loads(encoded.decode()) == value
    assert Response.json(value).body == encoded


async def test_request_json_parse() -> None:
    app = darter.App()

    @app.post("/echo")
    async def echo(request):
        return {"got": await request.json()}

    async with TestClient(app) as client:
        resp = await client.request("POST", "/echo", json_body={"n": 41})
        assert resp.json() == {"got": {"n": 41}}


def test_json_unserializable_raises_type_error() -> None:
    with pytest.raises(TypeError):
        _json.dumps({"x": object()})


def test_json_stdlib_fallback_env() -> None:
    code = (
        "from darter import _json;"
        "assert _json.BACKEND == 'stdlib', _json.BACKEND;"
        "assert _json.loads(_json.dumps({'a': 1})) == {'a': 1};"
        "print('fallback ok')"
    )
    env = dict(os.environ, DARTER_JSON="stdlib")
    result = subprocess.run([sys.executable, "-c", code], env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert "fallback ok" in result.stdout


# -- SSE parity ---------------------------------------------------------------

def test_sse_format_parity() -> None:
    cases = [
        SSEEvent(data="hello"),
        SSEEvent(data="a\nb", event="token", id=12, retry=3000),
        SSEEvent(data={"x": 1}),
        SSEEvent(retry=1000),
    ]
    for event in cases:
        # Python reference formatting, recomputed independently.
        out = ""
        if event.retry is not None:
            out += f"retry: {event.retry}\n"
        if event.event is not None:
            out += f"event: {event.event}\n"
        if event.id is not None:
            out += f"id: {event.id}\n"
        data = event.data if isinstance(event.data, str) else stdlib_json.dumps(
            event.data, separators=(",", ":"))
        for line in data.split("\n"):
            out += f"data: {line}\n"
        out += "\n"
        assert event.format() == out
        if rust_core is not None:
            assert rust_core.sse_format(
                data, event.event,
                None if event.id is None else str(event.id),
                event.retry) == out


# -- multipart parity -----------------------------------------------------------

MULTIPART_BODY = (
    b"preamble junk\r\n"
    b"--B\r\n"
    b'Content-Disposition: form-data; name="note"\r\n\r\n'
    b"hello\r\n--Bnot-a-delimiter\r\nworld\r\n"
    b"--B \t\r\n"
    b'Content-Disposition: form-data; name="file"; filename="a;b.png"\r\n'
    b"Content-Type: image/png\r\n\r\n"
    b"\x89PNG\r\n"
    b"--B--\r\n"
    b"epilogue"
)
MULTIPART_CT = "multipart/form-data; boundary=B"


def _python_parts():
    request = Request(
        "POST", "/upload", "HTTP/1.1",
        Headers([("content-type", MULTIPART_CT)]), body=MULTIPART_BODY)
    return [(p.name, p.filename, p.content_type, p.data)
            for p in request.parts()]


def test_multipart_python_parts() -> None:
    parts = _python_parts()
    assert parts[0] == ("note", None, None,
                        b"hello\r\n--Bnot-a-delimiter\r\nworld")
    assert parts[1] == ("file", "a;b.png", "image/png", b"\x89PNG")


@requires_rust
def test_multipart_rust_parity() -> None:
    rust_parts = [(p.name, p.filename, p.content_type, bytes(p.data))
                  for p in rust_core.parse_multipart_parts(
                      MULTIPART_BODY, MULTIPART_CT)]
    assert rust_parts == _python_parts()


async def test_multipart_async_iterator() -> None:
    app = darter.App()

    @app.post("/upload")
    async def upload(request):
        names = [name async for name, _f, _c, _d in request.multipart()]
        return {"names": names}

    async with TestClient(app) as client:
        resp = await client.request(
            "POST", "/upload", body=MULTIPART_BODY,
            headers={"content-type": MULTIPART_CT})
        assert resp.json() == {"names": ["note", "file"]}


# -- admission / handler loops config ------------------------------------------

def test_app_admission_and_handler_loop_config() -> None:
    app = darter.App(handler_loops=2, max_connections=200, shed_at=0.5,
                     queue_timeout=1.5)
    assert app.handler_loops == 2
    assert app.shedder.soft_limit == 100
    assert app.shedder.hard_limit == 200
    with pytest.raises(ValueError):
        darter.App(handler_loops=0)


def test_shedder_levels() -> None:
    from darter.runtime import Shedder

    shedder = Shedder(soft_limit=2, hard_limit=3)
    assert shedder.admit() and shedder.level == 0
    assert shedder.admit() and shedder.level == 1
    assert shedder.admit()
    assert not shedder.admit()  # hard cap
    shedder.release()
    shedder.release()
    shedder.release()
    assert shedder.level == 0


# -- websocket send while recv blocks (Rust engine, real socket) ---------------

@requires_rust
def test_ws_send_not_blocked_by_recv() -> None:
    """Regression: bridge held one mutex across blocking recv(), so a
    concurrent send stalled until a message arrived."""
    import socket
    import threading
    import time

    app = darter.App(handler_loops=2)
    started = threading.Event()

    @app.websocket("/ws")
    async def ws_handler(request, ws):
        started.set()

        async def receiver():
            while True:
                kind, *rest = await ws.receive()
                if kind == "close":
                    return

        task = asyncio.ensure_future(receiver())
        await asyncio.sleep(0.2)
        await ws.send("from-server")  # must not wait for a client message
        await task

    port = 18231
    thread = threading.Thread(
        target=lambda: app.run("127.0.0.1", port), daemon=True)
    thread.start()
    deadline = time.time() + 10
    sock = None
    while time.time() < deadline:
        try:
            sock = socket.create_connection(("127.0.0.1", port), timeout=2)
            break
        except OSError:
            time.sleep(0.1)
    assert sock is not None, "rust server did not start"
    try:
        sock.sendall(
            b"GET /ws HTTP/1.1\r\nhost: x\r\nupgrade: websocket\r\n"
            b"connection: upgrade\r\nsec-websocket-version: 13\r\n"
            b"sec-websocket-key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n")
        sock.settimeout(5)
        data = b""
        while b"from-server" not in data:
            chunk = sock.recv(4096)
            assert chunk, "connection closed before server send"
            data += chunk
        assert b"101" in data.split(b"\r\n", 1)[0]
    finally:
        sock.close()


# -- OpenAPI ------------------------------------------------------------------

@dataclass
class Item:
    name: str
    price: float = 0.0


def test_openapi_schema_structure() -> None:
    app = darter.App(title="Shop", version="2.0")

    @app.get("/users/{user_id}", tags=["users"])
    async def get_user(user_id: int, limit: int = 10):
        """Get one user."""
        return {}

    @app.post("/items", status_code=201)
    async def create(body: Item) -> Item:
        return body

    @app.websocket("/ws")
    async def ws_handler(request, ws):
        pass

    app.health_route()
    schema = app.openapi_schema()
    assert schema["openapi"] == "3.1.0"
    assert schema["info"] == {"title": "Shop", "version": "2.0"}
    assert "/ws" not in schema["paths"]  # websockets excluded
    assert "/healthz" in schema["paths"]  # static included
    get = schema["paths"]["/users/{user_id}"]["get"]
    assert get["summary"] == "Get one user."
    assert get["tags"] == ["users"]
    assert get["operationId"]
    params = {p["name"]: p for p in get["parameters"]}
    assert params["user_id"] == {
        "name": "user_id", "in": "path", "required": True,
        "schema": {"type": "integer"}}
    assert params["limit"]["in"] == "query"
    assert params["limit"]["required"] is False
    assert params["limit"]["schema"] == {"type": "integer", "default": 10}
    post = schema["paths"]["/items"]["post"]
    assert post["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/Item"}
    assert "201" in post["responses"]
    item = schema["components"]["schemas"]["Item"]
    assert item["properties"]["name"] == {"type": "string"}
    assert item["properties"]["price"] == {"type": "number"}
    assert item["required"] == ["name"]


async def test_openapi_and_docs_served() -> None:
    app = darter.App(title="Shop")

    @app.get("/things/{thing_id}")
    async def thing(thing_id: int):
        return {"id": thing_id}

    async with TestClient(app) as client:
        resp = await client.request("GET", "/openapi.json")
        assert resp.status == 200
        schema = resp.json()
        assert schema["openapi"] == "3.1.0"
        assert "/things/{thing_id}" in schema["paths"]
        assert "/openapi.json" not in schema["paths"]
        docs = await client.request("GET", "/docs")
        assert docs.status == 200
        assert "swagger-ui" in docs.text().lower()
        assert "/openapi.json" in docs.text()
        redoc = await client.request("GET", "/redoc")
        assert redoc.status == 200
        assert "redoc" in redoc.text().lower()


async def test_openapi_disabled() -> None:
    app = darter.App(docs=False)

    @app.get("/")
    async def index():
        return {}

    async with TestClient(app) as client:
        assert (await client.request("GET", "/openapi.json")).status == 404
        assert (await client.request("GET", "/docs")).status == 404


# -- DX: body validation, Depends factory, TestClient -------------------------

def test_body_validation_422() -> None:
    from darter.testing import TestClient as SyncClient

    app = darter.App(docs=False)

    @app.post("/items")
    async def create(body: Item):
        return {"name": body.name, "price": body.price}

    with SyncClient(app) as client:
        ok = client.post("/items", json={"name": "x", "price": 2})
        assert ok.status_code == 200
        assert ok.json() == {"name": "x", "price": 2.0}
        bad = client.post("/items", json={"price": "no"})
        assert bad.status_code == 422
        assert "invalid body" in bad.json()["error"]
        missing = client.post("/items", json={})
        assert missing.status_code == 422


def test_depends_factory_and_testclient() -> None:
    from darter.testing import TestClient as SyncClient

    calls = {"n": 0}

    def get_db():
        calls["n"] += 1
        return {"db": calls["n"]}

    app = darter.App(docs=False)

    @app.get("/db")
    async def db_info(db=darter.Depends(get_db),  # noqa: B008 - DI marker is the API
                      db2=darter.Depends(get_db)):  # noqa: B008
        return {"same": db is db2, "db": db["db"]}

    @app.get("/users/{user_id}")
    async def get_user(user_id: int, limit: int = 10):
        return {"user_id": user_id, "limit": limit}

    with SyncClient(app) as client:
        assert client.get("/db").json() == {"same": True, "db": 1}
        assert client.get("/users/42", params={"limit": 5}).json() == {
            "user_id": 42, "limit": 5}


# -- logging ------------------------------------------------------------------

def test_logging_context_levels_and_json() -> None:
    from darter.logs import Logger, format_record

    records: list[dict] = []
    log = Logger("test", level=20, sink=records.append)
    log.debug("hidden")
    with log.context(user_id=42, request_id="abc"):
        log.info("charged", amount=9)
    log.info("after")
    assert [r["event"] for r in records] == ["charged", "after"]
    assert records[0]["user_id"] == 42
    assert records[0]["request_id"] == "abc"
    assert "user_id" not in records[1]
    assert '"event": "charged"' in format_record(records[0], "json")
    assert "INFO" in format_record(records[0], "pretty")
    log.set_level("error", module="test")
    log.info("hidden2")
    log.error("shown")
    assert records[-1]["event"] == "shown"


async def test_logging_context_isolation_and_spawn() -> None:
    records: list[dict] = []
    app = darter.App(docs=False, log_sink=records.append)

    @app.get("/who/{name}")
    async def who(name: str):
        app.logger.bind_context(user=name)

        async def background():
            app.logger.info("background")

        app.spawn(background())
        await asyncio.sleep(0.05)
        app.logger.info("handler")
        return {"name": name}

    from darter.testing import TestClient as SyncClient

    with SyncClient(app) as client:
        assert client.get("/who/alice").json() == {"name": "alice"}
        assert client.get("/who/bob").json() == {"name": "bob"}
    by_event = [r for r in records if r["event"] in ("handler", "background")]
    users = {r["user"] for r in by_event}
    assert users == {"alice", "bob"}
    # Every handler/background line carries its own request_id + user.
    for record in by_event:
        assert record["request_id"]
        assert record["path"] == f"/who/{record['user']}"
