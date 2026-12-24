"""Phase 5B kernel: token bucket, idempotency, cache.

Python fallback is tested deterministically with fake clocks; the
Rust backend is tested for the same observable semantics when the
wheel is installed (skipped otherwise, never silently)."""

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

import darter
from darter.http import Headers, Request, Response
from darter.kernel import (
    IdempotencyMiddleware,
    IdempotencyStore,
    TokenBucketMiddleware,
    TokenBucketRateLimiter,
    api_key_key,
    cache,
    composite_key,
    kernel_backend,
    tenant_key,
    user_key,
)
from darter.testing import TestClient

RUST = kernel_backend() == "rust"
needs_rust = pytest.mark.skipif(not RUST, reason="darter._core not built")


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def make_request(method: str = "GET", path: str = "/x",
                 headers: dict | None = None, body: bytes = b"",
                 ip: str = "1.2.3.4") -> Request:
    request = Request(method, path, "HTTP/1.1",
                      Headers(list((headers or {}).items())),
                      body=body, client_addr=(ip, 1234))
    return request


def ok_next(counter: list | None = None, status: int = 200,
            body: bytes = b'{"ok":true}'):
    async def next_call() -> Response:
        if counter is not None:
            counter.append(1)
        return Response(body, status=status,
                        content_type="application/json")
    return next_call


# -- token bucket -----------------------------------------------------------

def test_bucket_burst_refill_retry_after_python() -> None:
    clock = FakeClock()
    limiter = TokenBucketRateLimiter(2, window=10, burst=3,
                                     backend="python", clock=clock)
    assert [limiter.try_acquire("k").remaining for _ in range(3)] == [2, 1, 0]
    denied = limiter.try_acquire("k")
    assert not denied.allowed
    assert denied.retry_after == pytest.approx(5.0)  # 2 per 10s
    clock.now += 5
    assert limiter.try_acquire("k").allowed
    # Refill caps at burst, not beyond.
    clock.now += 10_000
    assert limiter.try_acquire("k", cost=3).allowed
    assert not limiter.try_acquire("k").allowed
    metrics = limiter.metrics()
    assert metrics["allowed"] == 5 and metrics["rejected"] == 2


def test_bucket_bounded_under_key_churn() -> None:
    limiter = TokenBucketRateLimiter(1, window=3600, max_keys=64,
                                     backend="python")
    for i in range(5000):
        limiter.try_acquire(f"spoofed-{i}")
    assert len(limiter) <= 64
    assert limiter.metrics()["evicted"] > 0


def test_bucket_concurrent_spend_never_overshoots() -> None:
    limiter = TokenBucketRateLimiter(100, window=3600, backend="python")
    allowed: list[int] = []

    def worker() -> None:
        allowed.append(sum(
            limiter.try_acquire("hot").allowed for _ in range(50)))

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(allowed) == 100


@needs_rust
def test_bucket_rust_backend_same_semantics() -> None:
    limiter = TokenBucketRateLimiter(2, window=60, burst=2, backend="rust")
    assert limiter.backend == "rust"
    assert limiter.try_acquire("k").allowed
    assert limiter.try_acquire("k").remaining == 0
    denied = limiter.try_acquire("k")
    assert not denied.allowed and denied.retry_after > 0
    for i in range(2000):
        limiter.try_acquire(f"churn-{i}")
    assert len(limiter) <= 10_000
    assert limiter.metrics()["rejected"] == 1


def test_backend_rust_without_wheel_is_loud() -> None:
    if RUST:
        pytest.skip("wheel installed")
    with pytest.raises(RuntimeError):
        TokenBucketRateLimiter(1, backend="rust")


async def test_rate_limit_middleware_headers_and_429() -> None:
    clock = FakeClock()
    mw = TokenBucketMiddleware(2, window=60, key=api_key_key(),
                               backend="python", clock=clock)
    request = make_request(headers={"x-api-key": "secret-1"})
    first = await mw(request, ok_next())
    assert first.header("ratelimit-limit") == "2"
    assert first.header("ratelimit-remaining") == "1"
    assert first.header("x-ratelimit-remaining") == "1"
    await mw(request, ok_next())
    denied = await mw(request, ok_next())
    assert denied.status == 429
    assert denied.header("retry-after") == "30"
    body = json.loads(denied.body)
    assert body["status"] == 429 and body["retry_after"] == 30
    # Different API key: different bucket. No key: IP bucket.
    other = make_request(headers={"x-api-key": "secret-2"})
    assert (await mw(other, ok_next())).status == 200
    anon = make_request()
    assert (await mw(anon, ok_next())).status == 200
    # Health paths bypass.
    health = make_request(path="/healthz",
                          headers={"x-api-key": "secret-1"})
    assert (await mw(health, ok_next())).status == 200
    assert mw.metrics()["rejected"] == 1


async def test_rate_limit_extractors_tenant_user_composite() -> None:
    mw = TokenBucketMiddleware(
        1, window=60, backend="python",
        key=[composite_key(tenant_key(), user_key()), tenant_key()])
    request = make_request(headers={"x-tenant-id": "t1",
                                    "x-user-id": "u1"})
    assert (await mw(request, ok_next())).status == 200
    assert (await mw(request, ok_next())).status == 429
    # Same tenant, different user: composite key differs.
    other_user = make_request(headers={"x-tenant-id": "t1",
                                       "x-user-id": "u2"})
    assert (await mw(other_user, ok_next())).status == 200
    # state beats header (auth-set identity).
    stated = make_request(headers={"x-tenant-id": "t1",
                                   "x-user-id": "u1"})
    stated.state["user_id"] = "u9"
    assert (await mw(stated, ok_next())).status == 200


# -- idempotency ------------------------------------------------------------

async def test_idempotency_replay_and_mismatch() -> None:
    mw = IdempotencyMiddleware(backend="python")
    counter: list = []
    request = make_request("POST", "/pay",
                           {"idempotency-key": "abc",
                            "content-type": "application/json"},
                           body=b'{"amount":10}')
    first = await mw(request, ok_next(counter, status=201))
    assert first.status == 201
    assert first.header("idempotency-replayed") == "false"
    assert first.header("idempotency-stored") == "true"
    replay = await mw(request, ok_next(counter, status=201))
    assert replay.status == 201 and replay.body == first.body
    assert replay.header("idempotency-replayed") == "true"
    assert len(counter) == 1  # handler ran once
    changed = make_request("POST", "/pay",
                           {"idempotency-key": "abc",
                            "content-type": "application/json"},
                           body=b'{"amount":11}')
    mismatch = await mw(changed, ok_next(counter))
    assert mismatch.status == 422
    assert len(counter) == 1
    metrics = mw.metrics()
    assert metrics["stored"] == 1 and metrics["replayed"] == 1
    assert metrics["mismatch"] == 1


async def test_idempotency_scope_isolates_clients() -> None:
    mw = IdempotencyMiddleware(backend="python")
    counter: list = []
    for api_key in ("key-a", "key-b"):
        request = make_request(
            "POST", "/pay",
            {"idempotency-key": "same", "x-api-key": api_key}, body=b"{}")
        response = await mw(request, ok_next(counter))
        assert response.header("idempotency-replayed") == "false"
    assert len(counter) == 2


async def test_idempotency_single_flight_wait_and_conflict() -> None:
    mw = IdempotencyMiddleware(backend="python", wait_timeout=5)
    counter: list = []
    started = asyncio.Event()

    async def slow_next() -> Response:
        counter.append(1)
        started.set()
        await asyncio.sleep(0.1)
        return Response.json({"n": len(counter)}, status=201)

    def req() -> Request:
        return make_request("POST", "/pay",
                            {"idempotency-key": "flight"}, body=b"{}")

    leader = asyncio.ensure_future(mw(req(), slow_next))
    await started.wait()
    waiter = asyncio.ensure_future(mw(req(), slow_next))
    first, second = await asyncio.gather(leader, waiter)
    assert len(counter) == 1
    assert first.body == second.body
    assert second.header("idempotency-replayed") == "true"

    conflict_mw = IdempotencyMiddleware(backend="python",
                                        in_flight="conflict")
    started.clear()
    counter.clear()
    leader = asyncio.ensure_future(conflict_mw(req(), slow_next))
    await started.wait()
    conflict = await conflict_mw(req(), slow_next)
    assert conflict.status == 409
    assert conflict.header("retry-after") == "1"
    await leader
    assert len(counter) == 1


async def test_idempotency_failures_not_stored() -> None:
    mw = IdempotencyMiddleware(backend="python")
    counter: list = []

    def req() -> Request:
        return make_request("POST", "/pay",
                            {"idempotency-key": "retry-me"}, body=b"{}")

    async def boom() -> Response:
        counter.append(1)
        raise RuntimeError("downstream down")

    with pytest.raises(RuntimeError):
        await mw(req(), boom)
    # 5xx not stored either; the next attempt executes again.
    assert (await mw(req(), ok_next(counter, status=503))).status == 503
    ok = await mw(req(), ok_next(counter, status=201))
    assert ok.header("idempotency-stored") == "true"
    replay = await mw(req(), ok_next(counter, status=201))
    assert replay.header("idempotency-replayed") == "true"
    assert len(counter) == 3


async def test_idempotency_required_invalid_and_ttl() -> None:
    clock = FakeClock()
    mw = IdempotencyMiddleware(ttl=10, required=True, backend="python",
                               clock=clock)
    missing = await mw(make_request("POST", "/pay", body=b"{}"),
                       ok_next())
    assert missing.status == 400
    invalid = await mw(make_request(
        "POST", "/pay", {"idempotency-key": "has space"}, body=b"{}"),
        ok_next())
    assert invalid.status == 400
    counter: list = []
    request = make_request("POST", "/pay",
                           {"idempotency-key": "k"}, body=b"{}")
    await mw(request, ok_next(counter))
    clock.now += 11  # past TTL: key reusable, handler re-executes
    again = await mw(request, ok_next(counter))
    assert again.header("idempotency-replayed") == "false"
    assert len(counter) == 2
    # GETs are untouched even when required.
    assert (await mw(make_request("GET", "/pay"), ok_next())).status == 200


def test_idempotency_store_bounded() -> None:
    store = IdempotencyStore(max_entries=8, backend="python")
    for i in range(100):
        outcome, _ = store.begin(f"k{i}", "fp")
        assert outcome == "leader"
        assert store.complete(f"k{i}", "fp", 200, [], b"ok")
    assert store.metrics()["entries"] <= 8
    assert store.metrics()["evicted"] > 0


@needs_rust
async def test_idempotency_rust_backend() -> None:
    mw = IdempotencyMiddleware(backend="rust")
    assert mw.backend == "rust"
    counter: list = []
    request = make_request("POST", "/pay",
                           {"idempotency-key": "rust-1"}, body=b"{}")
    await mw(request, ok_next(counter, status=201))
    replay = await mw(request, ok_next(counter, status=201))
    assert replay.header("idempotency-replayed") == "true"
    assert len(counter) == 1


# -- cache ------------------------------------------------------------------

async def test_cache_async_single_flight_and_ttl() -> None:
    clock = FakeClock()
    calls: list = []

    @cache(ttl=10, backend="python", clock=clock)
    async def compute(x: int) -> int:
        calls.append(x)
        await asyncio.sleep(0.05)
        return x * 2

    results = await asyncio.gather(*(compute(21) for _ in range(10)))
    assert results == [42] * 10
    assert calls == [21]  # one execution for ten callers
    assert await compute(21) == 42 and calls == [21]
    clock.now += 11
    assert await compute(21) == 42 and calls == [21, 21]
    info = compute.cache_info()
    assert info["hits"] >= 1 and info["single_flight_waits"] == 9


def test_cache_sync_lru_bound_and_exceptions() -> None:
    calls: list = []

    @cache(ttl=60, max_entries=2, backend="python")
    def compute(x: int) -> int:
        calls.append(x)
        if x < 0:
            raise ValueError("nope")
        return x

    assert compute(1) == compute(1) == 1
    compute(2)
    compute(3)  # evicts 1 (LRU)
    compute(1)
    assert calls == [1, 2, 3, 1]
    assert compute.cache_info()["entries"] == 2
    for _ in range(2):
        with pytest.raises(ValueError):
            compute(-1)
    assert calls.count(-1) == 2  # exceptions never cached
    compute.cache_clear()
    assert compute.cache_info()["entries"] == 0


async def test_cache_swr_serves_stale_then_refreshes() -> None:
    clock = FakeClock()
    calls: list = []

    @cache(ttl=10, swr=100, backend="python", clock=clock)
    async def value() -> int:
        calls.append(1)
        return len(calls)

    assert await value() == 1
    clock.now += 15  # stale, inside SWR window
    assert await value() == 1  # stale served immediately
    await asyncio.sleep(0.05)  # background refresh lands
    assert await value() == 2
    assert value.cache_info()["stale_hits"] >= 1
    assert value.cache_info()["refreshes"] == 1


async def test_cache_handler_mode_headers_and_vary() -> None:
    calls: list = []

    @cache(ttl=60, vary=("accept-language",), backend="python")
    async def report(request: Request) -> Response:
        calls.append(request.headers.get("accept-language"))
        return Response.json({"lang": calls[-1]})

    english = make_request(headers={"accept-language": "en"})
    first = await report(english)
    assert first.header("x-cache") == "MISS"
    assert "private" in (first.header("cache-control") or "")
    second = await report(english)
    assert second.header("x-cache") == "HIT"
    assert second.body == first.body
    french = make_request(headers={"accept-language": "fr"})
    assert (await report(french)).header("x-cache") == "MISS"
    assert calls == ["en", "fr"]
    # Mutating a hit must not poison the cached copy.
    second.headers.append(("x-poison", "1"))
    third = await report(english)
    assert third.header("x-poison") is None
    # Non-GET bypasses.
    post = make_request("POST", headers={"accept-language": "en"})
    assert (await report(post)).header("x-cache") is None


@needs_rust
async def test_cache_rust_backend() -> None:
    calls: list = []

    @cache(ttl=60, backend="rust")
    async def compute(x: int) -> int:
        calls.append(x)
        return x + 1

    assert compute.cache_backend == "rust"
    assert await compute(1) == 2
    assert await compute(1) == 2
    assert calls == [1]


# -- app integration ---------------------------------------------------------

def test_kernel_middleware_in_real_app() -> None:
    app = darter.App(docs=False)
    app.add_middleware(TokenBucketMiddleware(100, window=60,
                                             key=api_key_key()))
    app.add_middleware(IdempotencyMiddleware())
    counter: list = []

    @app.post("/pay")
    async def pay(request):
        counter.append(1)
        return darter.Response.json({"n": len(counter)}, status=201)

    @app.get("/report")
    @cache(ttl=60)
    async def report(request):
        return {"at": time.time()}

    with TestClient(app) as client:
        headers = {"idempotency-key": "order-1", "x-api-key": "k1"}
        first = client.post("/pay", json={"amount": 10}, headers=headers)
        assert first.status_code == 201
        assert first.headers["ratelimit-limit"] == "100"
        replay = client.post("/pay", json={"amount": 10}, headers=headers)
        assert replay.status_code == 201
        assert replay.headers["idempotency-replayed"] == "true"
        assert replay.json() == first.json() == {"n": 1}
        mismatch = client.post("/pay", json={"amount": 99},
                               headers=headers)
        assert mismatch.status_code == 422
        assert client.get("/report").headers["x-cache"] == "MISS"
        assert client.get("/report").headers["x-cache"] == "HIT"
