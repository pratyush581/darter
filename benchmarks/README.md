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
