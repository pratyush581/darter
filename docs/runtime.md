# Runtime & background

The runtime layer provides structured logging, background tasks, scheduled
jobs, retries, a circuit breaker, off-loop blocking work and a pooled upstream
HTTP client with streaming passthrough.

## Structured logging

```python
app = darter.App(log_level="info")
app.logger.info("started", port=8000, engine="python")
```

Every request logs one JSON line with `request_id`, `method`, `path`, `status`
and `duration_ms`. Levels are `debug`, `info`, `warning`, `error` (or numeric
10/20/30/40); `DARTER_LOG_LEVEL` sets the default. `logger.bind(...)`
returns a child logger with extra fields.

## Background tasks

`app.spawn(coro)` is fire-and-forget. Errors are caught and logged as
`background_task_failed`; `CancelledError` propagates. Tasks are kept on
`app._background` for the process lifetime. When the Rust engine owns the
main loop, `spawn` schedules onto a background asyncio loop thread.

```python
@app.post("/jobs")
async def submit(request):
    app.spawn(write_audit_log(await request.json()))
    return {"accepted": True}
```

## Scheduled jobs

```python
@app.schedule(30)
async def refresh_cache():
    ...
```

The scheduler starts with the server. A failing job is logged
(`scheduled_job_failed`) and keeps its schedule. `app.scheduler.stop()` cancels
the jobs. `start_on(loop)` is used by the Rust engine to start jobs on the
background loop thread safely.

## Retry with backoff and jitter

```python
from darter.runtime import retry

result = await retry(
    call_upstream,
    retries=3,
    backoff=0.1,
    max_backoff=10.0,
    jitter=True,
)
```

`retry` accepts sync or async callables, retries on `exceptions` (by default
`Exception`), doubles the delay up to `max_backoff`, and adds jitter
(`0.5..1.5 × delay`). After the final attempt it re-raises the last error.

## Circuit breaker

```python
from darter.runtime import CircuitBreaker

breaker = CircuitBreaker(failure_threshold=5, reset_timeout=10.0)
result = await breaker.call(call_upstream)
```

The breaker is `closed` until `failure_threshold` consecutive failures, then
`open`. While open, `call()` raises `ServiceUnavailable` immediately. After
`reset_timeout` seconds it becomes `half-open` and lets one call through: a
success closes it, a failure opens it again.

## Off-loop blocking work

```python
from darter.runtime import run_blocking

data = await run_blocking(read_large_file, path)
```

`run_blocking` runs the callable on the default thread executor and awaits
it, so blocking I/O does not stall the event loop.

## Upstream HTTP pool

`Upstream` is a pooled HTTP/1.1 keep-alive client for LLM APIs and other
services. It wraps calls with `retry()` and a `CircuitBreaker`, and supports
streaming passthrough so tokens flow end to end without whole-response
buffering:

```python
from darter.runtime import Upstream

upstream = Upstream(
    "https://api.example.com",
    pool_size=16,
    connect_timeout=10.0,
    breaker=CircuitBreaker(failure_threshold=5, reset_timeout=10.0),
    retry_options={"retries": 2, "backoff": 0.2},
)

status, headers, reader, buffered = await upstream.request(
    "POST", "/v1/chat", body=payload, headers={"content-type": "application/json"})
```

`request()` returns `(status, headers, body_reader, buffered)`. Small bodies
(up to 256 KiB with `Content-Length`) are returned in `buffered` with
`body_reader=None`; larger or chunked bodies return a reader. Always drain or
close the reader so the connection returns to the pool:

```python
body = bytearray(buffered)
if reader is not None:
    while chunk := await reader.read():
        body.extend(chunk)
    await reader.close()
```

For SSE/LLM token streaming use `request_stream()`, which returns
`(status, headers, reader)` and yields upstream chunks as they arrive:

```python
status, headers, reader = await upstream.request_stream("POST", "/v1/chat", ...)
async for chunk in sse_response(request, read_chunks(reader)):
    ...
```

The pool is an `asyncio.Queue` capped at `pool_size`; when the pool is full
the connection is closed instead of growing without bound. `https://` base
URLs use the asyncio default TLS context.

`Upstream` does not currently implement per-host pool limits beyond
`pool_size`; see [Project status](status.md).
