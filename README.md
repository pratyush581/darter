<div align="center">

# ⚡ Darter

### A small, fast, dead-easy async web framework for Python

**FastAPI/Litestar ergonomics · a Rust core · websockets, SSE and uploads as first-class citizens**

[![CI](https://github.com/pratyush581/darter/actions/workflows/ci.yml/badge.svg)](https://github.com/pratyush581/darter/actions/workflows/ci.yml)
[![Docs](https://github.com/pratyush581/darter/actions/workflows/docs.yml/badge.svg)](https://pratyush581.github.io/darter/)
[![PyPI](https://img.shields.io/badge/PyPI-coming%20soon-lightgrey)](https://github.com/pratyush581/darter#install)
[![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13-blue)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Status: alpha](https://img.shields.io/badge/status-alpha%20v0.1-orange)](docs/status.md)

[**Documentation**](https://pratyush581.github.io/darter/) ·
[**Benchmarks**](docs/benchmarks.md) ·
[**Honest status**](docs/status.md) ·
[**Changelog**](CHANGELOG.md) ·
[**Contributing**](CONTRIBUTING.md) ·
🤖 [llms.txt](llms.txt) for coding agents

</div>

Handlers stay plain async Python. Routing, parsing and static routes run in
Rust when the wheel is installed; everything still works — same API — on the
pure-Python engine when it isn't. Built for agentic chat and other long-lived,
streaming workloads: websocket flow control, SSE resume, declarative upload
limits, load shedding, and numbers we publish with their method attached.

## Benchmarks first (measured, not marketing)

Same handler shape in each framework, hello-JSON, keep-alive, access log
off. **2026-12-23, Phase 4 run: 4-core VM, Python 3.12, darter Rust core
(release abi3 wheel), FastAPI/Litestar on uvicorn[standard].**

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
[`benchmarks/README.md`](benchmarks/README.md) for the full Phase 4 run,
p50/p95, baseline and honest read).

Phase 4 (sync-drive for buffered-body awaits like `request.json()`,
counter request ids, TCP_NODELAY/backlog on both engines) fixed the echo
tail: echo went from 8.3–10.5k req/s (pre-Phase-4 baseline, same method)
to 22.4–23.0k, ~2.4× Litestar's echo throughput with a lower p99. Hello
and param routes lead on throughput; Litestar still leads hello/param
p99 at 50 connections — we publish that too. Separately, the Rust static
fast path (`GET /healthz`, no Python per request) measured 49,104 req/s
in the Phase 3 run (5s, same box/client; the Python client saturates
first, so that is a floor, not a ceiling). Nothing here is near 1M req/s
and no Python-per-request design will be; Rust-served trivial/cached
routes are the only route to that class. Full tables, method,
load-shedding proof and quoting rules: [`docs/benchmarks.md`](docs/benchmarks.md) ·
[`benchmarks/README.md`](benchmarks/README.md).

Resource use at the same fixed load (full method + caveats in
[`benchmarks/README.md`](benchmarks/README.md)):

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

## Install

**uv first** (fastest, lockfile included), then Poetry, then pip — pick
the one your project already uses:

```bash
# uv (recommended): adds darter to pyproject.toml + uv.lock
uv add darter
uv add 'darter[yaml]'        # + YAML config support
uv run app.py                # run in the project environment

# Poetry
poetry add darter
poetry add 'darter[yaml]'
poetry run python app.py

# pip (into your active virtualenv)
pip install darter
pip install 'darter[yaml]'
python app.py
```

Already have a `pyproject.toml`? Declare it directly — PEP 621
(uv/pip/pdm/hatch) or Poetry's table:

```toml
# PEP 621
[project]
dependencies = ["darter>=0.1,<0.2"]          # or "darter[yaml]>=0.1,<0.2"
```

```toml
# Poetry
[tool.poetry.dependencies]
darter = { version = "^0.1.0", extras = ["yaml"] }
```

**Version pinning:** Darter is `0.1.x` alpha, and `0.x` minors may break
APIs (see [Support & versioning](#support--versioning)). Pin a range, not
a bare name: `darter>=0.1,<0.2` (equivalently `~=0.1.0`), Poetry
`^0.1.0`. Then `uv sync` / `poetry install` / `pip install .` resolves it
reproducibly.

> **PyPI publication is pending** — the badge above says so on purpose.
> Until it lands (or to hack on Darter itself), install from a checkout:
> `git clone https://github.com/pratyush581/darter && cd darter`, then
> `uv sync` (or `uv pip install -e .`, `poetry install`,
> `pip install -e .`). Optional Rust core wheel from source:
> `uv pip install "maturin>=1.7,<2"`, then
> `maturin build --release -m crates/darter-py/Cargo.toml && uv pip install dist/*.whl`.

Requires Python ≥3.10 (CI: 3.10–3.13). Runtime deps: `msgspec` (stdlib JSON
fallback) and `tomli` on 3.10 only. The Rust core ships as one abi3 wheel
(`darter._core`); without it Darter falls back to its pure-Python asyncio
engine — same API, everything still runs. `app.has_rust_core()` tells you
which engine `app.run()` will use — check it after installing, especially
on **Alpine/musl**: the published wheel is manylinux (glibc), so Alpine
gets the pure-Python engine (or build the wheel from source there).
Debian-based images (`python:3.12-slim`) get the Rust core.

## Quickstart (verified — this exact code is executed in the test suite)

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
uv run app.py            # or: poetry run python app.py / python app.py
curl localhost:8000/users/42?limit=5   # {"user_id": 42, "limit": 5}
curl localhost:8000/healthz            # {"status": "ok"}
curl localhost:8000/docs               # Swagger UI (OpenAPI 3.1 at /openapi.json)
```

> **What this means:** `{user_id}` in the path becomes the `user_id`
> argument, converted to `int` because you annotated it. `limit` comes from
> the query string, defaulting to 10. Returning a `dict` sends JSON.
> That's the whole model — no request/response classes to subclass.

Test it without a server process:

```python
from darter.testing import TestClient

with TestClient(app) as client:
    assert client.get("/users/42", params={"limit": 5}).json() == {
        "user_id": 42, "limit": 5}
```

## Why Darter?

| | Darter | FastAPI | Litestar |
|---|---|---|---|
| Handler style | async Python, type-hint params | async Python, pydantic models | async Python, dataclass/pydantic |
| Server core | **Rust** (PyO3) + Python fallback | uvicorn (httptools/uvloop) | uvicorn |
| Websockets | pause/unpause flow control, rooms, resume pattern | basic | basic + channels |
| SSE | first-class: typed events, ids, retry, keepalive, resume | manual | first-class |
| Upload limits | declarative on the route (`max_size`, `types`) | manual | manual |
| Static/health routes | **served in Rust, zero Python crossing** | Python per request | Python per request |
| OpenAPI | ✅ 3.1 + Swagger/ReDoc at `/docs`, security schemes | ✅ | ✅ |
| Body validation | ✅ dataclass/TypedDict/pydantic/msgspec, 422 | ✅ pydantic | ✅ |
| Errors | RFC 7807 problem details by default | `{"detail": …}` | problem details |
| CORS / header+cookie injection | ✅ built in (`add_cors`, `Header()`, `Cookie()`) | ✅ | ✅ |
| Dependencies | msgspec only (stdlib fallback) | starlette + pydantic + … | several |
| Maturity | **alpha v0.1 — honest ledger in [status](docs/status.md)** | production | production |

If you need TLS/HTTP2 or a decade of production hardening today, use
FastAPI or Litestar. If you need long-lived connections, streaming and
flow control with a Rust hot path — and you can live with alpha — Darter
is built for exactly that.

## Feature grid

| Area | How it feels |
|---|---|
| HTTP | all methods + custom (`methods=("PURGE",)`), `{param}` routes, query params, `Header()`/`Cookie()` injection, `@app.error` exception mapping, middleware |
| Battle-ready | `app.add_cors(...)`, OpenAPI security schemes (api-key/bearer/oauth2) + per-route `security=`, RFC 7807 problem details, graceful shutdown/drain, `/healthz` vs `/readyz` + readiness checks, request timeouts, body limits, `App(prefix="/custom")` mounting — see [battle-ready tutorial](docs/tutorial/battle-ready.md) |
| Websockets | `@app.websocket`, `ws.send_json`, auto-pong, **`ws.pause()`/`ws.unpause()`** flow control, **`await ws.gate(name, timeout=...)`** approval pauses, rooms + broadcast, resume-after-drop via the session event log |
| SSE | `@app.sse("/events")` async generator; typed events, ids, `retry:` hints, keep-alive, `request.last_event_id()` resume |
| Uploads | declarative: `max_size="10MB"`, `types=["image/*", ".pdf"]`; streaming multipart parser for large files |
| Downloads | `await darter.send_file(request, path, download=True)` — streaming, Range/206 |
| DI | type-hint driven; `app.provide(Type, factory, scope="app"\|"request"\|"transient")`, `Depends(factory)` with nesting + generator teardown, lazy, `app.override(...)` for tests |
| OpenAPI | 3.1 generated from routes; Swagger UI `/docs`, ReDoc `/redoc`, `tags=`/`summary=`/`status_code=` per route |
| Logging | structured JSON/pretty, request-id context bound through handler/DI/`spawn`, per-module levels, stdlib bridge, sampled access log (off by default) |
| Config | `App(config="settings.toml")` — TOML/JSON/YAML, env-wise files (`config/{env}.toml`, `DARTER_ENV`), `DARTER_DB__URL` env overrides, typed dataclass validation, `cfg.db.url` |
| Runtime | `app.spawn(...)`, `@app.schedule(seconds)`, `retry`, `CircuitBreaker`, pooled `Upstream` client, `run_blocking` (in `darter.runtime`) |
| Scale | `app.run(workers=N)` SO_REUSEPORT processes, tiered load shedding, Rust fast-path static routes |
| Modern apps | `darter run app:app` CLI (+ dev `--reload`), `App(lifespan=...)` + `on_startup`/`on_shutdown`, `BackgroundTasks` after-response, `app.static_files(...)`, `add_request_id`/`add_gzip`/`add_rate_limit`, templates (Jinja2 extra), cookie set/delete, `api_key_dependency`/`bearer_dependency` — [tutorial](docs/tutorial/modern-apps.md) |
| Testing | `darter.testing.TestClient` — sync, real sockets, ephemeral port |
| Auth | `darter.auth`: OAuth2/JWT verification (JWKS, RS256/ES256 via `darter[auth]` extra, HS256 stdlib), API keys, multi-header tokens, signed session cookies + CSRF; Swagger Authorize runs the real PKCE redirect (`/docs/oauth2-redirect`) — [tutorial](docs/tutorial/auth.md) |
| Kernel | `darter.kernel`: token-bucket rate limiting, idempotency keys, single-flight cache — sharded Rust stores with Python fallback, **per worker** (effective limit = N × configured at workers=N) — [tutorial](docs/tutorial/rate-limit-idempotency-cache.md) |
| Data | signed cursor pagination, durable SQLite jobs (leases/retries/dead letters, single-host), signed webhooks with retries, local + S3 storage with presigned URLs (S3 put is single-part buffered) — [tutorial](docs/tutorial/pagination-jobs-webhooks-storage.md) |
| Platform | tenancy (header/subdomain/path/JWT), audit log with redaction, feature flags with %-rollout + kill switch, deny-by-default read-only admin page (`app.mount_admin(...)`, 404 without a token) — [tutorial](docs/tutorial/tenancy-audit-flags-admin.md) |

## How do I…?

| Question | Answer |
|---|---|
| Run in production / Docker? | [Docker guide](docs/docker.md) + [battle-ready checklist](docs/tutorial/battle-ready.md#checklist) |
| Run on ECS Fargate behind an ALB? | [ECS Fargate guide](docs/ecs.md) — drain timers, `/readyz` vs `/healthz`, workers≈vCPU, proxy headers |
| Run without a `main.py`? | `darter run app:app --host 0.0.0.0 --port 8000 --workers 2` — [modern apps](docs/tutorial/modern-apps.md#cli-darter-run) |
| Examples to copy? | [`examples/`](examples/) — chat, CRUD+sqlite, upload service, each with README + smoke test |
| Dev vs prod config, secrets? | `App(env="prod", config="config/{env}.toml")` / `DARTER_ENV`, secrets via `DARTER_*` overrides — [config](docs/tutorial/config.md) |
| Protect a route? | Security scheme (docs) + `Depends` enforcement (401) — [worked example](docs/tutorial/battle-ready.md#protecting-a-route-end-to-end); JWT/OAuth2/API-key/session auth — [auth tutorial](docs/tutorial/auth.md) |
| Rate-limit / dedupe retries / cache? | `darter.kernel` middleware + `@cache` (Rust stores, per worker) — [tutorial](docs/tutorial/rate-limit-idempotency-cache.md) |
| Durable background job? | `darter.jobs` SQLite queue + worker (single-host) — [tutorial](docs/tutorial/pagination-jobs-webhooks-storage.md) |
| Upload a big file / show progress? | Streaming route + `MultipartParser`/`UploadGuard` — [uploads](docs/tutorial/uploads-downloads.md) |
| Pause for user approval mid-task? | `await ws.gate("approve", timeout=120)` — [websockets](docs/tutorial/websockets.md#pause-for-user-approval-wsgate) |
| Background job / retry / circuit breaker? | In-process: `app.spawn` / `@app.schedule` / `darter.runtime` — [background jobs](docs/tutorial/background-jobs.md); durable: `darter.jobs` |
| Debug with logs? | Structured JSON, `request_id` context — [logging](docs/tutorial/logging.md) |
| Migrate from FastAPI? | [FAQ & migration](docs/faq.md) |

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
darter/               Python API (stdlib + msgspec)
  app.py              App: decorators, DI dispatch, middleware, errors
  http.py             pure-Python asyncio HTTP/1.1 engine (fallback)
  router.py           hash + trie router
  websocket.py sse.py files.py di.py config.py runtime.py sessions.py
  logs.py openapi.py testing.py
  auth.py kernel.py pagination.py jobs.py webhooks.py storage.py
  tenancy.py audit.py flags.py admin.py   (Phase 5 building blocks)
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

## Honest state of v0.1

Alpha. The Rust core, route-id dispatch, workers, static fast path,
OpenAPI, body validation, logging context, the Phase-4 battle-ready
surface (CORS, security schemes, problem details, readiness, timeouts,
prefix mounting) and the Phase-5 building blocks (auth, kernel
rate-limit/idempotency/cache, pagination, durable SQLite jobs,
webhooks, storage, tenancy, audit, flags, admin) are tested; the
handler-path benchmarks above predate Phase 5. Kernel overhead,
measured in-process (`benchmarks/kernel_overhead.py`, best of 3,
100k iterations, same box): rate-limit `try_acquire` 1.78 µs/call
Rust vs 4.26 µs Python fallback; idempotency replay 0.59 vs 0.98 µs;
HS256 JWT verify 34.4 µs, full auth middleware pass 37.4 µs. Not yet:
TLS/HTTP2, io_uring, durable session backends, request-body streaming
over the Rust bridge, shared-store (cross-worker) rate limiting.
Sessions and kernel stores are in-memory per worker; jobs are
single-host SQLite. The 500K–1M-connection target
is architecture, not a measured claim. Full accounting — shipped vs
partial vs planned, with evidence: [`docs/status.md`](docs/status.md).

## Support & versioning

- **Versioning:** [SemVer](https://semver.org). While `0.x`, minor bumps
  may break APIs; breaking changes are called out in
  [`CHANGELOG.md`](CHANGELOG.md) (Keep a Changelog format) with migration
  notes. `1.0` freezes the public API surface documented in
  [`docs/api.md`](docs/api.md).
- **Python support:** 3.10–3.13, tested in CI. Dropping a Python version
  is a minor-version change, announced in the changelog.
- **Support:** best-effort, via
  [GitHub issues](https://github.com/pratyush581/darter/issues) — bug
  reports with a minimal reproduction get fixed fastest. Security reports
  go through [`SECURITY.md`](SECURITY.md), never public issues. There is
  no commercial support or SLA; this is an alpha open-source project.
- **Deprecations:** deprecated APIs warn for at least one minor release
  before removal (once past `0.1`).

## Develop & contribute

```bash
uv sync --extra dev --extra yaml    # or: pip install -e '.[dev,yaml]'
uv run pytest -q                    # Python engine suite (or python -m pytest -q)
cargo test --workspace              # Rust core suite
cargo clippy --workspace --all-targets -- -D warnings
maturin build -m crates/darter-py/Cargo.toml   # build darter._core wheel
python examples/chat/app.py             # agentic chat example (WS + SSE + upload)
python examples/crud_sqlite/smoke_test.py  # example smoke tests (also in suite)
python benchmarks/run.py            # darter vs FastAPI vs Litestar
mkdocs serve                        # docs at http://127.0.0.1:8000
```

Contributions welcome — read [`CONTRIBUTING.md`](CONTRIBUTING.md) (the bar
is honesty: claims verified, snippets executed, benchmarks with method)
and the [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md). Good first issues are
labelled on GitHub; docs fixes are always in scope.

## License

MIT — see [`LICENSE`](LICENSE).
