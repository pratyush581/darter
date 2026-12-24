from __future__ import annotations

import asyncio

import pytest

from darter.files import MultipartParser
from darter.http import Headers, HTTPServer, Request, Response
from darter.sse import sse_response


def test_multipart_parser_accepts_incremental_chunks() -> None:
    parts: list[dict[str, object]] = []
    current: dict[str, object] = {}

    def on_part(name: str, filename: str | None, content_type: str | None) -> None:
        nonlocal current
        current = {"name": name, "filename": filename, "content_type": content_type, "data": bytearray()}
        parts.append(current)

    def on_data(data: bytes) -> None:
        current["data"].extend(data)  # type: ignore[union-attr]

    def on_end() -> None:
        pass

    body = (
        b'--x\r\ncontent-disposition: form-data; name="file"; filename="a.pdf"\r\n'
        b'content-type: application/pdf\r\n\r\nhello\r\n--x--\r\n'
    )
    parser = MultipartParser("x", on_part, on_data, on_end)
    for offset in range(0, len(body), 5):
        parser.feed(body[offset:offset + 5])
    parser.finish()

    assert parts == [{
        "name": "file",
        "filename": "a.pdf",
        "content_type": "application/pdf",
        "data": bytearray(b"hello"),
    }]


@pytest.mark.asyncio
async def test_sse_keepalive_does_not_cancel_pending_event() -> None:
    async def source():
        await asyncio.sleep(0.02)
        yield "ready"

    request = Request("GET", "/events", "HTTP/1.1", Headers())
    response = sse_response(request, source(), keepalive=0.002)
    chunks = [chunk async for chunk in response.stream]
    wire = b"".join(chunks)

    assert b": keep-alive\n\n" in wire
    assert b"data: ready\n\n" in wire


@pytest.mark.asyncio
async def test_http_head_and_no_content_statuses_suppress_body() -> None:
    class Writer:
        def __init__(self) -> None:
            self.data = bytearray()

        def write(self, data: bytes) -> None:
            self.data.extend(data)

        async def drain(self) -> None:
            pass

    server = HTTPServer(None)
    head_writer = Writer()
    await server._send(
        head_writer,
        Request("HEAD", "/", "HTTP/1.1", Headers()),
        Response(b"hello"),
    )
    assert b"content-length: 5\r\n" in head_writer.data
    assert not head_writer.data.endswith(b"hello")

    no_content_writer = Writer()
    await server._send(
        no_content_writer,
        Request("GET", "/", "HTTP/1.1", Headers()),
        Response(b"invalid", status=204),
    )
    assert not no_content_writer.data.endswith(b"invalid")


# ---------------------------------------------------------------------------
# Regression tests for the compile/CI/perf fix pass. This module uses
# `from __future__ import annotations`, so handler annotations below are
# strings ("Request", "int", ...) exactly as in user code that broke.
# ---------------------------------------------------------------------------

import darter
from darter import Request as DarterRequest
from darter.di import Providers
from darter.runtime import Upstream
from tests.conftest import TestClient


@pytest.mark.asyncio
async def test_annotated_request_injected_under_future_annotations() -> None:
    app = darter.App()

    @app.get("/users/{user_id}")
    async def user(req: DarterRequest, user_id: int, limit: int = 10):
        return {"path": req.path, "user_id": user_id, "limit": limit}

    @app.get("/plain")
    async def plain(request: DarterRequest):
        return {"method": request.method}

    async with TestClient(app) as client:
        response = await client.request("GET", "/users/42?limit=3")
        assert response.json() == {"path": "/users/42", "user_id": 42, "limit": 3}
        response = await client.request("GET", "/plain")
        assert response.json() == {"method": "GET"}


@pytest.mark.asyncio
async def test_sse_handler_params_built_from_user_handler() -> None:
    app = darter.App()

    @app.sse("/events")
    async def events(request: DarterRequest, n: int = 1):
        async def source():
            yield {"n": n, "last": request.last_event_id()}
        return source

    async with TestClient(app) as client:
        response = await client.request(
            "GET", "/events?n=7", headers={"last-event-id": "5"})
        assert response.status == 200
        assert '"n": 7' in response.body.decode()
        assert '"last": "5"' in response.body.decode()


@pytest.mark.asyncio
async def test_access_log_off_by_default_opt_in_and_sampled() -> None:
    for setting, expected in ((None, 0), (True, 2), (0.5, 1)):
        records: list[dict] = []
        kwargs = {} if setting is None else {"access_log": setting}
        app = darter.App(log_sink=records.append, **kwargs)

        @app.get("/ping")
        async def ping():
            return {"ok": True}

        async with TestClient(app) as client:
            await client.request("GET", "/ping")
            await client.request("GET", "/ping")
        access = [r for r in records if r["event"] == "request"]
        assert len(access) == expected, (setting, records)
        if access:
            assert access[0]["status"] == 200
            assert "request_id" in access[0]


@pytest.mark.asyncio
async def test_async_custom_exception_handler_and_coercion() -> None:
    app = darter.App()

    class DomainError(Exception):
        pass

    @app.get("/boom")
    async def boom():
        raise DomainError("nope")

    @app.error(DomainError)
    async def handle(exc: DomainError):
        return 418, {"domain": str(exc)}  # coerced like a handler return

    async with TestClient(app) as client:
        response = await client.request("GET", "/boom")
        assert response.status == 418
        assert response.json() == {"domain": "nope"}


@pytest.mark.asyncio
async def test_registered_options_handler_beats_auto_options() -> None:
    app = darter.App()

    @app.get("/thing")
    async def thing():
        return {"ok": True}

    @app.options("/thing")
    async def thing_options():
        return {"custom": "options"}

    async with TestClient(app) as client:
        response = await client.request("OPTIONS", "/thing")
        assert response.json() == {"custom": "options"}


@pytest.mark.asyncio
async def test_di_override_inherits_provider_scope() -> None:
    class Service:
        pass

    for scope, same_in_request, same_across in (
            ("app", True, True), ("request", True, False),
            ("transient", False, False)):
        providers = Providers()
        providers.register(Service, Service, scope=scope)
        providers.override(Service, Service)
        cache: dict = {}
        first = await providers.resolve(Service, cache)
        second = await providers.resolve(Service, cache)
        third = await providers.resolve(Service, {})
        assert (first is second) is same_in_request, scope
        assert (first is third) is same_across, scope


def test_config_list_optional_and_tuple_validation() -> None:
    from dataclasses import dataclass, field

    import darter.config as dcfg

    @dataclass
    class Cfg:
        features: list[str] = field(default_factory=list)
        ports: tuple[int, ...] = ()
        admin: int | None = None

    cfg = dcfg.validate(
        {"features": ["a"], "ports": [80, 443], "admin": 3}, Cfg)
    assert cfg.features == ["a"] and isinstance(cfg.features, list)
    assert cfg.ports == (80, 443)
    assert cfg.admin == 3
    assert dcfg.validate({}, Cfg).admin is None
    with pytest.raises(dcfg.ConfigError):
        dcfg.validate({"admin": "not-an-int"}, Cfg)


@pytest.mark.asyncio
async def test_upstream_request_and_stream_small_body() -> None:
    app = darter.App()

    @app.get("/small")
    async def small():
        return {"ok": True}

    async with TestClient(app) as client:
        upstream = Upstream(f"http://127.0.0.1:{client.port}", pool_size=2)
        status, _headers, reader = await upstream.request_stream("GET", "/small")
        assert status == 200
        chunks = []
        while True:
            chunk = await reader.read()
            if not chunk:
                break
            chunks.append(chunk)
        await reader.close()
        assert b"".join(chunks) == b'{"ok": true}'

        status, _headers, body = await upstream.request("GET", "/small")
        assert status == 200 and body == b'{"ok": true}'


@pytest.mark.asyncio
async def test_string_annotation_fallbacks() -> None:
    """Annotations get_type_hints cannot resolve: bare "Request" with no
    such name in the handler's globals, and a DI type defined locally."""
    app = darter.App()

    namespace: dict = {}
    exec(  # noqa: S102 - simulating user code with future-annotations
        "async def handler(req: 'Request', n: 'int' = 1):\n"
        "    return {'path': req.path, 'n': n}\n",
        namespace)
    app.route("/exec", methods=("GET",))(namespace["handler"])

    class Database:
        tag = "db"

    app.provide(Database, Database, scope="app")

    @app.get("/db")
    async def with_db(db: Database):  # annotation is the string "Database"
        return {"tag": db.tag}

    async with TestClient(app) as client:
        response = await client.request("GET", "/exec?n=4")
        assert response.json() == {"path": "/exec", "n": 4}
        response = await client.request("GET", "/db")
        assert response.json() == {"tag": "db"}
