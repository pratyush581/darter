# Darter

**A small, fast, dead-easy async web framework for Python — FastAPI/Litestar
ergonomics, a Rust core, websockets/SSE/uploads as first-class citizens.**
Handlers stay plain async Python; routing, parsing and static routes run in
Rust when the wheel is installed, and everything still works (same API) on
the pure-Python engine when it isn't. Zero runtime dependencies on
Python ≥3.11 (YAML config needs the `yaml` extra; Python 3.10 needs `tomli`).

📖 **Documentation: https://pratyush581.github.io/darter/**
🤖 **For coding agents:** [`llms.txt`](llms.txt) · [`AGENTS.md`](AGENTS.md)
📊 **Honest status:** [`docs/status.md`](docs/status.md) — shipped vs planned, no phantom features.

## Install

```bash
pip install darter            # when published; today: pip install -e .
pip install "darter[yaml]"    # + YAML config support
```

Requires Python ≥3.10. The Rust core ships as one abi3 wheel
(`darter._core`, built with maturin); without it Darter falls back to its
pure-Python asyncio engine — same API, everything still runs.

## Hello world (10 lines, actually runs)

```python
import darter

app = darter.App()
app.health_route()  # GET /healthz, served by the Rust fast path

@app.get("/users/{user_id}")
async def get_user(user_id: int, limit: int = 10):
    return {"user_id": user_id, "limit": limit}

app.run("127.0.0.1", 8000)  # workers=4 for SO_REUSEPORT worker processes
```

```bash
curl localhost:8000/users/42?limit=5   # {"user_id": 42, "limit": 5}
curl localhost:8000/healthz            # {"status": "ok"}
```

> **What this means:** `{user_id}` in the path becomes the `user_id`
> argument, converted to `int` because you annotated it. `limit` comes from
> the query string, defaulting to 10. Returning a `dict` sends JSON.
> That's the whole model — no request/response classes to subclass.

## Why Darter?

| | Darter | FastAPI | Litestar |
|---|---|---|---|
| Handler style | async Python, type-hint params | async Python, pydantic models | async Python, dataclass/pydantic |
| Server core | **Rust** (PyO3) + Python fallback | uvicorn (httptools/uvloop) | uvicorn |
| Websockets | pause/unpause flow control, rooms, resume pattern | basic | basic + channels |
| SSE | first-class: typed events, ids, retry, keepalive, resume | manual | first-class |
| Upload limits | declarative on the route (`max_size`, `types`) | manual | manual |
| Static/health routes | **served in Rust, zero Python crossing** | Python per request | Python per request |
| Dependencies | msgspec (stdlib JSON fallback) | starlette + pydantic + … | several |
| OpenAPI generation | ✅ 3.1 + Swagger/ReDoc at `/docs` | ✅ | ✅ |
| Body-model validation | ✅ dataclass/TypedDict/pydantic/msgspec, 422 | ✅ pydantic | ✅ |

OpenAPI/Swagger and body-model validation are built in. If you need
long-lived connections, streaming and flow control on top, Darter is
built for exactly that.

## Benchmarks (measured, not marketing)

Hello-JSON, keep-alive, access log off, same handler shape everywhere.
**2026-12-23, 4-core VM, Python 3.12, darter Rust core (release abi3 wheel),
FastAPI/Litestar on uvicorn.** Client: `benchmarks/run.py` asyncio,
50 keep-alive connections, 5s after 1s warmup, 0 errors in every row.
Client and server shared the box — same-box comparison, not a capacity
ceiling (the Python client saturates first on the static route).

| Case | req/s | p50 | p99 |
|---|---:|---:|---:|
| darter `/` workers=1 | 22,191 | 1.65ms | 22.44ms |
| darter `/` workers=4 | 22,147 | 0.92ms | 58.33ms |
| darter `/healthz` static workers=1 | 49,104 | 0.83ms | 8.44ms |
| darter `/users/42?limit=10` workers=1 | 23,064 | 1.85ms | 13.62ms |
| darter `POST /echo` workers=1 | 11,703 | 4.14ms | 12.93ms |
| FastAPI `/` workers=1 | 8,250 | 5.54ms | 9.83ms |
| Litestar `/` workers=1 | 14,792 | 3.12ms | 6.05ms |
| Litestar `/users/42?limit=10` workers=1 | 12,512 | 3.73ms | 6.95ms |
| Litestar `POST /echo` workers=1 | 9,966 | 4.52ms | 8.89ms |

Phase 3 (msgspec JSON, sync-drive for no-await handlers, one tokio
thread per worker — GIL thrash was the bottleneck) put the handler path
ahead of Litestar on this box: +50% hello, +84% param route, +17% JSON
echo (echo awaits, so it takes the handler-loop path). Static path
~49k through a Python client is a floor, not a ceiling. Nothing here is
near 1M req/s, and no Python-per-request design will be; Rust-served
trivial/cached routes are the only route to that class. Full table +
method + load-shedding proof: [`benchmarks/README.md`](benchmarks/README.md).

## Features

| Area | How it feels |
|---|---|
| HTTP | all methods + custom (`methods=("PURGE",)`), `{param}` routes, query/header/cookie access, `@app.error` exception mapping, middleware |
| Websockets | `@app.websocket`, `ws.send_json`, auto-pong, **`ws.pause()`/`ws.unpause()`** flow control, rooms + broadcast, resume-after-drop pattern via the session event log |
| SSE | `@app.sse("/events")` async generator; typed events, ids, `retry:` hints, keep-alive, `request.last_event_id()` resume |
| Uploads | declarative: `max_size="10MB"`, `types=["image/*", ".pdf"]`; streaming multipart parser for large files |
| Downloads | `await darter.send_file(request, path, download=True)` — streaming, Range/206 |
| DI | type-hint driven; `app.provide(Type, factory, scope="app"\|"request"\|"transient")`, lazy, `app.override(...)` for tests |
| Config | `App(config="settings.toml")` — TOML/JSON/YAML, `DARTER_DB__URL` env overrides, typed dataclass validation, `cfg.db.url` |
| Runtime | `app.spawn(...)`, `@app.schedule(seconds)`, `retry`, `CircuitBreaker`, pooled `Upstream` client, `run_blocking` (in `darter.runtime`) |
| Scale | `app.run(workers=N)` SO_REUSEPORT processes, tiered load shedding (Python engine), Rust fast-path static routes |

## Architecture

```mermaid
flowchart LR
    C[Client] --> R[Rust core<br/>parse · route · static fast path]
    R -->|static/health route| C
    R -->|route_id + params| P[Python handler<br/>async, your code]
    P --> R
    R -.->|no wheel installed| F[Pure-Python engine<br/>same API]
```

```
darter/               Python API (stdlib only)
  app.py              App: decorators, DI dispatch, middleware, errors
  http.py             pure-Python asyncio HTTP/1.1 engine (fallback)
  router.py           hash + trie router
  websocket.py sse.py files.py di.py config.py runtime.py sessions.py
crates/darter-core/   Rust: server, http1, router, ws, sse, multipart
crates/darter-py/     PyO3 bridge (abi3): Rust loop calling Python handlers
docs/                 this documentation site (MkDocs Material)
benchmarks/           measured comparisons + runner
tests/                pytest suite over real sockets
```

## Docker

Multi-stage image (maturin wheel build → slim non-root runtime,
`/healthz` healthcheck, `DARTER_WORKERS` env): see
[`examples/Dockerfile`](examples/Dockerfile),
[`examples/docker-compose.yml`](examples/docker-compose.yml) and the
[Docker guide](docs/docker.md).

```bash
docker build -f examples/Dockerfile -t my-darter-app .
docker run -p 8000:8000 -e DARTER_WORKERS=4 my-darter-app
```

## Develop

```bash
pip install -e '.[dev,yaml]'
python -m pytest -q                 # Python engine suite (54+ tests)
cargo test --workspace              # Rust core suite
cargo clippy --workspace --all-targets -- -D warnings
maturin build -m crates/darter-py/Cargo.toml   # build darter._core wheel
python examples/chat.py             # agentic chat example (WS + SSE + upload)
python benchmarks/run.py            # darter vs FastAPI vs Litestar
mkdocs serve                        # docs at http://127.0.0.1:8000
```

## Honest state of v0.1

Alpha. The Rust core, route-id dispatch, workers and static fast path are
tested and benchmarked above. Not yet: TLS/HTTP2, io_uring, durable
session backends, request-body streaming
over the Rust bridge. Sessions are in-memory per worker. The
500K–1M-connection target is architecture, not a measured claim.
Full accounting: [`docs/status.md`](docs/status.md).

## License

MIT — see [`LICENSE`](LICENSE).
