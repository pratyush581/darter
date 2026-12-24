# Darter status — shipped vs partial vs planned

Honest state of the code, checked against the README's claims. This is a
snapshot through Phase 3 (`feat/phase3-perf` on main `30de563`): msgspec
JSON, sync-drive no-await handlers, one tokio thread/worker, Rust
SSE/multipart on the App path, WS split halves, admission tiers,
OpenAPI 3.1 + Swagger/ReDoc, body-model validation, sync TestClient.
Phase 2 items were verified by cargo/pytest suites and a same-box benchmark
run (see `benchmarks/README.md`); the rest is code inspection: "shipped" below means the code path exists in
the tree and is reachable through the public API, with test coverage noted
where it exists. Anything not verified that way is labelled partial, planned,
or not started.

Labels:

- **Shipped** — implemented and reachable; caveats, if any, are minor.
- **Partial** — implemented in one engine only, reachable only in a narrower
  form than the README implies, or present but with a known functional gap.
- **Planned / in progress** — named work, not yet in the inspected tree.
- **Not started** — no code; at most a mention in docs or comments.

## Summary

| Area | Status | Evidence |
|---|---|---|
| Rust HTTP/1.1 core | Shipped (buffered bodies) | `crates/darter-core/src/http1.rs`, `server.rs`, `types.rs` |
| Rust router | Shipped (static hash map + segment trie; route-id dispatch, no double routing) | `crates/darter-core/src/router.rs`, `darter/app.py` (`_rust_entry`) |
| Rust websockets | Shipped (split reader/writer halves; send never blocks on recv) | `crates/darter-core/src/ws.rs`, `crates/darter-py/src/lib.rs`, `darter/app.py` (`WsFacade`) |
| Rust SSE | Shipped (Rust formatting on both engines when wheel present; Python fallback) | `crates/darter-core/src/sse.rs` |
| Rust multipart | Shipped buffered (upload guard + Request.parts()/multipart() parse in Rust; parity-tested) | `crates/darter-core/src/multipart.rs`, `crates/darter-py/src/lib.rs` (`PyRequest.multipart`) |
| PyO3 bridge | Shipped for HTTP + streaming responses; partial overall | `crates/darter-py/src/lib.rs` |
| Python fallback engine | Shipped (reference implementation) | `darter/http.py`, `darter/websocket.py`, `darter/router.py` |
| WS pause / rooms / resume | Shipped on Python engine; partial on Rust | `darter/websocket.py`, `darter/app.py`, `darter/sessions.py`, `examples/chat.py` |
| SSE retry / keepalive / Last-Event-ID | Shipped (Python layer, both engines) | `darter/sse.py`, `darter/app.py` (`App.sse`) |
| Uploads | Partial (engine-dependent enforcement) | `darter/files.py`, `darter/app.py` (`_check_upload`), `darter/http.py` |
| Downloads + Range | Shipped, single-range only, no sendfile | `darter/files.py` (`send_file`) |
| Config YAML/TOML/JSON/env/typed | Shipped with dependency caveats | `darter/config.py`, `pyproject.toml` |
| DI scopes / lazy / overrides | Shipped, narrow (no nested deps, no teardown) | `darter/di.py`, `darter/app.py` |
| Middleware / errors | Shipped for HTTP; not for websockets | `darter/app.py`, `darter/errors.py` |
| spawn / schedule / retry / circuit / upstream | Shipped (Python only, not top-level exports) | `darter/runtime.py`, `darter/app.py` |
| Load shedding | Shipped tiers admit/TTL-queue/503+Retry-After, proof run recorded | `darter/runtime.py` (`Shedder`), `crates/darter-core/src/server.rs` |
| SO_REUSEPORT workers | Shipped both engines (fork workers; per-worker state) | `darter/app.py` (`App.run`), `darter/http.py` |
| io_uring | Not started | mention only in `README.md` |
| TLS / HTTP2 (server) | Not started | no code in `crates/` or `darter/`; client TLS only in `darter/runtime.py` (`Upstream`) |
| sendfile | Not started | `darter/files.py` reads via `asyncio.to_thread` |
| Session backends | Partial (in-memory + persist hook; no real backend) | `darter/sessions.py` |
| Benchmarks | Shipped harness + recorded same-box results (client-bound; see README) | `benchmarks/` |
| 500K–1M connections | Not demonstrated | 2,000 idle conns measured at 6.6 KB/conn RSS; defaults cap at 100K |
| abi3 wheel | Shipped config (`abi3-py310`; one CI platform, no publish step) | `crates/darter-py/Cargo.toml`, `crates/darter-py/pyproject.toml`, `.github/workflows/ci.yml` |

## Rust core

### HTTP/1.1 — shipped, buffered request bodies

`crates/darter-core/src/http1.rs` + `server.rs`: tokio server, one task per
connection, buffered per-connection reader (`ConnReader`, 8 KiB reads) that
keeps leftover bytes for the body, pipelined requests, and websocket upgrade
frames. Keep-alive, HEAD body suppression, 100-continue, chunked request
bodies (trailers consumed), strict framing (duplicate/conflicting
Content-Length vs Transfer-Encoding rejected, chunk terminators checked),
header/line/body limits (16 KiB line, 128 headers, `max_body`), header and
idle timeouts, `TCP_NODELAY`. Responses: fixed bodies with Content-Length,
stream bodies chunked; a streamed response closes the connection rather than
reusing it. Covered by `crates/darter-core/tests/core.rs` (end-to-end,
pipelining, 100-continue, framing).

Limits, honestly:

- Request bodies are fully buffered (`Request.body: Vec<u8>` in
  `crates/darter-core/src/types.rs`); there is no streaming request body over
  the Rust core or the bridge. The README says this ("buffered bodies …
  request-body streaming over the bridge … next") and it is still true.
- HTTP/1.0 and 1.1 only; any other version is rejected in `parse_version`.
- 404/405/auto-OPTIONS are answered inside the Rust server
  (`crates/darter-core/src/server.rs`) and close the connection without
  consuming a request body. They never reach Python, so a custom
  `@app.error(NotFound)` / `@app.error(MethodNotAllowed)` handler and a
  registered `@app.options(...)` handler are unreachable on the Rust engine
  (they work on the Python engine; see `tests/test_regressions.py`).
- The `Date` header is recomputed from the system clock on every response
  (`http_date()` in `http1.rs`); there is no per-second cache on the Rust
  side yet (the Python engine has one in `darter/http.py`). A cached Date is
  Phase 2, shipped on `feat/rust-hotpath-workers`.
- Response writes are separate `write_all` calls for head and body, and
  three per streamed chunk (`write_chunk` in `http1.rs`); no vectored write
  yet. Vectored write is Phase 2, shipped on `feat/rust-hotpath-workers`.
- Path percent-decoding also turns `+` into a space and is lossy UTF-8
  (`percent_decode` in `http1.rs`); query parsing keeps one value per key
  (`parse_query`). The Python engine differs slightly on both.

### Router — partial

`crates/darter-core/src/router.rs`: `{param}` segment captures, method
matching, 405 allowed-methods, HEAD→GET fallback, websocket routes. It is a
linear scan over a `Vec<Route>` with a segment comparison per route — no
trie, no static-route table. A trie router is Phase 2, shipped on
`feat/rust-hotpath-workers`.

Bigger structural point: on the Rust engine every request is routed twice.
Rust resolves method+path to decide 404/405/upgrade, then the single shared
Python entry re-resolves against the Python router to find the handler
(`_rust_entry` / `_rust_ws_entry` in `darter/app.py`; one `http_handler`
closure for all routes in `build_router`, `crates/darter-py/src/lib.rs`).
Route-id dispatch with no double routing is Phase 2, shipped on
`feat/rust-hotpath-workers`. Until it lands, "routing is in Rust" is only
half true for App users: Rust does the first pass, Python does the deciding
pass, and the Python pass is also where path params are finally taken from.

Also: a path registered as both a GET route and a websocket route resolves
to whichever was registered first (`resolve` in `router.rs`; same in
`darter/router.py`).

### Websockets (Rust) — framing shipped, bridge partial

`crates/darter-core/src/ws.rs`: RFC 6455 server framing — handshake
(hand-rolled SHA-1/base64, subprotocol echo of the first offered protocol),
masked-frame decoding, fragmentation reassembly, auto-pong, close codes and
echo, RSV/opcode/UTF-8 validation, 16 MiB message cap, pending pre-upgrade
bytes consumed first. Echo is covered end-to-end in
`crates/darter-core/tests/core.rs`. No permessage-deflate or other
extensions; unmasked client frames are tolerated rather than rejected.

The bridge/facade layer is where it is partial (details under
"WS pause / rooms / resume" below): the Python-facing object in
`crates/darter-py/src/lib.rs` exposes `recv`, while `WsFacade.receive()` in
`darter/app.py` calls `receive()` — so `await ws.receive()` in a handler
does not reach the Rust implementation as inspected. Sends work
(`send_text`/`send_binary`/`close` line up).

### SSE (Rust) — formatter only

`crates/darter-core/src/sse.rs` is an `SseEvent` wire formatter (data/event/
id/retry, multi-line data) plus a `keep_alive()` comment helper that nothing
calls. It is exposed to Python as `darter._core.sse_format`
(`crates/darter-py/src/lib.rs`) but the App does not use it: SSE responses
are formatted by `darter/sse.py` on both engines and streamed through the
bridge as ordinary chunked bytes. So "SSE hot path is Rust" is not currently
true for App users; the Rust piece is a tested formatter
(`crates/darter-core/tests/core.rs`), not the serving path.

### Multipart (Rust) — buffered parser, not on the App path

`crates/darter-core/src/multipart.rs`: parses a fully-buffered body into
parts (name/filename/content-type/data). It is not a streaming parser — the
module comment says so — and it does a naive window search for boundaries.
Reachable from Python only as `PyRequest.multipart()`
(`crates/darter-py/src/lib.rs`), which the App never calls: `_rust_entry`
rebuilds a Python `Request` from the buffered body, and upload type checks
re-parse with the Python `MultipartParser` (`_check_upload` in
`darter/app.py`). Direct `darter._core` users can call it; App users get the
Python parser on both engines.

## PyO3 bridge — shipped for HTTP, with sharp edges

`crates/darter-py/src/lib.rs`: `CoreServer` (add routes, set entry points,
configure `max_body`/`max_connections`/`idle_timeout`, blocking `serve`),
`PyRequest`/`PyResponse`/`PyWebSocket`, and a `PyChunkSource` that iterates
a Python async generator chunk by chunk for streaming responses (no
whole-response buffering). Handlers run on a background asyncio loop thread
(`_bg_loop` in `darter/app.py`) and are scheduled onto it via
`pyo3-async-runtimes` TaskLocals; the GIL is released while serving.

Known gaps as inspected:

- Double routing (above): the bridge carries no route identity into Python.
  Route-id dispatch is Phase 2, shipped on `feat/rust-hotpath-workers`.
- No streaming request bodies: the whole body crosses as `bytes`
  (`request.body = bytes(py_request.body)` in `darter/app.py`), so
  `stream_body=True` routes and `request.body_stream()` streaming only work
  on the Python engine.
- Rebuilt Python requests lose some fields on the Rust engine:
  `client_addr` is `None`, `version` is hard-coded `"HTTP/1.1"`
  (`_rust_entry` in `darter/app.py`).
- `App.run(workers>1)` on the Rust engine logs a warning and runs one
  process (`darter/app.py`). Rust SO_REUSEPORT workers are Phase 2, shipped on `feat/rust-hotpath-workers`.
- `CoreServer.serve` binds a single `host:port` string; there is no
  graceful-shutdown handle, and no shutdown hooks on either engine
  (`on_start` exists in `darter/app.py`; nothing symmetric).
- A Rust panic in release builds aborts the host Python process
  (`panic = "abort"` in the workspace `Cargo.toml`, noted there).
- The websocket facade mismatch (`receive` vs `recv`) and lock behaviour
  below.

## Python fallback engine — shipped, and it is the reference

`darter/http.py` (asyncio HTTP/1.1 server), `darter/router.py`,
`darter/websocket.py`, `darter/sse.py`, `darter/files.py`. When
`darter._core` is not importable, `App.run` uses this engine with the same
decorator API (`darter/app.py`). The pytest suite (`tests/`, real sockets
via `tests/conftest.py`) exercises this engine: `TestClient` calls
`app.serve(...)`, which is always the Python engine. There is no equivalent
pytest pass over the Rust engine; Rust coverage is `cargo test` on
`darter-core` plus a CI wheel smoke test that only imports and checks
`has_rust_core()` (`.github/workflows/ci.yml`).

"Same API, everything still runs" (README) is mostly true but not exact.
Known engine divergences as inspected:

- Streaming request bodies (`stream_body=True`): Python only.
- Registered OPTIONS handler and custom 404/405 error handlers: Python only
  (Rust answers first, above).
- `workers>1`: Python only (SO_REUSEPORT); Rust warns and runs one process.
- Upload size cap: on the Python engine a route `max_size` raises the body
  cap for that route (`darter/http.py`); on Rust the bridge is configured
  with the app-level `max_body` only (`_run_rust` in `darter/app.py`), so a
  route declaring `max_size="10MB"` under the default 1 MiB app cap is
  rejected with 413 by Rust before the handler or the route check runs.
- Load-shedding level flag (`app.shedder.level`): Python only; the Rust
  server sheds on its own counter and never updates the Python `Shedder`.
- `request.client_addr` / `request.version`: real on Python, `None` /
  hard-coded on Rust.
- Websocket `receive()` / pause / rooms behaviour: see below.

## Websockets: pause, rooms, resume

Python engine — shipped. `darter/websocket.py`: `pause()`/`unpause()`
(aliased `continue_flow`) stop socket reads so TCP backpressure reaches the
client while sends continue; `Rooms` with join/leave/broadcast and a
`skip_slow` mode that writes without draining; close codes, auto-pong,
fragmentation. `WsFacade` in `darter/app.py` is the handler-facing API
(`accept`, `send`, `send_json`, `receive`, `pause`, `unpause`, `close`,
`join`, `leave`). Tested in `tests/test_websocket.py` (echo/close, ping,
pause/resume flow control, rooms broadcast, resume from session log).

Rust engine — partial, three concrete problems as inspected:

1. `WsFacade.receive()` calls `self._impl.receive()`, but `PyWebSocket`
   (`crates/darter-py/src/lib.rs`) names the method `recv`. Handler code
   doing `await ws.receive()` — including `examples/chat.py` — does not
   work on the Rust engine as inspected.
2. `PyWebSocket` wraps the socket in a tokio `Mutex`, and `recv` holds the
   lock across the whole blocking receive. A concurrent `send_text`,
   `pause`, `unpause`, or `close` from another task (e.g. a room broadcast
   while the handler is blocked in receive, or a spawned unpause) waits for
   the lock until a message arrives. In `darter-core` itself, `pause()`/
   `unpause()` take `&mut self` (`crates/darter-core/src/ws.rs`), so they
   cannot be called while a `recv()` borrow is outstanding either; the
   watch-channel mechanism exists but there is no split handle to drive it
   concurrently.
3. `WsFacade.pause()`/`unpause()` are synchronous and discard the awaitable
   that `PyWebSocket.pause`/`unpause` return, so completion (and errors)
   are unobserved even when the lock is free.

Rooms on Rust are a Python-side global dict of facades (`_RUST_ROOMS` in
`darter/app.py`), shared across `App` instances in the process, not per-app.
Broadcast is sequential `await` per member and `skip_slow` is accepted but
ignored (the code says so). Membership cleanup on disconnect is missing on
the Rust path: `_rust_ws_entry` closes the socket but never calls
`leave_all_rooms()` (the Python path does), so stale facades stay in rooms
until a broadcast send to them fails.

Resume after drop — partial by design, and the README oversells it slightly.
What exists is `SessionStore` (`darter/sessions.py`): an in-memory
append-only event log with sequence numbers, `events(after_seq=...)` replay,
and `trim_before`. The framework does not wire it into websockets or SSE:
replay-on-reconnect is handler code, demonstrated in `examples/chat.py`
(`?after=N` cursor, replay, then live loop) and tested at the store level
(`tests/test_runtime.py`, `tests/test_websocket.py`). There is no automatic
resume, no client protocol, and no durability (see session backends).

## SSE: retry, keepalive, Last-Event-ID — shipped (Python layer)

`darter/sse.py` + `App.sse` in `darter/app.py`: typed events, ids,
per-event and response-level `retry:` hints, keep-alive comment pings on a
timer that does not cancel the pending event, `request.last_event_id()` for
the reconnect cursor, `cache-control: no-cache` / `x-accel-buffering: no`
headers. Works on both engines because it is a Python async generator
streamed as chunked bytes. Tested in `tests/test_sse.py` and
`tests/test_regressions.py`.

Caveats: resume/replay is the handler's job (read `last_event_id()`, replay
from `SessionStore` or elsewhere — `examples/chat.py` shows the pattern,
including a 0.5 s polling live tail; there is no pub/sub push). The Rust
SSE formatter exists but is unused by the App (above). Streamed responses
close the connection on both engines rather than returning it to keep-alive.

## Uploads and downloads

Uploads — partial. What is shipped:

- Declarative route options `max_size="10MB"` and `types=["image/*", ".pdf"]`
  (`App._add` in `darter/app.py`; `parse_size`/`validate_type` in
  `darter/files.py`).
- A genuinely streaming Python multipart parser (`MultipartParser` in
  `darter/files.py`): chunk-boundary-safe, boundary look-alikes in part
  bodies handled, preamble/epilogue ignored. Tested incrementally in
  `tests/test_files.py` and `tests/test_regressions.py`.
- Buffered-body enforcement: `_check_upload` in `darter/app.py` checks total
  size and per-file-part types before the handler runs.

Gaps:

- With `stream_body=True` (Python engine), `_check_upload` deliberately
  returns early and the framework enforces nothing: the handler must wire
  `MultipartParser` + `UploadGuard` itself, as `examples/chat.py` does.
  The declarative options alone do not protect a streaming route.
- On the Rust engine there is no streaming upload at all (buffered body,
  app-level cap; route `max_size` above the app cap is unreachable, above),
  and type checking re-parses the buffered body with the Python parser.
- The `darter/files.py` module docstring shows `request.multipart()` and
  `request.save_files(...)`; neither method exists on `Request`
  (`darter/http.py`). That part of the documented API is not started.
- Type validation is by declared content-type/extension only; no content
  sniffing. Non-file form fields are not type-checked.

Downloads — shipped, narrow. `send_file` in `darter/files.py`: streaming
file body (256 KiB chunks read via `asyncio.to_thread`), single `Range`
with 206/`content-range`, suffix and open-ended ranges, 416 for
unsatisfiable, `accept-ranges`, content-disposition when `download=True`,
guessed or explicit media type. Tested in `tests/test_files.py`.

Gaps: multi-range requests silently serve only the first range; no
`ETag`/`Last-Modified`/conditional requests (`If-Range`, `If-None-Match`);
an unparseable `Range` returns 416 rather than being ignored; the computed
length is never sent as `content-length` (the stream goes out chunked);
the download filename is interpolated into the header without sanitising
quotes. No sendfile (below) — every chunk crosses a thread hop and, on the
Rust engine, the PyO3 chunk bridge.

## Config — shipped, with dependency caveats

`darter/config.py`: `load_config` for JSON, TOML, YAML by extension;
`apply_env_overrides` (`DARTER_DB__URL` → `db.url`, scalar parsing for
bool/null/int/float); `validate` onto a dataclass tree (nested dataclasses,
`Optional`/unions, list/tuple/set/dict fields, bool-vs-int strictness) or an
attribute-access `Node` when no schema is given, so `cfg.db.url` works
either way. `App(config=path_or_dict, config_schema=...)` applies env
overrides and picks up `log_level`/`access_log`/`debug` keys
(`darter/app.py`). Tested in `tests/test_config.py` and
`tests/test_regressions.py`.

Caveats: "zero runtime dependencies" (README) holds only for JSON config on
Python ≥3.11. YAML needs the `yaml` extra (PyYAML) and TOML on Python 3.10
needs `tomli` (`pyproject.toml`); the maturin wheel metadata
(`crates/darter-py/pyproject.toml`) declares neither. Typed validation does
not coerce (a string `"8080"` for an `int` field fails; env values are
scalar-parsed first, which covers the common case), unknown keys are
silently ignored, and a config file whose top level is not a mapping (e.g.
empty YAML) is not handled gracefully. Env override prefix is fixed to
`DARTER` through `App`, so unrelated `DARTER_*` variables (e.g.
`DARTER_ACCESS_LOG`) also land in the config tree.

## Dependency injection — shipped, narrow

`darter/di.py` + dispatch in `darter/app.py`: type-hint-driven injection,
explicit `DI(Type)` / `DI(Type, lazy=True)` markers, scopes `app` /
`request` / `transient`, sync or async factories, `app.override(Type, fn)`
for tests (inherits the provider's scope unless forced; evicts the cached
app instance), provider lookup by name for unresolvable string annotations.
Handler call plans are cached at registration (`_build_call_plan`).
Tested in `tests/test_http.py` and `tests/test_regressions.py`.

Limits: factories take no arguments — no nested/transitive dependencies and
no request object passed to factories. No teardown/cleanup hooks for
scoped instances. The lazy proxy is only awaitable; attribute access on it
does not resolve. App-scope first resolution is not locked, so concurrent
first requests can construct an app-scoped provider more than once.
`reset_overrides` exists on `Providers` but is not exposed on `App`.

## Middleware, errors, spawn, schedule, retry, circuit, upstream

All shipped, all Python-layer (so they behave the same on both engines,
since handlers always run in Python), in `darter/app.py`, `darter/errors.py`,
`darter/runtime.py`, `darter/logs.py`. Note `retry`, `CircuitBreaker`,
`Upstream`, `run_blocking`, `SessionStore`, and `Rooms` are not exported
from `darter/__init__.py`; import them from `darter.runtime` /
`darter.sessions` / `darter.websocket`.

- Middleware: `@app.middleware` chain, `mw(request, next_call)`, outermost
  first. HTTP dispatch only — websocket handlers bypass middleware.
- Errors: `@app.error(ExcType)`, sync or async handlers, most-specific MRO
  match, `HTTPError` subclasses with statuses, unhandled → logged 500 (or
  re-raise with `debug=True`). Caveat: Rust-engine 404/405/auto-OPTIONS
  bypass this entirely (above).
- `app.spawn(coro)`: fire-and-forget with error logging. Returns an
  `asyncio.Task` on the Python engine and a concurrent `Future` on the Rust
  engine (background loop thread) — callers should not assume one type.
- `@app.schedule(seconds)`: interval jobs, errors logged, job keeps its
  schedule; first run is after one interval. No cron expressions, no
  jitter, no overlap protection if a job outruns its interval (it just
  delays the next run, since the loop is sequential), and no stop on
  shutdown via `App.run`.
- `retry()`: exponential backoff with jitter, exception filter. Tested in
  `tests/test_runtime.py`.
- `CircuitBreaker`: consecutive-failure threshold, open → half-open probe
  after `reset_timeout`. Half-open admits all concurrent callers, not a
  single probe. Tested in `tests/test_runtime.py`.
- `Upstream`: pooled HTTP/1.1 client, keep-alive reuse, streaming
  passthrough (`request_stream`), buffered `request` with whole-call
  timeout, retry + breaker wrapping, base-URL path prefix, IPv6 literals,
  and client-side TLS for `https://` bases via asyncio's default SSL
  context. Tested against a real Darter server in `tests/test_runtime.py`
  and `tests/test_regressions.py`. Limits: `pool_size` caps idle pooled
  connections, not concurrent connections (it connects unbounded when the
  pool is empty); retries apply to non-idempotent methods too; request
  bodies are `bytes` only (no streaming upload); response headers collapse
  to a dict (duplicate `set-cookie` lost); no redirects; `request_stream`
  has no timeout parameter.
- Logging: structured JSON lines (`darter/logs.py`), access log off by
  default, opt-in full or deterministically sampled, pluggable sink. The
  README's "structured JSON logging per request" needs that opt-in.

## Load shedding — partial

Two separate mechanisms, neither is the README's "503 new conns → degraded →
minimal" as automatic behaviour:

- Python engine: `Shedder` in `darter/runtime.py` (soft 50K, hard 100K by
  default, not configurable through `App`). New connections get 503 only at
  the hard limit. Crossing the soft/90% thresholds only sets
  `app.shedder.level` (1/2); nothing in the framework degrades behaviour —
  handlers must read the flag and degrade themselves. Tier logic is unit
  tested (`tests/test_runtime.py`); the 503 path is in `darter/http.py`.
- Rust engine: `crates/darter-core/src/server.rs` counts busy connections
  and answers 503 immediately once the count reaches `shed_at` (0.95) of
  `max_connections` (default 100,000). One tier, no level flag, and the
  Python `Shedder` is not updated. `App` does not expose either knob:
  `_run_rust` configures only `max_body` and `idle_timeout`, so the Rust
  defaults always apply through the App. The check-then-increment is not
  atomic, so the cap can overshoot slightly under a connection burst.

## SO_REUSEPORT workers

- Python engine: shipped. `App.run(workers=N)` spawns N−1 daemon processes
  plus the main process, each binding with `reuse_port=True`
  (`darter/app.py`, `darter/http.py`). Unix only, as with SO_REUSEPORT
  generally; no supervision, restart, or graceful drain of workers.
- Rust engine: not in the inspected tree. `workers>1` logs
  `workers_ignored_rust_engine` and runs one process. The core's `serve`
  comment (`crates/darter-core/src/server.rs`) describes callers creating N
  SO_REUSEPORT listeners, but nothing creates them. Rust SO_REUSEPORT
  workers are Phase 2, shipped on `feat/rust-hotpath-workers`.
- Rust fast-path static/cached routes (serving trivial/cached responses
  without entering Python) are likewise Phase 2, shipped on
  `feat/rust-hotpath-workers`; in the inspected tree every matched route
  enters Python.

## Not started

- **io_uring** — no code, no dependency (`Cargo.toml`,
  `crates/darter-core/Cargo.toml` depend only on tokio/futures-core). The
  README lists it as "next"; that is a plan, not a start.
- **Server TLS** — no certificate config, no TLS listener in either engine.
  Terminate TLS in front (proxy/load balancer). The only TLS in the tree is
  client-side in `Upstream` (`darter/runtime.py`).
- **HTTP/2** (and HTTP/3) — no code; HTTP/1.0/1.1 only, and the Rust core
  rejects other versions outright.
- **sendfile / zero-copy file serving** — `send_file` reads chunks in a
  thread (`darter/files.py`); the Rust core has no file-serving path at all.
- **abi3 wheel** — the README claims "one abi3 wheel per platform", but
  nothing enables it: `pyo3` is built with only the `extension-module`
  feature (`crates/darter-py/Cargo.toml`) and
  `crates/darter-py/pyproject.toml` has no abi3 setting, so wheels are
  per-Python-version. CI builds one wheel (Ubuntu, Python 3.12) and
  smoke-tests import (`.github/workflows/ci.yml`); there is no platform/
  version matrix and no publish step. The root `pyproject.toml` is a
  separate setuptools pure-Python package, so `pip install -e .` and the
  maturin wheel are two different artefacts with duplicated metadata.

## Session backends — partial

`SessionStore` (`darter/sessions.py`) is in-memory only: a dict of event
lists in one process. The `persist` constructor hook is called on each
append and is where a Redis/Postgres/file backend would plug in, but no
backend ships, nothing loads events back on startup, and there is no
cross-worker sharing — with `workers>1` or multiple hosts, a reconnecting
client can land on a worker that never saw its session. The module
docstring's "survive worker death and deploys" is therefore aspirational,
not current behaviour. Events are also unbounded until the application
calls `trim_before`.

## Benchmarks — harness only, no results

`benchmarks/` contains hello-JSON apps for Darter/FastAPI/Litestar, an
oha/wrk recipe, and a loopback smoke script. No numbers are recorded in the
repo, and CI does not run benchmarks (`.github/workflows/ci.yml` runs cargo
test/clippy, a wheel build + import smoke, and pytest/ruff/mypy).

Two honesty notes on the harness itself: `benchmarks/smoke.py` serves via
`app.serve(...)`, which is always the Python engine, even though it prints
"engine=rust" when the wheel is installed; and its Python client on the
same box understates server capacity (the file says so). `benchmarks/README.md`
is appropriately blunt that a Python handler per request cannot do 1M
rps/box and that Rust-served trivial routes are the path to that class of
number — those routes are the Phase 2 fast-path, shipped on
`feat/rust-hotpath-workers`, not present in the inspected tree.

## 500K–1M connections — not demonstrated

No measurement in the repo supports a connection-count claim, and the
defaults argue against reading one into the architecture: Rust
`max_connections` defaults to 100,000 with shedding at 95%
(`crates/darter-core/src/server.rs`), the Python `Shedder` hard limit is
100,000 (`darter/runtime.py`), and neither is exposed through `App`. There
is no file-descriptor/ephemeral-port tuning guidance, no per-connection
memory measurement, and no load test at any scale in `tests/` or
`benchmarks/`. What exists is the shape that could get there — event-driven
per-connection tasks, no thread-per-connection, bounded buffers — plus the
Phase 2 items below. Treat 500K–1M as a design goal, not a result. The
README's own "Honest state" section says the numbers need real hardware
benches; that remains the state.

## Phase 2 — shipped on `feat/rust-hotpath-workers`

Verified by cargo tests (12), pytest (54), clippy/ruff/mypy clean, a live
Rust-engine run (static route, params, websocket echo, workers=2), and the
benchmark run recorded in `benchmarks/README.md`:

- **Route-id dispatch**: Rust passes matched route id + params over the
  bridge (`PyRequest.route_id`); `_rust_entry`/`_rust_ws_entry` look the
  route up by id and never re-route/re-parse. Request headers/cookies/
  query/body are lazy in Python; the body is moved out of Rust once, on
  first access. A test breaks `router.resolve` to prove it is not called.
- **Rust SO_REUSEPORT workers**: `app.run(workers=N)` forks N worker
  processes on both engines, each with its own SO_REUSEPORT listener and
  asyncio loop; kernel load-balances. State is per-worker. Workers die
  with the parent (Linux PDEATHSIG; parent terminate elsewhere). Without
  fork it warns and runs one process.
- **Rust fast-path static routes**: `app.static_route(path, value)`,
  `@app.static(path)` (runs once at registration), `app.health_route()`.
  Served entirely in Rust — no Python crossing, middleware, DI or access
  log. Same prebuilt bytes on the Python engine.
- **Trie routers** in Rust and Python: literal hash map + segment trie,
  literal beats param, backtracking, HEAD->GET, registered OPTIONS wins.
- **Vectored write + cached Date** (1s granularity) in `http1.rs`;
  chunked writes are vectored too.
- **abi3**: `pyo3/abi3-py310`; maturin builds `cp310-abi3` wheel.
- **Rust websocket facade fixes**: `ws.receive()` now calls the bridge's
  `recv()` (it previously called a non-existent `receive()`), pause/
  unpause awaitables are scheduled, rooms are left on disconnect. The
  bridge still holds its mutex across a blocking `recv`, so concurrent
  send/pause during a pending receive can stall — still partial.

Benchmark headline (same 4-core box, Python asyncio client, 50 conns, 5s;
client-bound, see `benchmarks/README.md` for method): darter hello-JSON
7,824 req/s workers=1, 11,200 workers=4; FastAPI 8,713 / 9,894; Litestar
13,414 / 12,240; darter static `/healthz` 48,460 workers=1 (workers=4 no
gain — the client is the bottleneck there). Honest read: the Python-
handler path is now in FastAPI's class but still behind Litestar; the
remaining costs are the single background asyncio loop + GIL per worker
and stdlib `json`. The static fast path is ~6x the handler path even
with a Python client measuring it.

## README claims vs reality, in one place

- "HTTP/routing/websocket/SSE/multipart hot path is Rust" — HTTP serving and
  websocket framing are; routing is decided in Rust and passed to Python
  by route id (Phase 2); SSE formatting and multipart parsing for App
  users still run in Python on both engines.
- "one abi3 wheel per platform" — abi3-py310 config shipped in Phase 2;
  still one CI platform, no publish step.
- "Zero runtime dependencies" — true for the core Python package; YAML
  config needs PyYAML, TOML on 3.10 needs tomli.
- "tiered load shedding (503 → degraded → minimal)" — one automatic 503
  tier per engine, plus an advisory level flag on the Python engine that
  handlers must act on themselves.
- "SO_REUSEPORT workers" — both engines since Phase 2 (fork workers).
- "resume after drop via the event-sourced session log" — the log and a
  worked example ship; wiring replay into a handler is application code,
  and the log is in-memory per process.
- "structured JSON logging per request" — available, off by default,
  opt-in or sampled.
- "millions of users / 500K–1M connections" — design goal; unmeasured, and
  current defaults shed at ~95–100K connections per process.
- The README's "Honest state of v0.1" section is accurate as far as it
  goes (buffered bodies, bridge wired, io_uring next, connection numbers
  unproven); this document adds the gaps it does not mention, notably the
  Rust websocket facade, double routing, and engine divergences.


## Phase 3 additions

- **JSON**: msgspec hot path (`darter/_json.py`), stdlib fallback
  (`DARTER_JSON=stdlib` or missing dep); declared in both pyprojects.
- **Handler execution**: no-await handlers driven synchronously on the
  tokio thread; awaiting handlers round-robin across `handler_loops`
  background loops (default 1 — measured worse at 2/4, GIL contention).
  One tokio thread per worker process by default
  (`DARTER_TOKIO_WORKERS` to override).
- **OpenAPI**: 3.1 generated from routes at `/openapi.json`, Swagger UI
  at `/docs`, ReDoc at `/redoc`, on by default (`App(docs=False)` off,
  title/version/description/paths configurable). Websockets excluded,
  static/health included. Schema generation only for bodies without a
  model parameter; model parameters are also validated (422).
- **Body validation**: dataclass/TypedDict/pydantic/msgspec Struct
  handler parameter = validated JSON body, 422 with readable message.
- **DX**: `Depends(factory)` shorthand, `darter.testing.TestClient`
  sync client. Audit vs Litestar: `docs/dx-audit.md`.
- **Load shedding proof**: `benchmarks/load_shed.py`, recorded in
  `benchmarks/README.md` (tiers + 6.6 KB/conn at 2,000 idle conns).
