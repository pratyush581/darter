# Project status

This page is the honest state of the framework: what is implemented, what is
tested, and what is still roadmap work. It is updated alongside the code.

## Implemented and tested

| Area | State |
|---|---|
| HTTP core | Methods (including custom), path params + typed conversion, query/header/cookie access, 404/405/OPTIONS/HEAD semantics, error mapping + custom handlers, middleware, streaming responses, per-request JSON logging |
| Websockets | RFC 6455 server framing, accept/send/receive/close, ping/pong, fragmentation, close codes, pause/unpause flow control, rooms + broadcast, resume via `SessionStore` cursor |
| SSE | Typed events, ids, `retry:` hints, keep-alive comments without cancelling pending events, `last-event-id` resume |
| Uploads | Declarative `max_size` and `types`, streaming multipart parser, `UploadGuard`; Rust core pumps streaming request bodies through a bounded channel and rejects oversized uploads mid-flight |
| Downloads | Streaming `send_file`, `Range`/206/416, `accept-ranges`, `content-disposition` |
| DI | Type-hint driven, param-level, scopes, lazy providers, test overrides |
| Config | YAML/TOML/JSON loader, nested env overrides, typed dataclass validation (Optional/Union, lists, dicts, tuples), `Node` access |
| Runtime | JSON logger, `spawn` fire-and-forget, scheduled jobs, retry with backoff+jitter, circuit breaker, `run_blocking`, pooled `Upstream` client with streaming passthrough; upstream LLM passthrough example (`examples/chat.py`) with a fake-streaming-upstream integration test |
| Load shedding | Three tiers on both engines: immediate admit below soft limit, TTL admission queue between soft and hard, immediate 503 at hard limit; `request.load_level` and `app.load_level` exposed; tested against connection storms |
| Workers | Supervisor forks N workers per slot, each binding SO_REUSEPORT; crashed workers restart with backoff; SIGTERM drains in-flight connections and exits; `handover()` runs successors before draining the old generation; integration test kills a worker mid-session and verifies reconnect+resume from the event log |
| Rust core | HTTP/1.1 server, routing, chunked response streaming, streaming request bodies, websocket framing, SSE formatting, multipart parsing, shedding tiers; batched writes; io_uring accept batching behind the `io-uring` flag (epoll fallback) |
| CI | `cargo test` + clippy, mixed Python/Rust wheel build, `maturin develop` + full pytest with the Rust bridge active, Python 3.10–3.13 pytest + ruff + mypy |

## Not implemented yet

- **`io_uring` reads/writes.** Batched accepts on an io_uring ring and batched
  writes (header+body in one syscall, stream chunks coalesced) are shipped
  behind the `io-uring` feature flag (Linux; runtime epoll fallback). Moving
  per-connection reads and writes onto the ring as well is still to do.
- **Durable session log backends.** `SessionStore.persist` is a hook;
  Redis streams / Postgres / append-only file backends and cross-worker
  shared sessions are not shipped.
- **TLS and HTTP/2** in the Rust core.
- **Zero-copy file I/O** (`sendfile`/`splice`).
- **500K–1M live-connection proof.** The architecture is event-driven with
  bounded buffers and load shedding, but the 8–16 KB per-connection target
  at 500K–1M connections needs dedicated hardware measurements. The CI
  benchmark measures request throughput and idle-connection RSS on a shared
  runner, and `benchmarks/soak.py` measures marginal RSS per connection up
  to tens of thousands of connections locally; see [Benchmarks](benchmarks.md).

## Testing

```bash
pytest -q                                       # Python engine + bridge tests if built
cargo test --workspace --all-targets            # Rust core
cargo clippy --workspace --all-targets -- -D warnings
maturin develop --release -m crates/darter-py/Cargo.toml
pytest -q                                       # full suite with the Rust bridge active
```

The GitHub Actions `bridge` job runs the last two commands, so the Rust core
driving Python handlers is exercised on every push. The pure-Python matrix job
runs the suite on Python 3.10–3.13 with ruff and mypy.
