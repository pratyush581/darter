# Darter

[![CI](https://github.com/pratyush581/darter/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/pratyush581/darter/actions/workflows/ci.yml)
[![Docs](https://github.com/pratyush581/darter/actions/workflows/pages.yml/badge.svg?branch=main)](https://github.com/pratyush581/darter/actions/workflows/pages.yml)
[![Benchmarks](https://github.com/pratyush581/darter/actions/workflows/benchmarks.yml/badge.svg?branch=main)](https://github.com/pratyush581/darter/actions/workflows/benchmarks.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)

**The small, fast, dead-easy web framework.** FastAPI/Litestar ergonomics with
a Rust core and a tiny footprint, with websockets, SSE and file upload/download
as first-class features. Built for an agentic chat app at the scale of millions
of users: long-lived sessions, streamed LLM tokens, event-sourced resume after
drops, and tiered load shedding.

📖 **Documentation: <https://pratyush581.github.io/darter/>**

```python
import darter

app = darter.App()

@app.get("/users/{user_id}")
async def get_user(user_id: int, limit: int = 10):
    return {"user_id": user_id, "limit": limit}

if __name__ == "__main__":
    app.run("0.0.0.0", 8000)
```

The Python API needs nothing beyond the standard library (`tomli` is installed
on Python 3.10 for TOML config). The HTTP/routing/websocket/SSE/multipart and
streaming request-body hot path lives in Rust (`darter._core`, built with
maturin, one abi3-py310 wheel per platform). When the wheel is not installed,
Darter falls back to its pure-Python asyncio engine — same API, everything
still runs.

## Features

| Area | How it feels |
|---|---|
| HTTP core | All methods + custom (`methods=("PURGE",)`), `{param}` routes, typed path params, query/header/cookie access, `@app.error` exception→response mapping, middleware, streaming responses, structured per-request logging |
| Websockets | `@app.websocket`, `ws.accept()`, `ws.send_json`, close codes, auto-pong, **`ws.pause()` / `ws.unpause()`** flow control, rooms + broadcast, **resume after drop** via the event-sourced session log |
| SSE | `@app.sse("/events", retry=3000, keepalive=15)` returning an async source; typed events, ids, `retry:` hints, keep-alive comments, `request.last_event_id()` for resume |
| Uploads | Declarative on the route: `max_size="10MB"`, `types=["image/*", ".pdf"]`; streaming multipart parser; `UploadGuard` rejects an oversized upload mid-flight on the Rust core |
| Downloads | `darter.send_file(request, path, filename=..., download=True)` — streaming, `Range`/206/416, `content-disposition` |
| DI | Type-hint driven, param-level; `app.provide(Type, factory, scope="app"|"request"|"transient")`, lazy providers (`DI(T, lazy=True)`), test overrides `app.override(Type, fn)` |
| Config | `App(config="settings.yaml")` — YAML/TOML/JSON, `DARTER_DB__URL`-style env overrides, typed validation (`cfg.db.url`) against dataclasses |
| Runtime | Structured JSON logging, `app.spawn(...)` fire-and-forget, `@app.schedule(seconds)` jobs, `retry()` with backoff+jitter, `CircuitBreaker`, pooled `Upstream` client with streaming passthrough, `run_blocking()` off the loop |
| Load shedding | Three tiers on both engines: admit immediately below `soft_limit`, short TTL admission queue between soft and hard, `503` at the hard limit; handlers read `request.load_level` / `app.load_level` |
| Workers & scale | `app.run(workers=N)` starts a supervisor with one SO_REUSEPORT worker per slot, restarts crashed workers with backoff, drains on SIGTERM, and `handover()` swaps generations with zero dropped connections; event-driven connections, bounded buffers, streaming request/response bodies |

## Quick start

```bash
git clone https://github.com/pratyush581/darter
cd darter
pip install -e '.[yaml,dev]'     # builds darter._core with maturin
pytest -q                        # Python engine + Rust bridge tests
python examples/chat.py          # agentic chat example
```

To build a redistributable wheel:

```bash
maturin build --out dist
pip install dist/*.whl
```

With the `io-uring` feature, the Rust server batches accepts on an io_uring
ring (Linux) and falls back to tokio's epoll reactor at runtime when the
feature is not compiled in or the kernel does not support it:

```bash
maturin build --out dist --features darter-py/io-uring
darter.App(io_uring=True).run("0.0.0.0", 8000)   # falls back automatically
```

The Rust hot path batches writes too: one syscall for header + fixed body,
and streamed chunks coalesced into ~32 KB batches.

Pure-Python fallback without a compiler: `pip install -e . --no-build-isolation`
and Darter uses the pure-Python engine automatically when `darter._core` is
not importable.

## Benchmarks

Real numbers, not claims:

- **req/s + p50/p99 and RSS per idle keep-alive connection** are measured on
  every push by the Benchmarks workflow (Darter's Rust core and Python engine
  vs FastAPI, Litestar and Starlette on the same runner): download the
  `benchmark-results` artifact from the newest Benchmarks run, or read the
  rendered table in [docs/benchmarks.md](docs/benchmarks.md). Run the same
  comparison locally with:

  ```bash
  pip install -r benchmarks/requirements.txt
  python benchmarks/compare.py --output benchmarks/results.md
  ```

- **Connection-scale soak** — marginal RSS per idle connection at 1K / 5K /
  N connections, the closest local proxy for the 8–16 KB/conn budget:

  ```bash
  python benchmarks/soak.py --connections 20000
  ```

These are loopback measurements on shared runners; the 500K–1M live-connection
target needs dedicated hardware. The architecture that scale runs on is in
place: one event-driven task per connection with bounded buffers, shared-nothing
SO_REUSEPORT workers, tiered load shedding, and streamed bodies end to end.

<!-- BENCHMARK_RESULTS_START -->
The latest measured table is written to `benchmarks/results.md` by the
Benchmarks workflow; see the [benchmarks page](https://pratyush581.github.io/darter/benchmarks/)
for the current numbers and methodology.
<!-- BENCHMARK_RESULTS_END -->

## Documentation

Full guides, API reference and project status live at
**<https://pratyush581.github.io/darter/>**:

- [Getting started](https://pratyush581.github.io/darter/getting-started/)
- [HTTP core](https://pratyush581.github.io/darter/http/)
- [Websockets](https://pratyush581.github.io/darter/websockets/)
- [SSE](https://pratyush581.github.io/darter/sse/)
- [Uploads & downloads](https://pratyush581.github.io/darter/files/)
- [Dependency injection](https://pratyush581.github.io/darter/di/)
- [Config](https://pratyush581.github.io/darter/config/)
- [Runtime & background](https://pratyush581.github.io/darter/runtime/)
- [Scale & HA](https://pratyush581.github.io/darter/scale/)
- [Benchmarks](https://pratyush581.github.io/darter/benchmarks/)
- [API reference](https://pratyush581.github.io/darter/api/)
- [Project status](https://pratyush581.github.io/darter/status/)

The Docs workflow builds the site on every push and deploys from `main` to
GitHub Pages. One-time setup in the repository: **Settings → Pages → Build and
deployment → Source: GitHub Actions** (the Actions token cannot create the
Pages site itself).

## Example: resumable chat session

Every session is an append-only event log (`darter.sessions.SessionStore`). A
dropped client reconnects with its cursor (`/chat/{id}?after=N`) and the server
replays only the missed events; the same log backs the SSE resume path. See
[`examples/chat.py`](examples/chat.py).

```python
@app.sse("/chat/{session_id}/events")
async def events(request, session_id: str):
    cursor = int(request.last_event_id() or 0)
    for event in app.sessions.events(session_id, after_seq=cursor):
        yield darter.SSEEvent(data=event.data, event=event.type, id=str(event.seq))
```

## Layout

```
darter/               Python API (pure Python, stdlib only)
  app.py              App, decorators, DI dispatch, error mapping, Rust bridge
  http.py             asyncio HTTP/1.1 engine, Request/Response, streaming bodies
  workers.py          SO_REUSEPORT worker supervisor + zero-downtime handover
  router.py           router + typed path params
  websocket.py        ws framing, flow control, rooms
  sse.py files.py di.py config.py runtime.py sessions.py logs.py errors.py
crates/darter-core/   Rust core: server, http1, router, ws, sse, multipart, shedding, io_uring
crates/darter-py/     PyO3 bindings: Rust server driving Python handlers
benchmarks/           compare.py + soak.py + server.py (Darter vs FastAPI/Litestar/Starlette)
docs/                 MkDocs Material site (GitHub Pages)
tests/                pytest suite (real sockets; Rust bridge tests when built)
.github/workflows/    CI, benchmarks, Pages docs
```

## Honest state of v0.1

- **Rust core**: HTTP/1.1 server with chunked response streaming, routing,
  websocket framing, SSE formatting, multipart parsing, streaming request
  bodies (bounded channel pump; upload guards reject mid-flight), the three
  shedding tiers, `bind_reuseport` and graceful SIGTERM drain. Exercised by
  `crates/darter-core/tests` and, through the PyO3 bridge, by
  `tests/test_bridge.py`, `tests/test_shedding.py` and `tests/test_workers.py`
  in CI (`maturin develop` + pytest).
- **Python engine**: the reference implementation with the same API; also has
  streaming request bodies when a route opts into `stream_body=True`, the same
  shedding tiers, and the same SO_REUSEPORT worker supervisor/drain path.
- **Not finished yet**: full per-connection `io_uring` reads/writes (accept
  batching and batched writes are shipped behind the `io-uring` feature flag),
  Redis/Postgres session adapters (the built-in append-only file backend shares
  durable logs across workers on one filesystem), TLS/HTTP/2 in the
  Rust core, and zero-copy file I/O. A real streaming-LLM passthrough path is
  wired in `examples/chat.py` via `LLM_UPSTREAM_BASE_URL` and covered by a
  fake-streaming-upstream integration test. The 500K–1M connection target
  needs dedicated hardware measurements; the current benchmark measures
  loopback throughput and idle-connection RSS on a shared CI runner, and
  `benchmarks/soak.py` measures marginal RSS per connection up to tens of
  thousands of connections. See
  [Project status](https://pratyush581.github.io/darter/status/).

## License

MIT — see [LICENSE](LICENSE).
