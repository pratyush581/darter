# Darter

The small, fast, dead-easy web framework: FastAPI/Litestar ergonomics with a
Rust core and a tiny footprint, with websockets, SSE and file upload/download
as first-class features. Built for an agentic chat app at the scale of
millions of users: long-lived sessions, streamed LLM tokens, event-sourced
resume after drops, tiered load shedding.

```python
import darter

app = darter.App()

@app.get("/users/{user_id}")
async def get_user(user_id: int, limit: int = 10, db: Database = darter.DI(Database)):
    return {"user_id": user_id, "limit": limit}

darter.App(...).run()  # or app.run("0.0.0.0", 8000)
```

Zero runtime dependencies; the Python API needs nothing but the standard
library. The HTTP/routing/websocket/SSE/multipart hot path is Rust
(`darter._core`, built with maturin, one abi3 wheel per platform); when the
wheel is not installed Darter falls back to its pure-Python engine — same
API, everything still runs.

## Highlights

| Area | How it feels |
|---|---|
| HTTP core | all methods + custom (`methods=("PURGE",)`), `{param}` routes, query/header/cookie access, exception→response mapping via `@app.error` |
| Websockets | `@app.websocket`, `ws.send_json`, close codes, auto-pong, **`ws.pause()` / `ws.unpause()`** flow control, rooms + broadcast, **resume after drop** via the event-sourced session log |
| SSE | `@app.sse("/events")` returning an async source; typed events, ids, `retry:` hints, keep-alive comments, `request.last_event_id()` for resume |
| Uploads | declarative on the route: `max_size="10MB"`, `types=["image/*", ".pdf"]`; streaming multipart parser |
| Downloads | `darter.send_file(request, path, filename=..., download=True)` — streaming, Range/206, content-disposition |
| DI | type-hint driven; `app.provide(Type, factory, scope="app"|"request"|"transient")`, lazy providers (`DI(T, lazy=True)`), test overrides `app.override(Type, fn)` |
| Config | `App(config="settings.yaml")` — YAML/TOML/JSON, `DARTER_DB__URL`-style env overrides, typed access (`cfg.db.url`) |
| Runtime | structured JSON logging per request, `app.spawn(...)` fire-and-forget, `@app.schedule(seconds)` jobs, `retry()` with backoff+jitter, `CircuitBreaker`, pooled `Upstream` client with streaming passthrough, `run_blocking()` off the loop |
| Scale | one tokio task per connection (no thread-per-connection), tiered load shedding, `app.run(workers=N)` SO_REUSEPORT worker processes (both engines), Rust fast-path static routes (`app.health_route()`, `app.static_route(...)`, `@app.static(...)`) served without crossing into Python |

## Websocket resume, end to end

Every chat session is an append-only event log (`darter.sessions.SessionStore`).
On drop, the client reconnects with its cursor (`/chat/{id}?after=N`) and the
server replays everything after it. See `examples/chat.py`.

## Running

```bash
pip install -e '.[dev]'
pytest -q                 # python engine test suite
cargo test --workspace    # rust core test suite
maturin build -m crates/darter-py/Cargo.toml   # build darter._core
python examples/chat.py   # the agentic chat example
```

## Layout

```
darter/               Python API (pure Python, stdlib only)
  http.py             asyncio HTTP/1.1 engine (fallback)
  router.py router + params
  websocket.py        ws framing, flow control, rooms
  sse.py files.py di.py config.py runtime.py sessions.py
crates/darter-core/   Rust core: server, http1, router, ws, sse, multipart
crates/darter-py/     PyO3 bindings: Rust event loop calling Python handlers
tests/                pytest suite (real sockets)
.github/workflows/    CI: cargo test/clippy, maturin wheel, pytest matrix
```

## Honest state of v0.1

- Rust core: HTTP/1.1 server (buffered bodies, chunked streaming responses),
  hash+trie router with route-id dispatch (Python never re-routes),
  websocket framing + flow control, SSE formatting, multipart parsing,
  static fast-path routes, SO_REUSEPORT workers — all tested. PyO3 bridge
  is wired end to end (abi3 wheel); request-body streaming over the
  bridge and io_uring are next. Full honest accounting: `docs/status.md`;
  measured numbers: `benchmarks/README.md`.
- Python engine: fully featured (it is the reference implementation and the
  fallback).
- The 500K–1M connection numbers need real hardware benches; the
  architecture (event-driven, shared-nothing workers, shedding) is in place
  for them.
