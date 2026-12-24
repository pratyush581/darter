# Benchmarks

Hello-JSON, keep-alive, access log off everywhere. Same handler shape in
each framework. Numbers are only comparable on the same box, same run:
record CPU, workers, tool, connections, duration with every result.
No inflated claims: a Python handler per request cannot do 1M rps/box;
Rust-served trivial routes are the path to that class of number.

## Apps

- `app_darter.py` — darter (Rust core if wheel installed, else Python
  engine; it prints which). Includes a Rust fast-path `/healthz`
  (`app.health_route()`). Run: `python benchmarks/app_darter.py [port] [workers]`
- `app_fastapi.py` — needs `pip install fastapi uvicorn`.
  Run: `uvicorn benchmarks.app_fastapi:app --port 8001 --no-access-log`
- `app_litestar.py` — needs `pip install litestar uvicorn`.
  Run: `uvicorn benchmarks.app_litestar:app --port 8002 --no-access-log`

Workers: compare workers=1 first, then workers=<cores>. Darter
`workers=N` forks N SO_REUSEPORT worker processes on both engines;
uvicorn uses `--workers N`.

## Runner

`python benchmarks/run.py [--seconds 5] [--conns 50]` starts each server
as a subprocess and drives it with an asyncio keep-alive client.
Method limits: client and server share the box and the Python client
can be the bottleneck at high RPS — same-box comparisons, not capacity
ceilings. For ceilings use oha/wrk from another box:

```bash
oha -z 10s -c 50 --no-tui http://127.0.0.1:8000/
# or
wrk -t4 -c50 -d10s http://127.0.0.1:8000/
```

## Recorded run — 2026-12-23, Phase 2

Box: 4-core VM, Python 3.12, darter Rust core (release, abi3 wheel),
FastAPI/Litestar on uvicorn, access log off. Client: `benchmarks/run.py`
asyncio, 50 keep-alive connections, 5s measured after 1s warmup,
0 errors in every row.

| Case | req/s | p50 | p99 |
|---|---:|---:|---:|
| darter `/` workers=1 | 7,824 | 4.66ms | 35.63ms |
| darter `/` workers=4 | 11,200 | 1.86ms | 60.25ms |
| darter `/healthz` static workers=1 | 48,460 | 0.83ms | 12.76ms |
| darter `/healthz` static workers=4 | 44,123 | 0.86ms | 15.97ms |
| darter `/users/42?limit=10` workers=1 | 7,757 | 5.16ms | 28.24ms |
| FastAPI `/` workers=1 | 8,713 | 5.47ms | 9.27ms |
| FastAPI `/` workers=4 | 9,894 | 3.95ms | 48.72ms |
| Litestar `/` workers=1 | 13,414 | 3.18ms | 12.23ms |
| Litestar `/` workers=4 | 12,240 | 1.51ms | 63.10ms |

Honest read:

- Python-handler path: darter is in FastAPI's class, still behind
  Litestar. Remaining costs: one background asyncio loop + GIL per
  worker process, stdlib `json`, per-request coroutine scheduling
  across the bridge. Workers help darter most (+43% at 4).
- Static fast path: ~6x the handler path at workers=1, and workers=4
  gains nothing — the Python client is saturated there, so 48k is a
  floor for the server, not its ceiling. Measure with oha/wrk from
  another box before quoting a ceiling.
- p99s are noisy on this shared VM (client + server + 4 workers on
  4 cores); don't over-read tail differences between frameworks here.
- Nothing here is within sight of 1M req/s, and no Python-per-request
  design will be. The fast path is the only route to that class, and
  it needs a real load tool + NIC to prove.

## Smoke (no load tool)

`python benchmarks/smoke.py` starts the darter app on an ephemeral port
(Python engine via `app.serve`), fires N keep-alive requests from one
client connection pool, and prints req/s. Loopback Python client:
understates server capacity — use the runner or oha/wrk for numbers.

## Recorded run — 2026-12-23, Phase 3

Same box/method as Phase 2 (4-core VM, Python 3.12, 50 keep-alive
conns, 5s after 1s warmup, 0 errors; FastAPI/Litestar on
uvicorn[standard] = httptools+uvloop). Phase 3 changes: msgspec JSON
(stdlib fallback), sync-drive for no-await handlers (no handler-loop
wakeup), one tokio thread per worker process (GIL thrash measured:
24.9k req/s at 1 thread vs 13.0k at 4, hello-JSON), lazy
params/query/headers/body.

| Case | req/s | p50 | p99 |
|---|---:|---:|---:|
| darter `/` workers=1 | 22,191 | 1.65ms | 22.44ms |
| darter `/` workers=4 | 22,147 | 0.92ms | 58.33ms |
| darter `/healthz` static workers=1 | 49,104 | 0.83ms | 8.44ms |
| darter `/healthz` static workers=4 | 43,455 | 0.87ms | 13.76ms |
| darter `/users/42?limit=10` workers=1 | 23,064 | 1.85ms | 13.62ms |
| darter `POST /echo` workers=1 | 11,703 | 4.14ms | 12.93ms |
| FastAPI `/` workers=1 | 8,250 | 5.54ms | 9.83ms |
| FastAPI `/` workers=4 | 8,635 | 2.31ms | 64.51ms |
| FastAPI `/users/42` workers=1 | 5,547 | 7.87ms | 27.20ms |
| FastAPI `POST /echo` workers=1 | 6,759 | 6.91ms | 11.63ms |
| Litestar `/` workers=1 | 14,792 | 3.12ms | 6.05ms |
| Litestar `/` workers=4 | 13,006 | 1.12ms | 63.75ms |
| Litestar `/users/42` workers=1 | 12,512 | 3.73ms | 6.95ms |
| Litestar `POST /echo` workers=1 | 9,966 | 4.52ms | 8.89ms |

Honest read:

- Handler path now beats Litestar same-method: +50% hello, +84%
  param route, +17% JSON echo. Echo awaits `request.json()`, so it
  takes the handler-loop path (cross-thread wakeup); no-await handlers
  are driven synchronously on the tokio thread.
- A/B same run: msgspec vs stdlib JSON 12.2k vs 10.8k req/s hello;
  handler_loops=2/4 did not help (GIL contention) — default stays 1,
  workers=N processes scale CPU. Workers=4 hello gained nothing over
  workers=1 in this run because the Python client + 4 workers saturate
  the 4-core box; p50 halved.
- p99 tails are noisy on this shared VM; Litestar's p99 is better.
  Same-box comparisons, not ceilings.

## Load-shedding proof — 2026-12-23

`python benchmarks/load_shed.py` (Rust engine, same box):

- Tiers: max_connections=200, shed_at=0.5 (admit <100, TTL-queue to
  200, then 503), queue_timeout=2s, 600 concurrent 1s `/slow`:
  **200× 200** (p50 2.06s = handler + queue wait), **400× 503**
  (p50 0.06s), recovery `GET /` 200 immediately after. No crash/hang.
- Idle cost: 2,000 keep-alive connections held, server RSS
  24,500KB → 37,756KB = **6.6 KB/connection** userspace RSS (kernel
  socket buffers excluded). At the 100-connection tier cap the same
  measure was 6.5 KB/conn.
- Limits: client+server share the box and the fd limit (4096 here);
  this proves tier behaviour and per-connection cost at 2,000 conns.
  It does not prove 500K–1M connections — that needs a bigger box,
  raised fd limits, and kernel tuning, and remains unclaimed.
