# Benchmarks

Measured, not marketing. Every number here comes with its method,
hardware and caveats — if a claim can't be reproduced, it doesn't go on
this page.

## Latest recorded run — 2026-12-23

Hello-JSON, keep-alive, access log off everywhere, same handler shape in
each framework. **Box: 4-core VM, Python 3.12, darter Rust core (release
abi3 wheel), FastAPI/Litestar on uvicorn.** Client: `benchmarks/run.py`
asyncio, 50 keep-alive connections, 5s measured after 1s warmup,
**0 errors in every row**. Client and server shared the box.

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

## Honest read

- **Python-handler path:** darter is in FastAPI's class, still behind
  Litestar. Remaining costs: one background asyncio loop + GIL per worker
  process, stdlib `json`, per-request coroutine scheduling across the
  bridge. Workers help darter most (+43% at 4).
- **Static fast path:** ~6× the handler path at workers=1, and workers=4
  gains nothing — the Python client is saturated there, so 48k req/s is a
  **floor** for the server, not its ceiling.
- **p99s are noisy** on this shared VM (client + server + 4 workers on
  4 cores); don't over-read tail differences between frameworks here.
- **Nothing here is within sight of 1M req/s**, and no Python-per-request
  design will be: 1M req/s means 1µs total per request, a Python handler
  alone is 5–30µs. Rust-served trivial/cached routes are the only route
  to that class, and proving it needs a real load tool + NIC.

!!! tip "What this means"
    For normal API handlers, pick Darter for ergonomics/streaming, not raw
    req/s — Litestar is faster today. For health checks, version endpoints
    and cacheable payloads, the static fast path is in a different league
    because Python never runs.

## Reproduce it

```bash
pip install fastapi litestar uvicorn   # comparison frameworks
python benchmarks/run.py               # all cases, 5s each
python benchmarks/run.py --seconds 10 --conns 100
```

Apps live in `benchmarks/` (`app_darter.py`, `app_fastapi.py`,
`app_litestar.py`) — same handler shape, access log off. Darter
`workers=N` forks N SO_REUSEPORT processes; uvicorn uses `--workers N`.
Compare workers=1 first, then workers=cores.

For capacity ceilings, drive from another box with a real load tool:

```bash
oha -z 10s -c 50 --no-tui http://127.0.0.1:8000/
# or
wrk -t4 -c50 -d10s http://127.0.0.1:8000/
```

## Rules for quoting numbers

1. Same box, same run, same handler shape — or don't compare.
2. Record CPU, workers, tool, connections, duration with every result.
3. Access log off everywhere, or on everywhere — state which.
4. A same-box Python client is a floor, never a ceiling.
