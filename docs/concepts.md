# Concepts & architecture

How Darter works under the hood, in plain language first, then the details
you need to tune it — or to decide it's not for you.

## The 30-second version

A request arrives. The **Rust core** parses it and matches a route. If the
route is static (health check, version, cached payload), Rust answers
directly — Python never wakes up. Otherwise Rust hands Python a
**route id + path params** (never the raw request to re-parse), your async
handler runs, and the response goes back through Rust. No Rust wheel?
The **pure-Python engine** does the same job with the same API.

!!! tip "What this means"
    The expensive, repetitive work (parsing bytes, matching routes) is Rust.
    The work that's actually yours (business logic) is Python. The boundary
    is crossed exactly once per dynamic request.

## Two engines, one API

| | Rust engine | Python engine |
|---|---|---|
| When | `darter._core` wheel installed, `app.run()` | wheel absent, or `await app.serve()` |
| Parsing/routing | Rust, buffered, hash+trie router | asyncio, same hash+trie router in Python |
| Static routes | served in Rust, zero Python crossing | prebuilt response, no handler/middleware |
| Handler dispatch | route-id, params pre-extracted | route object directly |
| Check which | `app.has_rust_core()` → `True` | `False`, or you called `serve()` |

`app.serve()` is **always** the Python engine (it's the embedding/testing
seam: `server = await app.serve("127.0.0.1", 0)`). `app.run()` picks Rust
when available. Behaviour differences are bugs — file them.

## Route-id dispatch (why it's not "everything twice")

Naive Rust+Python frameworks parse and route in Rust, then hand Python a
request object that re-routes, re-unquotes, re-parses query/cookies. Darter
doesn't: Rust resolves the route and sends Python an integer id plus the
captured params. Python looks the handler up by id. `Request` fields
(headers, query, cookies, body) are **lazy** — parsed on first access,
cached after. If your handler never touches headers, they're never parsed.

Handler parameter plans (which params are path/query/DI/request) are
computed **once at registration**, not via `inspect.signature` per request.

## The GIL, workers, and honest scaling

Python handlers run under the GIL: one worker process ≈ one core of handler
CPU. Darter scales the way uvicorn does — **worker processes**:

```python
app.run("0.0.0.0", 8000, workers=4)  # 4 SO_REUSEPORT processes
```

Each worker is shared-nothing: its own listener, loop, rooms, sessions,
app-scoped DI instances and scheduler. That's a feature (no lock
contention) and a constraint (in-memory state doesn't span workers — use
Redis/Postgres for shared state; sessions included).

!!! warning "What this means for state"
    `app.sessions`, websocket rooms and app-scoped singletons live **per
    worker**. With `workers=4`, a client reconnecting may land on a worker
    that never saw its session. Design for it, or run `workers=1` behind a
    load balancer with sticky sessions.

The static fast path is exempt from all of this: no GIL, no handler, just
Rust writing prebuilt bytes. That's why `/healthz` measures ~6× the
handler path — and why trivial/cached routes are the only honest path to
very high req/s. A Python handler per request cannot do 1M req/s/box
(1M req/s = 1µs/request total; a handler alone is 5–30µs).

## Load shedding: degrade, don't die

The Python engine admits connections through a tiered shedder
(`app.shedder`, soft 50k / hard 100k by default): at the hard limit new
connections get a bare `503` instead of dragging everyone down;
`app.shedder.level` (0/1/2) lets handlers degrade gracefully. Honest
limit: the shedder is **not yet wired into the Rust core** — see
[Status](status.md).

## Access log is off by default

A synchronous JSON line to stdout per request is expensive, so Darter
doesn't. Opt in with `App(access_log=True)`, sample with
`App(access_log=0.1)`, or set `DARTER_ACCESS_LOG`. Structured app logging
(`app.logger.info("event", key=value)`) is always available.

## What's deliberately not here (yet)

TLS/HTTP2 termination, io_uring, durable session backends, wildcard
routes, multi-value query params, a built-in auth/session middleware
(CORS and security *schemes* are built in; auth *enforcement* is your
`Depends`/middleware code). Some are roadmap, some are "use a reverse
proxy". The full accounting with evidence: [Status](status.md).

## Which feature for which job?

| Job | Feature | Page |
|---|---|---|
| Request/response API | Routes + type-hint params, body models | [Routes](tutorial/routes.md) |
| Shared pools, per-request sessions, current user | `app.provide` scopes / `Depends` teardown + nesting | [DI](tutorial/dependency-injection.md), [Depends](tutorial/depends-validation.md) |
| Two-way live connection, rooms | Websockets | [Websockets](tutorial/websockets.md) |
| Slow consumer / producer | `ws.pause()` / `ws.unpause()` flow control | [Websockets](tutorial/websockets.md#flow-control-pause-and-unpause) |
| "Approve before I proceed?" mid-task | `await ws.gate(name, timeout=...)` (Phase 4) | [Websockets](tutorial/websockets.md#pause-for-user-approval-wsgate) |
| One-way token/progress stream, auto-resume | SSE + `Last-Event-ID` | [SSE](tutorial/sse.md) |
| Survive client drops | Session log + replay (`?after=N` / `Last-Event-ID`) | [Websockets](tutorial/websockets.md#resume-after-a-drop-the-session-log) |
| Files up / down with limits | Declarative uploads, streaming parser, `send_file` + Range | [Uploads & downloads](tutorial/uploads-downloads.md) |
| Work after the response / on a timer / flaky upstream | `app.spawn` / `@app.schedule` / `retry` / `CircuitBreaker` / `Upstream` | [Background jobs](tutorial/background-jobs.md) |
| Prod surface: CORS, auth docs, health, prefix, env config | Battle-ready + config | [Battle-ready](tutorial/battle-ready.md), [Config](tutorial/config.md) |

## Advanced: tuning checklist

1. `workers=` = cores for handler-bound apps; measure, don't guess.
2. Move health/version/cacheable payloads to
   [static routes](tutorial/static-fast-path.md).
3. Keep access log off or sampled in production; use `log_sink` with a
   queue if you need every line.
4. `max_body` (default 1MiB) and per-route `max_size` — raise deliberately,
   streaming uploads for large files.
5. Benchmark with `benchmarks/run.py` or oha/wrk from another box; a
   same-box Python client saturates before the server does.
