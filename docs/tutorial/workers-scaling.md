# Workers and scaling

One Python process uses one CPU core. Workers run several copies of your app on the same port so the machine's other cores do useful work.
Load shedding protects the app when traffic exceeds what it can handle, by refusing work early instead of collapsing.

!!! tip "What this means"
    `app.run(..., workers=4)` is the whole scaling story: four processes, one port, the kernel spreads connections between them. The catch is that nothing is shared between those processes — plan state accordingly.

## How do I…? (the short answers)

| Question | Answer |
|---|---|
| Use more than one CPU core? | `app.run("0.0.0.0", 8000, workers=4)` — one worker process per core is the starting point |
| How many workers? | Start at core count for CPU-bound handlers; fewer for I/O-bound. Measure — each worker duplicates pools/caches/jobs |
| Embed Darter in my own asyncio program / tests? | `server = await app.serve("127.0.0.1", 0)`, you own shutdown |
| Share state between workers (rooms, sessions, cache)? | You can't in-process: use Redis/your database, or run one worker. See the per-worker table below |
| Shed load instead of collapsing under a flood? | The shedder refuses connections past a hard limit (Python engine) — [load shedding](#load-shedding) |

```mermaid
flowchart TD
    C[Clients] --> K[Kernel: SO_REUSEPORT<br/>spreads new connections]
    K --> W1[Worker 1<br/>own rooms, sessions,<br/>DI, scheduler]
    K --> W2[Worker 2<br/>own rooms, sessions,<br/>DI, scheduler]
    K --> W3[Worker 3<br/>own rooms, sessions,<br/>DI, scheduler]
```

Jargon, once: the *GIL* is CPython's lock that lets only one thread run
Python bytecode at a time, so one process ≈ one core of handler CPU no
matter how many threads. Worker *processes* are how Python web frameworks
use the other cores; the price is shared-nothing state.

## Running with workers

```python
import darter

app = darter.App()

if __name__ == "__main__":
    app.run("0.0.0.0", 8000, workers=4)
```

`app.run(host, port, workers=N)` starts N processes sharing one port via `SO_REUSEPORT`. `workers < 1` raises `ValueError`. With the Rust core, workers are forked; on a platform without fork, Darter logs a `workers_no_fork` warning and runs a single worker. On the Python engine, workers are daemon child processes with no graceful-shutdown handling, and on spawn-based platforms (macOS, Windows) your `App` must be picklable — keep module-level code import-safe and guard the `run()` call with `if __name__ == "__main__":`.

`await app.serve(host, port)` is the embeddable form: always the Python engine, returns the `asyncio.Server`, and you own shutdown. It has no `workers` parameter, but `reuse_port=True` lets you run several `serve()` listeners yourself.

## What is per-worker (plan for this)

Workers are shared-nothing. Each process has its own copy of:

| State | Consequence |
|---|---|
| WebSocket rooms | Broadcast reaches only members connected to the same worker |
| `app.sessions` | Resume fails if the reconnect lands on a different worker |
| App-scoped DI instances | Each worker builds its own pool/client |
| Scheduled jobs | `@app.schedule` jobs run once per worker |
| In-memory caches and globals | Not shared, can diverge |

!!! warning "Sessions and rooms do not span workers"
    The session log is in-memory per worker, with no reload from any backend. If you need cross-worker rooms or durable resume, put that state in an external store (Redis, a database) yourself — or run a single worker and scale another way.

## Load shedding

When connections pile up beyond capacity, accepting more only makes latency worse for everyone. The shedder refuses new connections at a hard limit and exposes an advisory level your handlers can use to degrade gracefully:

```python
app.shedder.soft_limit = 10_000
app.shedder.hard_limit = 20_000
app.run("0.0.0.0", 8000, workers=4)
# in a handler: if app.shedder.level >= 1: degrade
```

| Setting | Default | Meaning |
|---|---|---|
| `app.shedder.soft_limit` | `50_000` | Busy connections where `level` rises to 1 (degraded) |
| `app.shedder.hard_limit` | `100_000` | At this limit, new connections get a bare `503` and are closed |
| `app.shedder.level` | `0` | `0` full, `1` degraded, `2` minimal (from 90% of hard limit) |

There are no `App(...)` parameters for the limits — mutate `app.shedder` before serving, or replace it. The level has hysteresis: falling back, it stays at `2` until busy connections drop below the soft limit, then returns straight to `0`.

!!! warning "Shedding is Python-engine only"
    The shedder is never handed to the Rust core, so on the Rust engine it does not refuse connections from Python's side. Treat `app.shedder.level` as advisory there, and do not rely on shedding as your only overload protection behind the Rust engine — a load balancer or proxy limit still matters.

## Choosing a worker count

Start with one worker per CPU core for CPU-bound handlers. For mostly-I/O workloads (waiting on databases and APIs), fewer workers with the async engine often suffice — measure before multiplying, because each worker duplicates pools, caches, and scheduled jobs. Long-lived connections (websockets, SSE) are spread across workers at connect time and stay put, so connection-heavy apps should also watch per-worker connection counts, not just totals.

## Embedding with `serve()`

For tests, or when Darter is one part of a larger asyncio program, skip `run()` and serve explicitly:

```python
server = await app.serve("127.0.0.1", 0)   # port 0 = pick a free port
# ... run tests against the bound port ...
server.close()
await server.wait_closed()
```

`serve()` runs `on_start` hooks and starts the scheduler, always on the Python engine, and leaves shutdown to you. This is the form Darter's own test suite uses.

## Advanced / internals

- `app.has_rust_core()` tells you whether the Rust wheel is importable; `app.run()` uses it when present, `app.serve()` never does. Behaviour differences that matter — shedding, broadcast `skip_slow`, per-connection cost — are called out on their own pages.
- The access log is off by default and, when enabled, is per worker; aggregate logs centrally if you need one stream. Static routes and 404/405s never produce access lines.
- Lifespan (`App(lifespan=...)`), `@app.on_startup` and `@app.on_shutdown` hooks run **per worker process**, around the built-in SIGTERM/SIGINT graceful drain (readiness flips, in-flight requests finish — see [Battle-ready](battle-ready.md#graceful-shutdown-drain) and [Modern apps](modern-apps.md#lifespan-startup-shutdown)). Still design for abrupt worker death (`SIGKILL` happens): hooks are not a durability guarantee.

## Common mistakes

- **Assuming shared state across workers** — rooms, sessions, caches, and jobs are all per process.
- **Configuring the shedder via `App(...)`.** It takes no such arguments; set `app.shedder.soft_limit` / `hard_limit` before `run()`.
- **Relying on shedding with the Rust engine.** It is not wired to the core; see the warning above.
- **Unguarded top-level code** that runs again in every spawned worker. Guard `app.run(...)` with `if __name__ == "__main__":`.
