# Scale & HA

Darter exists to serve an agentic chat app at the scale of millions of users:
long-lived sessions, streamed LLM tokens, long-running agent tasks and high
availability under severe load.

## Connection architecture

- **Event-driven, not thread-per-connection.** The Python engine runs one
  asyncio event loop; the Rust core runs a tokio runtime. Each connection is a
  task/state machine rather than an OS thread.
- **Tiny per-connection state.** The Python engine keeps a small request
  reader/writer pair per connection; Rust keeps a `TcpStream` split plus a
  bounded streaming-body channel only while a streaming upload is in flight.
- **SO_REUSEPORT workers.** `App.run(host, port, workers=N)` starts a
  supervisor (`darter.workers.Supervisor`) that forks one worker per slot;
  every worker binds the same port with `SO_REUSEPORT` and the kernel
  load-balances accepts. Workers are shared-nothing: no locks, a crash kills
  only that worker's connections, the supervisor restarts it with backoff and
  logs the crash, and clients resume from the session log.
- **Graceful drain and zero-downtime handover.** On SIGTERM a worker stops
  accepting, finishes in-flight connections (bounded by `drain_grace`, default
  10s), then exits. `Supervisor.handover()` starts a successor generation
  sharing the port first, then drains the old generation, so a deploy does not
  drop connections. The Python server tracks `in_flight` and binds
  SO_REUSEPORT via asyncio; the Rust core exposes `bind_reuseport()` and
  `serve_with_shutdown()`.
- **Bounded buffers.** Buffered request bodies default to 1 MiB
  (`App(max_body=...)`), streaming uploads are pumped in bounded 64 KiB chunks
  through an 8-chunk channel, and `UploadGuard` rejects oversized uploads
  mid-flight instead of buffering them.
- **Streaming passthrough.** `Response.stream` and `Upstream.request_stream`
  forward chunks as they arrive; an upstream LLM SSE stream is not buffered
  into a whole response before it reaches the client.

## Load shedding tiers

Both engines implement the same three tiers:

| tier | when | behaviour |
|---|---|---|
| 0 — full | busy below `soft_limit` | connections admitted immediately |
| 1 — degraded | busy between soft and hard limits | new connections wait in a short TTL admission queue (`queue_ttl`, default 2s); if no slot frees up, they get `503` |
| 2 — minimal | busy at the hard limit | new connections get `503` immediately |

Handlers degrade their own behaviour using the request's tier:
`request.load_level` (0/1/2) on both engines, and `app.load_level` for the
last observed tier. A chat service can move from full (websocket + agent) to
SSE-only to polling as the tier rises.

```python
@app.get("/chat/{session_id}")
async def chat(request, session_id: str):
    if request.load_level == 2:
        return {"mode": "polling", "session": session_id}
    if request.load_level == 1:
        return darter.sse_response(request, sse_only_tokens(session_id))
    return {"mode": "full", "session": session_id}
```

The Python server admits connections through `await app.shedder.admit()`,
which is async because tier 1 waits for a slot up to `queue_ttl`; the Rust
server uses an atomic busy counter and an async wait on the same TTL. Both are
covered by tests that simulate connection storms.

## Event-sourced sessions and resume

Every chat session can be represented as an append-only `SessionStore` log
(`darter.sessions`). Tokens, tool calls and status changes are appended with
monotonic sequence numbers. A dropped websocket or SSE client reconnects with
its cursor (`?after=N` or `Last-Event-ID: N`) and the server replays only what
it missed.

```python
event = app.sessions.append(session_id, "token", token)
yield darter.SSEEvent(data=token, event="token", id=str(event.seq))
```

`SessionStore(persist=callable)` is the durability hook. The default store is
in-memory and correct within one worker; the worker integration test uses a
file-backed `SessionStore` subclass outside the workers to prove a client can
reconnect after a worker is killed with SIGKILL and replay the missed event.
Built-in Redis streams / Postgres / append-only file backends are not shipped
yet; the hook is the place they plug in.

## Upstream protection

- `Upstream` pools keep-alive connections (`pool_size` cap), retries with
  backoff and jitter, and wraps calls in a `CircuitBreaker` so a struggling
  LLM upstream does not pile up requests.
- `request_stream()` passes SSE tokens through without whole-response
  buffering.
- `examples/chat.py` proxies a real streaming LLM when
  `LLM_UPSTREAM_BASE_URL` is set: upstream SSE tokens are appended to the
  session log and yielded downstream the moment they arrive, with no
  whole-response buffering anywhere. Without it, a simulated agent keeps the
  example runnable standalone; both paths are covered by the
  fake-streaming-upstream integration test.
- `run_blocking()` moves blocking work (file reads, legacy SDK calls) onto
  worker threads.

## What is not implemented yet

The architecture is in place, but these pieces are still roadmap work and are
not claimed as done:

- **`io_uring` per-connection reads/writes.** Accept batching on an io_uring
  ring is shipped behind the `io-uring` feature flag (Linux; runtime epoll
  fallback), and writes are batched (header + fixed body in one syscall,
  streamed chunks coalesced into ~32 KB batches). Moving per-connection reads
  and writes onto the ring as well is still to do.
- **Built-in durable session backends** (Redis streams / Postgres /
  append-only file) shared across workers. `SessionStore.persist` is the hook;
  the worker integration test uses a file-backed `SessionStore` subclass to
  keep the event log outside the workers.
- **TLS and HTTP/2** in the Rust core; the current Rust HTTP server is
  HTTP/1.1 over plain TCP.
- **Zero-copy file I/O** (`sendfile`/`splice`).
- **500K–1M live-connection proof.** The event-driven architecture, bounded
  buffers, shedding tiers and worker supervisor are in place, but the 8–16 KB
  per-connection target at 500K–1M connections needs dedicated hardware
  measurements. The CI benchmark measures request throughput and
  idle-connection RSS on a shared runner, and `benchmarks/soak.py` measures
  marginal RSS per idle connection up to tens of thousands of connections;
  see [Benchmarks](benchmarks.md).

See [Project status](status.md) for the full implemented/next list.
