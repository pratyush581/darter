import asyncio
import time

import darter
from darter.errors import ServiceUnavailable
from darter.runtime import (CircuitBreaker, Shedder, Upstream, retry, run_blocking)
from darter.sessions import SessionStore
from tests.conftest import TestClient


async def test_retry_with_backoff_and_jitter():
    calls = {"n": 0}

    async def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("nope")
        return "ok"

    result = await retry(flaky, retries=5, backoff=0.001)
    assert result == "ok" and calls["n"] == 3

    async def always_fails():
        raise ValueError("dead")

    try:
        await retry(always_fails, retries=2, backoff=0.001)
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError")


async def test_circuit_breaker_opens():
    breaker = CircuitBreaker(failure_threshold=2, reset_timeout=60.0)

    async def fails():
        raise RuntimeError("upstream dead")

    for _ in range(2):
        try:
            await breaker.call(fails)
        except RuntimeError:
            pass
    assert breaker.state == "open"
    try:
        await breaker.call(fails)
    except ServiceUnavailable:
        pass
    else:
        raise AssertionError("breaker should refuse calls while open")


async def test_run_blocking_off_loop():
    def blocking(seconds: float) -> str:
        time.sleep(seconds)
        return "done"

    start = time.monotonic()
    first, second = await asyncio.gather(
        run_blocking(blocking, 0.2), run_blocking(blocking, 0.2))
    elapsed = time.monotonic() - start
    assert first == second == "done"
    assert elapsed < 0.4  # ran in parallel on worker threads


async def test_scheduler_runs_jobs():
    app = darter.App()
    ran: list[int] = []

    @app.schedule(0.05)
    async def tick():
        ran.append(1)

    async with TestClient(app) as client:
        await asyncio.sleep(0.2)
        assert len(ran) >= 2


async def test_shedder_tiers():
    shedder = Shedder(soft_limit=10, hard_limit=20, queue_ttl=0.05)
    for _ in range(10):
        assert await shedder.admit()
    assert shedder.level == 1  # degraded (soft limit reached)
    for _ in range(10):
        assert await shedder.admit()
    assert shedder.level == 2  # minimal (hard limit reached)
    assert not await shedder.admit()  # hard limit: immediate 503
    for _ in range(21):
        shedder.release()
    assert shedder.level == 0 and await shedder.admit()


async def test_shedder_ttl_queue_times_out():
    shedder = Shedder(soft_limit=1, hard_limit=1, queue_ttl=0.05)
    assert await shedder.admit()  # fills the hard limit
    start = time.monotonic()
    assert not await shedder.admit()  # queued past the TTL, then shed
    assert time.monotonic() - start >= 0.05
    assert shedder.level == 2


async def test_shedder_ttl_queue_admits_on_release():
    shedder = Shedder(soft_limit=1, hard_limit=1, queue_ttl=2.0)
    assert await shedder.admit()

    async def free_soon():
        await asyncio.sleep(0.05)
        shedder.release()

    asyncio.get_running_loop().create_task(free_soon())
    assert await shedder.admit()  # admitted when the slot freed inside the TTL
    assert shedder.level == 1


async def test_session_store_replay_and_trim():
    store = SessionStore()
    store.append("s", "message", "a")
    store.append("s", "message", "b")
    store.append("s", "message", "c")
    replayed = [e.data for e in store.events("s", after_seq=1)]
    assert replayed == ["b", "c"]
    assert store.trim_before("s", 2) == 2
    assert [e.data for e in store.events("s")] == ["c"]
    assert store.last_seq("s") == 3


async def test_upstream_pooled_client_against_darter():
    """The Upstream client talks HTTP/1.1 to a real darter server and
    streams the response."""
    app = darter.App()

    @app.get("/hello")
    async def hello():
        async def source():
            for chunk in (b"stream-", b"ed"):
                yield chunk
        return darter.Response.stream(source, content_type="text/plain")

    async with TestClient(app) as client:
        upstream = Upstream(f"http://127.0.0.1:{client.port}", pool_size=2)
        status, headers, reader = await upstream.request_stream("GET", "/hello")
        assert status == 200
        chunks = []
        while True:
            chunk = await reader.read()
            if not chunk:
                break
            chunks.append(chunk)
        assert b"".join(chunks) == b"stream-ed"

        # The buffered request API also returns any remaining stream reader.
        status, headers, body_reader, buffered = await upstream.request("GET", "/hello")
        assert status == 200
        body = bytearray(buffered)
        if body_reader is not None:
            while chunk := await body_reader.read():
                body.extend(chunk)
        assert body == b"stream-ed"
