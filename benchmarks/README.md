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

## Recorded run — 2026-12-23, Phase 4 (p99)

Same box/method, longer: 4-core VM shared with other work (load
1.0–2.5 during the runs), Python 3.12, 50 keep-alive conns, 10s
measured after 1s warmup, 3 repeats per case, workers=1, 0 errors
in every row. Ranges are the repeat spread — p99 on this box swings
by multiples between identical runs, so read the ranges, not a
single number. Baseline is the same method on the pre-Phase-4 tree
earlier the same day.

Profile first (evidence, not guesses):

- `POST /echo` awaiting `request.json()` was the tail: 8.3–10.5k
  req/s, p50 4.62ms, p99 12.8–47.5ms, vs the identical handler
  parsing `request.body` synchronously at ~19–22k req/s, p50
  2.05ms. The body is buffered before dispatch on the Rust engine,
  so json()/text()/form() never suspend; the cross-thread
  handler-loop wakeup + GIL convoy was the whole cost. Phase 4
  sync-drives handlers whose awaits are provably only those calls
  (bytecode allowlist; anything else keeps the handler loop, and a
  dispatch that suspends anyway resumes there with Task semantics).
- GC was not the driver: pauses under load were rare 1–2ms gen1
  collections, and `gc.disable()` / freeze A/Bs were not better than
  default. `DARTER_GC=freeze|tune|off` is available opt-in at
  `App.run()`; default leaves the collector untouched.
- `uuid.uuid4()` per request cost ~4.0µs (~9% of service time at
  22k req/s); replaced with a seeded counter (~0.3µs).
- Nagle: Rust already set TCP_NODELAY on accepted sockets
  (websockets included); the Python engine did not — now it does.
  Backlog: Rust workers=1 used tokio's 1024, Python asyncio's 100;
  both engines now listen with backlog 4096.
- Allocator: `MALLOC_ARENA_MAX=1` A/B showed no clear effect; no
  jemalloc/mimalloc dependency added.
- At 50 conns / 1 worker the queue is the tail: p50 latency is
  ~50 × service time, so any stall (client CPU ~55% of a core,
  neighbours on the shared VM) is amplified into p99. At 10 conns
  darter's p99 is at or below Litestar's (hello 1.6–2.3ms vs
  2.4–27.0ms; echo 0.9–2.9ms vs 1.9–3.1ms, 5s × 3 repeats).

| Case (workers=1) | req/s (3 repeats) | p50 | p95 | p99 |
|---|---:|---:|---:|---:|
| darter `/` | 23,536–25,035 | 1.70ms | 2.88–3.09ms | 15.7–16.1ms |
| darter `/users/42?limit=10` | 22,792–23,807 | 1.87–1.91ms | 2.34–3.33ms | 12.0–12.8ms |
| darter `POST /echo` | 22,448–22,974 | 1.91–1.93ms | 3.34–3.43ms | 12.3–13.2ms |
| FastAPI `/` | 7,976–8,746 | 5.46–5.51ms | 6.82–8.93ms | 9.1–16.2ms |
| FastAPI `POST /echo` | 5,786–6,858 | 6.89–7.07ms | 9.07–14.38ms | 11.5–30.9ms |
| Litestar `/` | 14,746–15,686 | 3.04–3.12ms | 3.68–4.95ms | 5.9–7.9ms |
| Litestar `/users/42?limit=10` | 11,357–12,475 | 3.69–3.71ms | 5.82–6.58ms | 8.1–11.7ms |
| Litestar `POST /echo` | 9,179–9,606 | 4.54–4.57ms | 7.74–8.70ms | 17.2–25.9ms |

Baseline (pre-Phase-4, same method): darter `/` 21,114–22,224
req/s p99 12.5–15.5ms; `/users/42` 19,418–20,978 p99 10.3–13.1ms;
`POST /echo` 8,327–10,549 p50 4.59–4.64ms p99 12.8–47.5ms.
(Litestar `/users/42` baseline was polluted by a neighbouring
build at 5.1–5.8k req/s and is not comparable.)

Honest read:

- Echo is fixed: +~2.3x req/s, p50 4.62 → 1.91ms, p99 now below
  Litestar's echo p99 in the same run. Hello/param gained ~10%
  req/s and ~0.2ms p50 (uuid, bridge getters, buffer reuse).
- Target "p99 ≤ Litestar" is **not** met for hello at 50 conns on
  this box: darter 15.7–16.1ms vs Litestar 5.9–7.9ms, while darter
  serves ~1.6x the req/s into the same 50-connection queue. At
  10 conns darter's p99 is at/below Litestar's. Whether the
  50-conn gap is server tail or same-box client/neighbour noise
  cannot be settled here — it needs a load tool on another box.
  Do not quote the 50-conn p99 as a server ceiling either way.
- General awaiting handlers (sleep, IO, helper coroutines) still
  take the handler-loop path by design; only provably-buffered
  body awaits sync-drive.

## Soak — 2026-12-23, Phase 4

`python benchmarks/soak.py --seconds 90` (Rust engine, workers=1, same
4-core box, client shares the box): 20 sustained keep-alive connections
(`GET /` / `POST /echo` / `GET /slow` 0.2s), 10 churn workers
(open → 1–3 requests → close), 8 slow clients (trickled headers,
trickled POST body, partial-request aborts), 90s after warmup.

- **696,760 requests (7,742/s), 0 errors, all 200.**
- Server RSS **28.6 MiB before → 29.1 MiB peak during → 29.1 MiB
  after** (clients stopped + 3s settle); fds **12 before → 53 peak →
  12 after**.
- Verdict: **PASS, no leak signal** — fds returned exactly to
  baseline and RSS was flat after the first 5s sample (the +0.5 MiB
  is allocator steady-state, reached during warmup/early load, not
  growth over the run). One 90s run on a shared VM is a smoke soak,
  not a proof of no leaks over days; the script is the deliverable —
  run it longer on your hardware (`--seconds 3600`).

## Resources — 2026-12-23, Phase 4

`python benchmarks/resources.py` (needs fastapi/litestar/uvicorn;
workers=1, hello-JSON, access log off, same 4-core box, Python 3.12,
client shares the box; darter Rust core, Litestar 2.25.0 / FastAPI
0.168.4 on uvicorn 0.58.0). CPU% is percent of **one core**
(/proc utime+stime). Fixed load: pacing client targeted 5,000 req/s
`GET /` keep-alive for 10s. Startup: spawn → first 200, median of 3.
Idle connections: 2,000 held keep-alive connections (one request
each), RSS delta per connection, userspace only (kernel socket
buffers excluded).

| Resource | darter | Litestar | FastAPI |
|---|---:|---:|---:|
| Startup (spawn → first 200) | **0.17s** | 0.66s | 0.58s |
| Idle RSS | **26.2 MiB** | 50.3 MiB | 49.4 MiB |
| Idle CPU (5s window) | **0.00%** | 0.20% | 0.20% |
| Achieved at ~5k target | 4,974 req/s | 4,991 req/s | 4,978 req/s |
| RSS at load | **26.3 MiB** | 50.4 MiB | 49.5 MiB |
| CPU at load | **24.9%** | 43.1% | 62.6% |
| CPU per 1,000 req/s | **5.00 %-pts** | 8.63 %-pts | 12.57 %-pts |
| CPU per request | **50.0 µs** | 86.3 µs | 125.7 µs |
| RSS per idle connection (2,000) | **7.4 KB/conn** (26.3→40.8 MiB) | 8.4 KB/conn (50.4→66.8) | 10.8 KB/conn (49.5→70.6) |
| Wheel / closure size | **0.59 MB wheel; 2.1 MB closure** | 27.8 MB closure | 32.8 MB closure |
| Container image (estimate) | **~132 MB** | ~158 MB | ~163 MB |

Honest read:

- At the same ~5k req/s, darter uses ~58% of Litestar's CPU and
  ~40% of FastAPI's per request, at about half the RSS. Idle RSS is
  mostly interpreter + imports: darter+msgspec vs the
  uvicorn+framework+pydantic stacks.
- Per-idle-connection RSS **re-verifies the earlier ~6.6 KB/conn
  claim** at 7.4 KB/conn in this run (different app/method: hello
  route held after one request, 2,000 conns; the load-shed proof
  measured 6.6 KB/conn at 2,000 held connections). Same class;
  kernel buffers excluded both times.
- Closure size basis: darter = wheel contents uncompressed +
  msgspec installed here; Litestar/FastAPI = installed on-disk size
  of the runtime dependency closure in this environment (uvicorn,
  httptools, uvloop, framework, pydantic for FastAPI, …; see
  `CLOSURES` in `resources.py`). Image size is an **estimate**:
  assumed `python:3.12-slim` base 130 MB uncompressed + closure.
  Docker is not available on this box, so no image was built or
  measured — treat the image row as arithmetic, not evidence. The
  closure delta (~25–30 MB) is the measured part.
- One run, shared VM, client on the box: CPU% includes any neighbour
  noise in the window and the pacing client competes for cores.
  Reproduce with the script before quoting.
