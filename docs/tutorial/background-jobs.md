# Background jobs and resilience

Not everything belongs in the request/response cycle: sending email, periodic cleanup, calling a flaky upstream API.
Darter gives you fire-and-forget tasks, scheduled jobs, retries, a circuit breaker, a pooled HTTP client, and a way to run blocking code off the event loop.

!!! tip "What this means"
    The handler replies immediately while work continues in the background, and calls to other services get retries and failure isolation instead of taking your app down with them.

!!! warning "Import path matters"
    Only `app.spawn` and `@app.schedule` live on the app. `retry`, `CircuitBreaker`, `Upstream`, and `run_blocking` are **not** top-level `darter.*` names — import them from `darter.runtime`.

## Fire-and-forget: `app.spawn`

```python
import darter
from darter.runtime import CircuitBreaker, retry, run_blocking

app = darter.App()

app.spawn(send_email(user_id))                 # coroutine object
```

Pass a **coroutine object** (the result of calling an `async def`). It runs in the background; exceptions are logged as `background_task_failed`, never raised to the caller. There is no cancellation or shutdown management — if the process exits, pending tasks are lost.

## Periodic jobs: `@app.schedule`

```python
@app.schedule(60)
async def cleanup(): ...
```

The job is a zero-argument sync or async function. It first runs **after** `seconds` (sleep-then-run), then every `seconds` plus however long the job itself took — expect drift, not clock alignment. Errors are logged as `scheduled_job_failed` and the schedule continues. Jobs start when the app serves; `await app.scheduler.stop()` halts them. Each worker process runs its own scheduler, so with `workers>1` a job runs once per worker unless you guard it yourself.

## Retries: `retry`

```python
result = await retry(fetch, url, retries=5, backoff=0.001)
```

Note the shape: `retry` takes the **callable** plus its arguments, not a coroutine object — the opposite of `app.spawn`. The callable may be sync or async.

| Option | Default | Meaning |
|---|---|---|
| `retries` | `3` | Retries after the first attempt — so `3` means up to **4 attempts** |
| `backoff` | `0.1` | First delay in seconds; doubles each retry |
| `max_backoff` | `10.0` | Cap on the delay |
| `jitter` | `True` | Randomise each delay (multiplies by `0.5 + random()`) |
| `exceptions` | `(Exception,)` | Only these exception types are retried |

The last error is re-raised when attempts run out.

## Circuit breaker: `CircuitBreaker`

When an upstream is down, retrying every request makes things worse. A circuit breaker fails fast instead:

```python
breaker = CircuitBreaker(failure_threshold=2, reset_timeout=60.0)
value = await breaker.call(fetch, url)         # ServiceUnavailable when open
```

After `failure_threshold` consecutive failures the breaker opens (`breaker.state == "open"`) and calls raise `darter.ServiceUnavailable` (503) immediately. After `reset_timeout` seconds it goes half-open: the next success closes it and resets the count; the next failure re-opens it. Any exception counts as a failure; a success resets the counter. Note that half-open admits every concurrent call, not a single probe — under load, several requests will test the upstream at once.

## Calling other services: `Upstream`

`Upstream` is a pooled HTTP client with a breaker and retries built in:

```python
from darter.runtime import Upstream
upstream = Upstream("https://api.example.com/v1", pool_size=2)
status, headers, body = await upstream.request("GET", "/hello")
status, headers, reader = await upstream.request_stream(
    "POST", "/chat", body=b'{"prompt": "hi"}',
    headers={"content-type": "application/json"})
while chunk := await reader.read():
    ...                       # stream tokens through
await reader.close()
```

| Option | Default | Meaning |
|---|---|---|
| `pool_size` | `16` | Connections kept in the pool |
| `connect_timeout` | `10.0` | Seconds to establish a connection |
| `breaker` | Own `CircuitBreaker()` | Pass yours to share state |
| `retry_options` | `{"retries": 2, "backoff": 0.2}` | Passed through to `retry` |

A path in `base_url` prefixes every request path. `request(...)` returns `(status, headers, body)` with lower-cased header keys; its `timeout` (default 120s) bounds the whole call including retries. `request_stream(...)` has no timeout parameter, and its reader must be read to `b""` and `await reader.close()`-d to return the connection to the pool (`reader.abort()` discards it). Request bodies are `bytes` only — encode JSON yourself.

!!! warning "Retries apply to POST too"
    `Upstream` retries every method, including non-idempotent `POST`s. If a retried request could double-charge or double-create, pass `retry_options={"retries": 0}` or make the endpoint idempotent.

## Blocking code: `run_blocking`

```python
data = await run_blocking(cpu_heavy, payload)
```

Runs a sync callable in the default thread-pool executor so it does not stall the event loop. Like `retry`, it takes the callable plus arguments.

## Common mistakes

- **`darter.retry(...)`** — it does not exist at top level; `from darter.runtime import retry`.
- **Mixing up the shapes:** `app.spawn(coro())` takes a coroutine object; `retry(func, ...)` and `run_blocking(func, ...)` take the callable itself.
- **Reading `retries=3` as three attempts.** It is three retries, four attempts total.
- **Expecting scheduled jobs to run once across workers.** They run per worker process.
- **Leaking streamed upstream connections** by not draining and closing the reader.
