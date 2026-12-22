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
| Scale | event-driven connection handling and basic connection shedding; multi-worker SO_REUSEPORT, durable session storage, and upstream pool limits are not implemented yet |

## Websocket resume, end to end

Every chat session is an append-only event log (`darter.sessions.SessionStore`).
On drop, the client reconnects with its cursor (`/chat/{id}?after=N`) and the
server replays everything after it. See `examples/chat.py`.

## Running

```bash
pip install -e '.[dev]'
pytest -q                 # python engine test suite
cargo test --workspace    # rust core test suite
maturin build                                # build the mixed Python/Rust wheel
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

- Rust core: HTTP/1.1 server with chunked response streaming, routing,
  websocket framing, SSE formatting and multipart parsing. Streaming request
  bodies are implemented: routes registered with `stream_body=True` get the
  body pumped off the socket through a bounded channel (Content-Length or
  chunked, capped), so upload guards reject oversized uploads mid-flight
  instead of after buffering — exercised against the real engine by
  `crates/darter-core/tests` and, through the PyO3 bridge, by
  `tests/test_bridge.py` in CI (`maturin develop` + pytest). TLS/HTTP2 and
  cross-worker session durability are not implemented.
- Python engine: the reference implementation, with streaming request parsing
  available only when a route opts into `stream_body=True`.
- No 50x comparison or 500K–1M connection benchmark has been run. The current
  code does not implement SO_REUSEPORT worker binding or prove the per-connection
  memory target; those claims need implementation and measured benchmarks.
