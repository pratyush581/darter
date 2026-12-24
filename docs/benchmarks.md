# Benchmarks

Measured, not marketing. Every number here comes with its method,
hardware and caveats — if a claim can't be reproduced, it doesn't go on
this page.

**How to read this page.** `req/s` = completed requests per second (higher
is faster). `p50`/`p99` = latency percentiles: p50 is the median request,
p99 is the slow tail (99% of requests were faster than this; lower is
better, and p99 is where users feel pain). *Keep-alive* means connections
are reused instead of reopened per request, as browsers and load balancers
do. To reproduce: `python benchmarks/run.py` from a checkout (same-box
client, so treat results as comparisons, not capacity ceilings — a real
load tool from another box is the honest ceiling test).

## Latest recorded run — 2026-12-23, Phase 4 (p99)

Hello-JSON, keep-alive, access log off everywhere, same handler shape in
each framework. **Box: 4-core VM, Python 3.12, darter Rust core (release
abi3 wheel), FastAPI/Litestar on uvicorn[standard] (httptools+uvloop).**
Phase 4 changes: sync-drive for handlers whose awaits are provably only
buffered-body calls (`request.json()`/`text()`/`form()`), counter request
ids instead of uuid4, TCP_NODELAY + backlog 4096 on both engines, cheaper
bridge getters, param/query conversion skipped for param-less routes.

| Case | darter | Litestar | FastAPI |
|---|---|---|---|
| `GET /` hello JSON | **23.5–25.0k req/s** · p99 15.7–16.1ms | 14.7–15.7k req/s · **p99 5.9–7.9ms** | 8.0–8.7k req/s · p99 9.1–16.2ms |
| `GET /users/42` param route (`?limit=10`) | **22.8–23.8k req/s** · p99 12.0–12.8ms | 11.4–12.5k req/s · **p99 8.1–11.7ms** | — (not measured in this run) |
| `POST /echo` JSON echo | **22.4–23.0k req/s** · **p99 12.3–13.2ms** | 9.2–9.6k req/s · p99 17.2–25.9ms | 5.8–6.9k req/s · p99 11.5–30.9ms |

Method: 10s measured after 1s warmup, 3 repeats per case (ranges are the
repeat spread), 50 keep-alive connections, workers=1, 0 errors, same
4-core box, Python client shared the box with the server — a same-box
comparison, not a capacity ceiling. Bold = best in that metric; note
Litestar's hello/param p99 beats darter's at 50 connections even though
darter serves ~1.6–1.9× the req/s into the same queue (at 10 connections
darter's p99 was at or below Litestar's — see
`benchmarks/README.md` in the repo for the full Phase 4 run,
p50/p95, baseline and honest read).

FastAPI's param route was not measured in the Phase 4 run, so it is
shown as — rather than mixing in a number from a different run. The
Phase 3 run (5s, same box) is recorded in full in
`benchmarks/README.md`; its static fast-path row was
`GET /healthz` **49,104 req/s** (darter only — no equivalent route in the
other apps; the Python client saturates there, so 49k is a floor for the
server, not its ceiling).

## Honest read

- **Throughput: darter leads every case** — ~1.6× Litestar on hello,
  ~1.9× on the param route, ~2.4× on JSON echo. Echo is the Phase 4
  story: awaiting `request.json()` used to cost a cross-thread
  handler-loop wakeup (8.3–10.5k req/s baseline); the body is buffered
  before dispatch, so those awaits never suspend and the handler now
  sync-drives.
- **p99: Litestar still wins hello and param at 50 connections**
  (5.9–7.9ms / 8.1–11.7ms vs darter's 15.7–16.1ms / 12.0–12.8ms), while
  darter wins echo p99. At 50 connections / 1 worker the queue is the
  tail — p50 latency is ~50 × service time, so any stall (client CPU,
  neighbours on the shared VM) amplifies into p99. At 10 connections
  darter's p99 was at or below Litestar's (hello 1.6–2.3ms vs
  2.4–27.0ms; echo 0.9–2.9ms vs 1.9–3.1ms). Whether the 50-connection
  gap is server tail or same-box noise cannot be settled here — it
  needs a load tool on another box. Do not quote the 50-connection p99
  as a server ceiling either way.
- **Static fast path:** ~2× the handler path through this client, and
  the client is saturated there — a **floor**, not a ceiling.
- **Nothing here is within sight of 1M req/s**, and no
  Python-per-request design will be: 1M req/s means 1µs total per
  request, a Python handler alone is 5–30µs. Rust-served trivial/cached
  routes are the only route to that class, and proving it needs a real
  load tool + NIC.

!!! tip "What this means"
    For normal API handlers, Darter leads this same-box comparison on
    throughput, with a p99 caveat at high connection counts that we
    publish rather than hide — reproduce on your hardware before
    deciding. For health checks, version endpoints and cacheable
    payloads, the static fast path is in a different league because
    Python never runs.

## Resources at fixed load — 2026-12-23

Same box/apps, workers=1. Fixed load: pacing client targeted 5,000 req/s `GET /` keep-alive for 10s (achieved shown); idle CPU over 5s; startup spawn → first 200, median of 3; idle connections = RSS delta for 2,000 held keep-alive connections, userspace only. Full method + caveats in `benchmarks/README.md` in the repo; reproduce with `python benchmarks/resources.py`.

| Resource (~5k req/s hello, workers=1) | darter | Litestar | FastAPI |
|---|---:|---:|---:|
| Startup (spawn → first 200) | **0.17s** | 0.66s | 0.58s |
| Idle RSS / CPU | **26.2 MiB / 0.00%** | 50.3 MiB / 0.20% | 49.4 MiB / 0.20% |
| CPU at 4,974–4,991 req/s achieved | **24.9%** | 43.1% | 62.6% |
| CPU per 1,000 req/s (µs/request) | **5.00 %-pts (50.0 µs)** | 8.63 %-pts (86.3 µs) | 12.57 %-pts (125.7 µs) |
| RSS per idle connection (2,000 held) | **7.4 KB/conn** | 8.4 KB/conn | 10.8 KB/conn |
| Wheel / dependency closure | **0.59 MB wheel / 2.1 MB** | — / 27.8 MB | — / 32.8 MB |
| Container image (estimate*) | **~132 MB** | ~158 MB | ~163 MB |

CPU% is percent of one core. *Image = assumed `python:3.12-slim`
130 MB uncompressed + measured closure; docker unavailable here, so
the image row is arithmetic, not a measurement. A 90s mixed soak
(sustained + churn + slow clients, 696,760 requests, 0 errors) left
server RSS flat (28.6→29.1 MiB) and fds exactly at baseline
(12→12): `python benchmarks/soak.py --seconds 90`. Reproduce both:
`python benchmarks/resources.py`, `python benchmarks/soak.py`.

## Reproduce it

```bash
pip install fastapi litestar uvicorn   # comparison frameworks
python benchmarks/run.py               # all cases, 5s each
python benchmarks/run.py --seconds 10 --conns 50 --repeats 3  # Phase 4 method
python benchmarks/resources.py  # CPU/RSS/startup/size at ~5k req/s
python benchmarks/soak.py --seconds 90  # sustained+churn+slow, leak verdict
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
