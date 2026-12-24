# Benchmarks

Measured, not marketing. Every number here comes with its method,
hardware and caveats — if a claim can't be reproduced, it doesn't go on
this page.

## Latest recorded run — 2026-12-23, Phase 3

Hello-JSON, keep-alive, access log off everywhere, same handler shape in
each framework. **Box: 4-core VM, Python 3.12, darter Rust core (release
abi3 wheel), FastAPI/Litestar on uvicorn[standard] (httptools+uvloop).**
Client: `benchmarks/run.py` asyncio, 50 keep-alive connections, 5s
measured after 1s warmup, **0 errors in every row**. Client and server
shared the box. Phase 3 changes: msgspec JSON (stdlib fallback),
sync-drive for no-await handlers, one tokio thread per worker process,
lazy params/query/headers/body.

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

## Honest read

- **Python-handler path now beats Litestar same-method:** +50% hello,
  +84% param route, +17% JSON echo. Echo awaits `request.json()`, so it
  takes the handler-loop path (cross-thread wakeup); no-await handlers
  are driven synchronously on the tokio thread. Workers=4 hello gained
  nothing over workers=1 here — Python client + 4 workers saturate the
  4-core box; p50 halved. Litestar's p99 is better.
- **Static fast path:** ~2.2× the handler path at workers=1, and
  workers=4 gains nothing — the Python client is saturated there, so
  49k req/s is a **floor** for the server, not its ceiling.
- **p99s are noisy** on this shared VM (client + server + 4 workers on
  4 cores); don't over-read tail differences between frameworks here.
- **Nothing here is within sight of 1M req/s**, and no Python-per-request
  design will be: 1M req/s means 1µs total per request, a Python handler
  alone is 5–30µs. Rust-served trivial/cached routes are the only route
  to that class, and proving it needs a real load tool + NIC.

!!! tip "What this means"
    For normal API handlers, Darter now leads this same-box comparison —
    but it is one box, one client, one handler shape; reproduce on your
    hardware before deciding. For health checks, version endpoints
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
