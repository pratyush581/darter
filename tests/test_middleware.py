"""Built-in middleware: request-id, gzip, rate limiting."""

from __future__ import annotations

import gzip
import json

import darter
from darter import Response
from darter.testing import TestClient


def test_request_id_honored_generated_and_on_errors() -> None:
    records: list[dict] = []
    app = darter.App(docs=False, log_sink=records.append)
    app.add_request_id()

    @app.get("/")
    async def index(request):
        app.logger.info("handler_log")
        return {"request_id": request.state["request_id"]}

    @app.get("/boom")
    async def boom():
        raise darter.BadRequest("nope")

    with TestClient(app) as client:
        resp = client.get("/", headers={"x-request-id": "trace-123"})
        assert resp.headers["x-request-id"] == "trace-123"
        assert resp.json() == {"request_id": "trace-123"}
        # Log context bound to the honored id.
        assert any(r.get("event") == "handler_log"
                   and r.get("request_id") == "trace-123"
                   for r in records)

        generated = client.get("/")
        assert generated.headers["x-request-id"]
        assert generated.json()["request_id"] == \
            generated.headers["x-request-id"]

        invalid = client.get("/", headers={"x-request-id": "has space"})
        assert invalid.headers["x-request-id"] != "has space"

        error = client.get("/boom", headers={"x-request-id": "err-1"})
        assert error.status_code == 400
        assert error.headers["x-request-id"] == "err-1"


def test_gzip_threshold_types_and_vary() -> None:
    app = darter.App(docs=False)
    app.add_gzip(minimum_size=100)

    @app.get("/big")
    async def big():
        return {"data": "x" * 500}

    @app.get("/small")
    async def small():
        return {"data": "x"}

    @app.get("/binary")
    async def binary():
        return Response(b"\x00" * 500,
                        content_type="application/octet-stream")

    with TestClient(app) as client:
        resp = client.get("/big", headers={"accept-encoding": "gzip"})
        assert resp.headers["content-encoding"] == "gzip"
        assert "Accept-Encoding" in resp.headers["vary"]
        assert json.loads(gzip.decompress(resp.content)) == \
            {"data": "x" * 500}

        plain = client.get("/big")
        assert "content-encoding" not in plain.headers
        assert "Accept-Encoding" in plain.headers["vary"]  # cache key
        assert plain.json() == {"data": "x" * 500}

        refused = client.get("/big",
                             headers={"accept-encoding": "gzip;q=0"})
        assert "content-encoding" not in refused.headers

        small_resp = client.get("/small",
                                headers={"accept-encoding": "gzip"})
        assert "content-encoding" not in small_resp.headers

        binary_resp = client.get("/binary",
                                 headers={"accept-encoding": "gzip"})
        assert "content-encoding" not in binary_resp.headers
        assert binary_resp.content == b"\x00" * 500


def test_gzip_stream_and_sse_excluded() -> None:
    app = darter.App(docs=False)
    app.add_gzip(minimum_size=100)

    @app.get("/stream")
    async def stream():
        async def chunks():
            for _ in range(10):
                yield b"y" * 50
        return Response.stream(chunks(), content_type="text/plain")

    @app.sse("/events")
    async def events():
        async def source():
            yield darter.SSEEvent(data="x" * 500)
        return source()

    with TestClient(app) as client:
        resp = client.get("/stream", headers={"accept-encoding": "gzip"})
        assert resp.headers["content-encoding"] == "gzip"
        assert gzip.decompress(resp.content) == b"y" * 500

        sse = client.get("/events", headers={"accept-encoding": "gzip"})
        assert "content-encoding" not in sse.headers
        assert b"x" * 500 in sse.content


def test_rate_limit_429_problem_and_headers() -> None:
    app = darter.App(docs=False)
    app.add_rate_limit(limit=2, window=60)

    @app.get("/")
    async def index():
        return {"ok": True}

    with TestClient(app) as client:
        first = client.get("/")
        assert first.status_code == 200
        assert first.headers["x-ratelimit-limit"] == "2"
        assert first.headers["x-ratelimit-remaining"] == "1"
        assert client.get("/").status_code == 200
        limited = client.get("/")
        assert limited.status_code == 429
        assert limited.headers["content-type"] == \
            "application/problem+json"
        assert int(limited.headers["retry-after"]) >= 1
        body = limited.json()
        assert body["status"] == 429
        assert body["retry_after"] >= 1


def test_rate_limit_key_by_header_and_health_excluded() -> None:
    app = darter.App(docs=False)
    app.add_rate_limit(limit=1, window=60, key="x-api-key")
    app.add_readiness_check("db", lambda: True)

    @app.get("/")
    async def index():
        return {"ok": True}

    @app.get("/readyz-check")
    async def readyz_check():
        return {"ok": True}

    with TestClient(app) as client:
        assert client.get(
            "/", headers={"x-api-key": "a"}).status_code == 200
        assert client.get(
            "/", headers={"x-api-key": "a"}).status_code == 429
        # Different key, different bucket.
        assert client.get(
            "/", headers={"x-api-key": "b"}).status_code == 200
        # Readiness is never throttled.
        for _ in range(3):
            assert client.get("/readyz").status_code == 200


def test_rate_limit_refills() -> None:
    app = darter.App(docs=False)
    limiter = app.add_rate_limit(limit=10, window=1.0, burst=1)

    @app.get("/")
    async def index():
        return {"ok": True}

    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        assert client.get("/").status_code == 429
        # Simulate time passing in the bucket instead of sleeping.
        for bucket in limiter._buckets.values():
            bucket[1] -= 1.0
        assert client.get("/").status_code == 200


def test_middleware_order_outermost_first() -> None:
    order: list[str] = []
    app = darter.App(docs=False)

    def make(name: str):
        async def mw(request, next_call):
            order.append(f"{name}-in")
            response = await next_call()
            order.append(f"{name}-out")
            return response
        return mw

    app.add_middleware(make("first"))
    app.add_middleware(make("second"))

    @app.get("/")
    async def index():
        order.append("handler")
        return {"ok": True}

    with TestClient(app) as client:
        assert client.get("/").status_code == 200
    assert order == ["first-in", "second-in", "handler",
                     "second-out", "first-out"]
