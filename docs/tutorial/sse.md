# Server-Sent Events (SSE)

Server-Sent Events are a one-way stream from server to browser over a plain HTTP response.
If the client only needs to listen — token streams, progress, notifications — SSE is simpler than a WebSocket and reconnects automatically.

!!! tip "What this means"
    Your handler is an async generator: `yield` an event, the client receives it. Each event can carry an `id`, so when the connection drops the browser reconnects and tells you exactly where it left off.

## Basic example

```python
import darter

app = darter.App()

@app.sse("/chat/{session_id}/events", retry=3000, keepalive=15)
async def events(request, session_id: str):
    cursor = int(request.last_event_id() or 0)
    for e in app.sessions.events(session_id, after_seq=cursor):
        yield darter.SSEEvent(data=e.data, event=e.type, id=str(e.seq))
```

Unlike websocket handlers, SSE handlers get normal HTTP injection: `request`, typed path parameters, query parameters, and dependencies all work. The handler may be an async generator function (as above), a sync/async function returning an async iterator, or a function returning a callable that produces one.

## What you can yield

| Yield | On the wire |
|---|---|
| `darter.SSEEvent(data=..., event=..., id=..., retry=...)` | Full event with the fields you set |
| `str` | `data: <str>` |
| `dict` | JSON in `data:` (no event name or id possible) |
| Anything else | `TypeError` mid-stream |

`SSEEvent.data` that is not a string is JSON-encoded; multi-line data is split into multiple `data:` lines, as the SSE format requires. Field order on the wire is `retry`, `event`, `id`, `data`.

## Options

| Option | Where | Meaning |
|---|---|---|
| `retry=3000` | `@app.sse(...)` / `sse_response(...)` | Milliseconds the client waits before reconnecting |
| `keepalive=15` | `@app.sse(...)` / `sse_response(...)` | Send a `: keep-alive` comment every N idle seconds |
| `retry=` on one `SSEEvent` | Per event | Update the client's reconnect delay with that event |

Responses carry `content-type: text/event-stream`, `cache-control: no-cache`, and `x-accel-buffering: no` (so proxies do not buffer your stream).

!!! warning "`retry` emits one empty event"
    Setting `retry=` sends an initial `retry: N` line plus an empty `data:` event, so clients receive one empty message at connect time. Ignore empty messages client-side, or leave `retry` unset and accept the browser default.

## Resume with Last-Event-ID

When a browser's `EventSource` reconnects, it sends the last event `id` it saw as the `Last-Event-ID` header. Read it with `request.last_event_id()` and replay from there — the example above does exactly this against the session log. Darter also echoes what it saw back as an `x-last-event-id-seen` response header, handy for debugging.

The session log (`app.sessions`) is in-memory and per worker, so resume works across client drops, not across server restarts or worker changes. See the WebSockets page for the full pattern and its limits.

## Streaming from a normal route

Sometimes the stream is the response to a `POST`, not a `GET`. Return `sse_response` from any route:

```python
@app.post("/chat/{session_id}")
async def chat(request, session_id: str):
    return darter.sse_response(request, agent_turn(session_id),
                               retry=3000, keepalive=15)
```

`agent_turn(...)` is your async iterator of `SSEEvent | str | dict`. Returning a bare async generator from a normal route also streams, but without the retry/keepalive options and SSE headers — prefer `sse_response` when you want those.

## The client side

Browsers have SSE built in as `EventSource` — no library needed. It reconnects on its own and sends `Last-Event-ID` for you:

```javascript
const source = new EventSource("/chat/demo/events");
source.addEventListener("token", (e) => {
  if (e.data) appendToken(JSON.parse(e.data));
});
source.onerror = () => { /* browser retries after the retry: delay */ };
```

Named events (`SSEEvent(event="token", ...)`) arrive via `addEventListener("token", ...)`; unnamed events arrive via `source.onmessage`. The `if (e.data)` guard filters the empty first event that `retry=` produces.

## Advanced / internals

- `@app.sse` registers a `GET` route only. Options other than `retry`, `keepalive`, and `stream_body` are silently dropped, so a typo will not warn you.
- Keepalive comments only flow while the stream is idle; a busy stream needs none. Set `keepalive` shorter than your proxy's idle timeout (15–30 seconds is typical).
- There is no built-in fan-out: each SSE connection runs its own handler. For one producer feeding many listeners, append to `app.sessions` (or your own queue) and let each handler tail it.

## Common mistakes

- **Yielding arbitrary objects.** Only `SSEEvent`, `str`, and `dict` are valid; anything else raises `TypeError` after the response has already started.
- **Forgetting `id=`** and then expecting resume. Without ids, `Last-Event-ID` has nothing to report.
- **Being surprised by the empty first event** when `retry=` is set — it is expected; filter it client-side.
- **Using SSE when the client must send messages too.** That is a WebSocket's job; SSE is server-to-client only.
