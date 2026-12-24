# Background jobs and resilience

Not everything belongs in the request/response cycle: sending email, periodic cleanup, calling a flaky upstream API.
Darter gives you fire-and-forget tasks, scheduled jobs, retries, a circuit breaker, a pooled HTTP client, and a way to run blocking code off the event loop.

!!! tip "What this means"
    The handler replies immediately while work continues in the background, and calls to other services get retries and failure isolation instead of taking your app down with them.

!!! warning "Import path matters"
    Only `app.spawn` and `@app.schedule` live on the app. `retry`, `CircuitBreaker`, `Upstream`, and `run_blocking` are **not** top-level `darter.*` names — import them from `darter.runtime`.

## Which tool do I use?

These five get confused because they all sound like "background". They solve
different problems:

| I want to… | Use | Example |
|---|---|---|
| Reply now, do one thing after (send email, write audit log) | `app.spawn(coro)` | `app.spawn(send_email(user_id))` |
| Run something every N seconds (cleanup, cache refresh) | `@app.schedule(seconds)` | `@app.schedule(60)` |
| Retry a flaky call a few times with growing delays | `retry(func, ...)` | `await retry(fetch, url, retries=5)` |
| Stop hammering a service that is down; fail fast instead | `CircuitBreaker` | `await breaker.call(fetch, url)` |
| Call another HTTP service with pooling + retry + breaker built in | `Upstream` | `await upstream.request("GET", "/hello")` |
| Run CPU-heavy / blocking sync code without freezing the app | `run_blocking(func, ...)` | `await run_blocking(cpu_heavy, payload)` |

```mermaid
flowchart TD
    A[Work to do] --> B{Must the caller<br/>wait for the result?}
    B -->|no, one-off| S[app.spawn]
    B -->|no, recurring| SC["@app.schedule"]
    B -->|yes| C{What makes it hard?}
    C -->|flaky, may succeed on retry| R[retry]
    C -->|dependency is down, fail fast| CB[CircuitBreaker<br/>often wrapping retry]
    C -->|it is an HTTP call| U[Upstream<br/>retry + breaker included]
    C -->|blocking / CPU-heavy sync code| RB[run_blocking]
```

**Lifecycle, honestly:** all of this is in-process. Spawned and scheduled
work dies with the process (deploy, crash, `SIGKILL`) — nothing here is
persisted or replayed. When work must survive a restart, use the durable
SQLite job queue in `darter.jobs` (`JobQueue`/`JobWorker`: leases,
retries with backoff, dead letters — see
[pagination, jobs, webhooks & storage](pagination-jobs-webhooks-storage.md));
it is single-host (SQLite file, not NFS/cross-host). For the in-process
tools on this page there is no cross-worker coordination, and no
"run exactly once" guarantee. If losing the job would lose money or data,
you need a real queue (Celery/RQ/Arq + Redis, or a database outbox table);
Darter's tools are for work that is safe to lose or redo.

## Fire-and-forget: `app.spawn`

```python
import darter
from darter.runtime import CircuitBreaker, retry, run_blocking

app = darter.App()

app.spawn(send_email(user_id))                 # coroutine object
```

Pass a **coroutine object** (the result of calling an `async def`) — note
the parentheses: `app.spawn(send_email(user_id))`, not
`app.spawn(send_email)`. It runs in the background; the handler replies
without waiting. Exceptions are logged as `background_task_failed`, never
raised to the caller (nobody is listening anymore — check your logs).
`spawn` returns the underlying task/future if you want to keep a handle,
but there is no cancellation or shutdown management — if the process exits,
pending tasks are lost, and graceful drain does not wait for them. A
complete, runnable shape:

```python
@app.post("/signup")
async def signup(request):
    user = await create_user(await request.json())
    app.spawn(send_welcome_email(user.id))   # reply does not wait for SMTP
    return 201, {"id": user.id}
```

Spawned inside a request, the task inherits the request's log context
(`request_id` and anything you bound) — see [Logging](logging.md).

## Periodic jobs: `@app.schedule`

```python
@app.schedule(60)
async def cleanup(): ...
```

The job is a zero-argument sync or async function. It first runs **after**
`seconds` (sleep-then-run — `@app.schedule(60)` does *not* run at startup),
then every `seconds` plus however long the job itself took — expect drift,
not clock alignment, and no cron-style "at 03:00" (compute the delay
yourself, or use a real scheduler). One run never overlaps itself: the next
sleep starts after the job finishes. Errors are logged as
`scheduled_job_failed` and the schedule continues — a crashing job retries
next interval, it does not kill the app. Jobs start when the app serves;
`await app.scheduler.stop()` halts them.

!!! warning "Once per worker, not once per app"
    Each worker process runs its own scheduler, so with `workers=4` a job
    runs **four times** per interval unless you guard it (a database lock, a
    "last run" row, or running the job in a separate single process).
    Idempotent jobs (safe to run twice) are the easy answer.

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

The last error is re-raised when attempts run out — `retry` never swallows
the final failure, so wrap it if you want a fallback:

```python
try:
    result = await retry(fetch, url, retries=5, backoff=0.5)
except Exception:
    result = cached_value          # your fallback, your choice
```

Retry only what can succeed next time: pass
`exceptions=(ConnectionError, TimeoutError)` so a programming error or a
`400` from the upstream fails immediately instead of five times. And never
blindly retry a non-idempotent operation (a payment `POST` that may have
landed) — retrying can double-charge; make the operation idempotent first
(an idempotency key the server dedupes on).

## Circuit breaker: `CircuitBreaker`

When an upstream is down, retrying every request makes things worse. A circuit breaker fails fast instead:

```python
breaker = CircuitBreaker(failure_threshold=2, reset_timeout=60.0)
value = await breaker.call(fetch, url)         # ServiceUnavailable when open
```

After `failure_threshold` consecutive failures the breaker opens
(`breaker.state == "open"`) and calls raise `darter.ServiceUnavailable`
(503) immediately, without touching the upstream. After `reset_timeout`
seconds it goes half-open: the next success closes it and resets the count;
the next failure re-opens it. Any exception counts as a failure; a success
resets the counter. Note that half-open admits every concurrent call, not a
single probe — under load, several requests will test the upstream at once.

```mermaid
stateDiagram-v2
    [*] --> Closed: calls go through
    Closed --> Open: failure_threshold<br/>consecutive failures
    Open --> HalfOpen: reset_timeout elapsed
    HalfOpen --> Closed: a call succeeds
    HalfOpen --> Open: a call fails
    note right of Open: calls fail fast<br/>503, upstream untouched
```

**Retry vs breaker — use both, in that order.** `retry` handles a blip (one
dropped connection); the breaker handles an outage (the service is down for
minutes — retrying every request just adds load and latency). The usual
composition is breaker outside, retry inside, so an open breaker skips the
retries entirely: `await breaker.call(lambda: retry(fetch, url))`.
(`Upstream` wires the opposite order — retry outside, breaker checked per
attempt — so an open breaker fails each attempt fast.) One breaker per dependency, shared
across requests (module-level), or it can never learn. Breaker state is
per-worker memory: with `workers=4` each worker trips independently.

## Calling other services: `Upstream`

`Upstream` is a pooled HTTP client with a breaker and retries built in:

```python
from darter.runtime import Upstream
upstream = Upstream("https://api.example.com/v1", pool_size=16)
status, headers, body = await upstream.request("GET", "/hello")
# pool_size caps idle pooled connections only, not concurrency.
# retry_options={} means defaults {"retries": 2, "backoff": 0.2};
# pass {"retries": 0} to disable retries.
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
