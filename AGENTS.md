# AGENTS.md

Instructions for coding agents working in this repo. Darter is a small
async Python web framework (Python ≥ 3.10) with a Rust core
(`darter._core`, PyO3/maturin, abi3 wheel) and a pure-Python fallback
engine that is also the reference implementation. Same API on both
engines.

## Commands

```bash
pip install -e '.[yaml,dev]'        # setup: editable + YAML extra + dev tools
pytest -q                           # Python tests (bare pytest works: tests/__init__.py)
python -m pytest -q tests/test_http.py   # one file
ruff check darter tests             # lint
mypy darter                         # type-check
cargo test --workspace --all-targets
cargo clippy --workspace --all-targets -- -D warnings
maturin build --release --out dist -m crates/darter-py/Cargo.toml   # Rust wheel
python benchmarks/run.py [--seconds 5] [--conns 50]   # needs fastapi/litestar/uvicorn
python benchmarks/smoke.py
mkdocs serve                        # docs preview (pip install "mkdocs-material>=9.5,<10")
mkdocs build --strict               # docs gate, as in CI
python examples/chat/app.py             # agentic chat example
python benchmarks/soak.py --seconds 90  # sustained+churn+slow leak soak
python benchmarks/resources.py          # CPU/RSS/startup/size vs Litestar/FastAPI
```

CI: cargo test + clippy; wheel build + smoke (`has_rust_core()` assert);
pytest on Python 3.10–3.13, ruff/mypy on 3.12. Docs deploy from `main`
via GitHub Pages.

## Architecture map

```
darter/               Python API (pure Python, stdlib only)
  app.py              App, routing decorators, DI wiring, dispatch, WsFacade
  http.py             asyncio HTTP/1.1 engine (fallback), Request/Response/Headers
  router.py           router + params (hash + trie, route ids)
  websocket.py        ws framing, flow control, rooms (Python engine)
  sse.py              SSEEvent, sse_response
  files.py            multipart parser, upload guard, send_file (Range)
  di.py               providers, scopes, lazy proxy
  config.py           YAML/TOML/JSON config, env overrides, typed validation
  runtime.py          retry, CircuitBreaker, Upstream, Scheduler, Shedder
  sessions.py         event-sourced in-memory session log
  errors.py           HTTPError hierarchy, error-handler registry
  logs.py             structured JSON logging, access-log settings
  auth.py             OAuth2/JWT+JWKS, API keys, sessions+CSRF (Phase 5)
  kernel.py           rate-limit/idempotency/cache (Rust stores, per-worker)
  pagination.py       signed cursor pagination (list + SQLite)
  jobs.py             durable single-host SQLite job queue + worker
  webhooks.py         HMAC-signed webhook delivery + retries/DLQ
  storage.py          local + S3 storage, presigned URLs (S3 put buffered)
  tenancy.py          tenant resolution + per-tenant config overlay
  audit.py            audit log, redaction, sinks, middleware
  flags.py            feature flags: rollout, targeting, kill switches
  admin.py            deny-by-default read-only admin page
crates/darter-core/   Rust core: server, http1, router, ws, sse, multipart
crates/darter-py/     PyO3 bindings: Rust event loop calling Python handlers
tests/                pytest suite (real sockets; app.serve = Python engine)
benchmarks/           hello-JSON harness; README.md holds recorded numbers + method
examples/            chat/ (ws+SSE+upload+resume), crud_sqlite/, upload_service/
                     each with README + smoke_test.py (in tests/test_examples.py)
docs/                 MkDocs site; status.md = honest shipped/partial/planned ledger
llms.txt, docs/llms.txt, docs/llms-full.txt   agent-readable API summaries (keep in sync)
```

## Invariants — do not break these

- **Route-id dispatch, no double routing.** The Rust router resolves
  method+path to a route id; Python dispatches by that id and never
  re-routes. Never reintroduce a second routing pass on either side.
- **Static fast path bypasses Python.** `health_route()` /
  `static_route(...)` / `@app.static(...)` are prebuilt bytes served
  without handler, middleware, DI, or access log; on the Rust engine
  without crossing into Python. This is the only path to very high
  req/s — a Python handler per request cannot do 1M req/s/box.
- **Access log off by default** on both engines (opt-in:
  `App(access_log=True|0.1)`, config key, `DARTER_ACCESS_LOG`).
  Benchmarks run with it off everywhere; keep it that way.
- **Same API on both engines.** `app.run()` uses Rust if `darter._core`
  is importable, else Python; `app.serve()` is always Python. A feature
  working on only one engine is a bug or must be labelled partial in
  `docs/status.md`.
- **Workers are shared-nothing.** `app.run(workers=N)` = N SO_REUSEPORT
  processes; rooms, sessions, app-scope DI, scheduler jobs are per-worker.
- **Tiny footprint.** No new runtime dependencies without strong reason
  (current: `msgspec` for hot-path JSON with stdlib fallback, `tomli` on
  3.10; PyYAML only via the `yaml` extra).

## Rules

- **Never claim shipped without a test.** "Shipped" = code path exists,
  reachable via the public API, covered by a test. Run
  `python -m pytest -q` (plus ruff/mypy; cargo test + clippy for Rust)
  before reporting done, and report the actual output.
- **Update `docs/status.md`** in the same change whenever
  shipped/partial/planned status moves — including when a change makes
  an existing claim less true. README/site copy must not outrun it.
- **Verify every docs snippet by running it** against the current API
  before committing (serve on an ephemeral port and make the request
  for server snippets). Known traps: `send_file` must be awaited;
  websocket `receive()` close is a 3-tuple `("close", code, reason)`;
  `retry`/`CircuitBreaker`/`Upstream`/`run_blocking` import from
  `darter.runtime`, not top-level; declarative `max_size`/`types` are
  not enforced on `stream_body=True` routes; `app.broadcast` includes
  the sender and silently no-ops if the Rust wheel is installed but
  `app.serve()` (Python) is serving.
- **Honest benchmarks.** Every number carries its method: box/CPU,
  workers, tool, connections, duration, warmup, access log off.
  Same-box asyncio-client numbers are comparisons, not ceilings
  (client-bound at high RPS). Never extrapolate to 1M req/s or
  500K–1M connections; those are unproven architecture, not results.
- **Never invent APIs** in code, docs, or answers. Absent by design or
  not yet built: request-body validation beyond model params (dataclass/
  TypedDict/pydantic/msgspec body params ARE validated, 422 on failure),
  `app.url_for` (it is `app.router.url_for`), `APIRouter`-style
  grouping, `{id:int}` converters, multi-value query params,
  durable/cross-worker sessions, TLS/HTTP2, shared-store rate
  limiting, cross-host job queue, S3 multipart upload. (Built in, do
  not document as absent: CORS, request-id/gzip/rate-limit middleware,
  lifespan + `on_startup`/`on_shutdown`, `{name:path}` catch-all
  routes + `app.static_files`, header/cookie/query injection,
  background tasks, templates, cookie set/delete, api-key/bearer/
  oauth2 helpers, `darter run` CLI, and Phase 5: JWT/JWKS + API-key +
  session auth with Swagger PKCE redirect, kernel
  rate-limit/idempotency/cache, cursor pagination, durable SQLite
  jobs, signed webhooks, local/S3 storage, tenancy, audit, feature
  flags, deny-by-default admin.) Document absences as absences.
- **Exact signatures.** `docs/api.md` and `llms*.txt` carry exact
  signatures with defaults; if you change a signature, update them in
  the same change, and keep `llms.txt` and `docs/llms.txt` identical.
- Prefer deleting code to adding it; one behaviour change per PR, with
  its tests, docs, and status updates included.
