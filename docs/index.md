# Darter

**The small, fast, dead-easy web framework.** FastAPI/Litestar ergonomics with
a Rust core, a tiny footprint, and websockets, SSE and file upload/download as
first-class features.

Darter is built for an agentic chat app at the scale of millions of users:
long-lived sessions, streamed LLM tokens, event-sourced resume after drops, and
tiered load shedding.

```python
import darter

app = darter.App()

@app.get("/users/{user_id}")
async def get_user(user_id: int, limit: int = 10):
    return {"user_id": user_id, "limit": limit}

if __name__ == "__main__":
    app.run("0.0.0.0", 8000)
```

The Python package has no runtime dependencies beyond the standard library
(`tomli` is installed on Python 3.10 for TOML config). The hot path — HTTP/1.1,
routing, websocket framing, SSE formatting, multipart parsing and streaming
request bodies — lives in Rust (`darter._core`, built with maturin, one abi3
wheel per platform). When the wheel is not installed, Darter falls back to its
pure-Python engine with the same API.

## Highlights

| Area | What you get |
|---|---|
| HTTP core | All methods plus custom methods, `{param}` routes, query/header/cookie access, exception→response mapping, per-request structured logging, middleware, streaming responses |
| Websockets | Connect/accept, send/receive, ping/pong, close codes, `ws.pause()` / `ws.unpause()` flow control, rooms and broadcast, resume after drop via the session log |
| SSE | `@app.sse("/events")` over an async source; typed events, ids, `retry:` hints, keep-alive comments, `request.last_event_id()` resume |
| Uploads | Declarative route limits: `max_size="10MB"`, `types=["image/*", ".pdf"]`; streaming multipart parsing; `UploadGuard` enforcement |
| Downloads | `darter.send_file(...)`: streaming, `Range`/206, `416`, `content-disposition` |
| DI | Type-hint driven, param-level, scopes (`app`/`request`/`transient`), lazy providers (`DI(T, lazy=True)`), test overrides |
| Config | One loader for YAML/TOML/JSON, `DARTER_DB__URL`-style environment overrides, typed validation against dataclasses |
| Runtime | JSON logging, `app.spawn(...)`, `@app.schedule(seconds)`, `retry()` with backoff + jitter, `CircuitBreaker`, pooled `Upstream` client with streaming passthrough, `run_blocking()` |
| Scale | Event-driven connection handling, basic connection shedding, in-memory event-sourced session log, pooled upstream calls |

## Documentation

- [Getting started](getting-started.md) — install, run, test, build the Rust wheel
- [HTTP core](http.md)
- [Websockets](websockets.md)
- [SSE](sse.md)
- [Uploads & downloads](files.md)
- [Dependency injection](di.md)
- [Config](config.md)
- [Runtime & background](runtime.md)
- [Scale & HA](scale.md)
- [Benchmarks](benchmarks.md)
- [API reference](api.md)
- [Project status](status.md) — what is implemented, tested and next

## Example: an agentic chat session

Every session is an append-only event log. A dropped client reconnects with its
cursor and replays only what it missed; the same log feeds the websocket and SSE
resume stories. See [`examples/chat.py`](https://github.com/pratyush581/darter/blob/main/examples/chat.py).

```python
@app.sse("/chat/{session_id}/events")
async def events(request, session_id: str):
    cursor = int(request.last_event_id() or 0)
    for event in app.sessions.events(session_id, after_seq=cursor):
        yield darter.SSEEvent(data=event.data, event=event.type, id=str(event.seq))
```

## License

MIT — see [LICENSE](https://github.com/pratyush581/darter/blob/main/LICENSE).
