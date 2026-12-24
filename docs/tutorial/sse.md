# Server-Sent Events (SSE)

Server-Sent Events are a one-way stream from server to browser over a plain HTTP response.
If the client only needs to listen — token streams, progress, notifications — SSE is simpler than a WebSocket and reconnects automatically.

!!! tip "What this means"
    Your handler is an async generator: `yield` an event, the client receives it. Each event can carry an `id`, so when the connection drops the browser reconnects and tells you exactly where it left off.

## How do I…? (the short answers)

| Question | Answer |
|---|---|
| Stream tokens/progress to a browser? | `@app.sse("/events")` handler that `yield`s `SSEEvent`s; client uses built-in `EventSource` |
| Resume after the connection drops, without missing events? | Give every event an `id=` (a sequence number); on reconnect read `request.last_event_id()` and replay from there — [resume](#resume-with-last-event-id) |
| Control how fast the browser reconnects? | `retry=3000` (milliseconds) on `@app.sse(...)` |
| Stop proxies killing an idle stream? | `keepalive=15` sends a comment heartbeat every 15 idle seconds |
| Stream in response to a `POST` (e.g. a chat prompt)? | Return `darter.sse_response(request, source)` from a normal route — but then no automatic browser reconnect/resume |
| Send messages *from* the client too? | That's a [WebSocket](websockets.md), not SSE. SSE is server → client only |

**SSE or WebSocket?** If the client only listens (tokens, progress,
notifications, live feeds), SSE is simpler: plain HTTP, automatic browser
reconnect, resume built into the protocol. If the client also sends
(chat, collaboration, approval gates), use a WebSocket.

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

This is the feature that makes SSE worth it, so here is the whole loop:

1. **Every event gets an `id`** — a sequence number that only increases
   (`id=str(e.seq)` from the session log, or your own counter). Without
   ids there is nothing to resume from.
2. **The browser remembers** the last `id` it received. When the
   connection drops, `EventSource` reconnects on its own (after the
   `retry:` delay) and sends that id as the `Last-Event-ID` header. You
   write no reconnect code.
3. **Your handler reads it** with `request.last_event_id()` (`None` on a
   fresh connect) and replays everything after it, then goes live. The
   basic example above does exactly this against the session log. Darter
   also echoes what it saw back as an `x-last-event-id-seen` response
   header, handy for debugging.

```mermaid
sequenceDiagram
    participant B as Browser EventSource
    participant H as Your SSE handler
    B->>H: GET /chat/s1/events
    H->>B: id: 1, id: 2, id: 3 (data: ...)
    Note over B,H: connection drops
    B->>H: GET /chat/s1/events<br/>Last-Event-ID: 3 (automatic)
    H->>B: replay id: 4, 5, then live events
```

### Replay, then keep streaming live

The basic example replays the log and ends. A live stream replays, then
tails the log for new events. The cursor pattern below handles both, and
the seam between replay and live (events appended while you were replaying
are picked up by the next pass — no gap, no duplicate, because the cursor
only moves forward):

```python
import asyncio

import darter

app = darter.App()

@app.sse("/chat/{session_id}/events", retry=3000, keepalive=15)
async def events(request, session_id: str):
    cursor = int(request.last_event_id() or 0)
    while True:
        batch = app.sessions.events(session_id, after_seq=cursor)
        for e in batch:
            cursor = e.seq
            yield darter.SSEEvent(data=e.data, event=e.type, id=str(e.seq))
        if not batch:
            await asyncio.sleep(0.5)    # idle: keepalive covers the wire
```

Polling the in-memory log every half second is fine at this scale; if you
need instant fan-out to many listeners, feed handlers from your own
`asyncio.Queue`s and use the session log only as the replay source. Either
way: append to the log *before* yielding live, or a reconnecting client can
miss the event you just sent.

The session log (`app.sessions`) is in-memory and per worker, so resume
works across client drops, not across server restarts or worker changes:
after a restart the log is empty and a client resuming from `Last-Event-ID:
500` gets only new events. See the
[WebSockets page](websockets.md#resume-after-a-drop-the-session-log) for
the full pattern and its limits.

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

Two `EventSource` limits to plan around: it only does `GET`, and it cannot
set custom headers — so no `Authorization: Bearer ...` from the browser.
Authenticate SSE with a cookie (same-origin `EventSource` sends cookies),
or use `fetch` + a stream reader for the `POST`/`sse_response` form and
implement reconnect + `Last-Event-ID` yourself. Never put a long-lived
token in the URL query string; URLs end up in logs.

## Advanced / internals

- `@app.sse` registers a `GET` route only. Options other than `retry`, `keepalive`, and `stream_body` are silently dropped, so a typo will not warn you.
- Keepalive comments only flow while the stream is idle; a busy stream needs none. Set `keepalive` shorter than your proxy's idle timeout (15–30 seconds is typical).
- There is no built-in fan-out: each SSE connection runs its own handler. For one producer feeding many listeners, append to `app.sessions` (or your own queue) and let each handler tail it.

## Common mistakes

- **Yielding arbitrary objects.** Only `SSEEvent`, `str`, and `dict` are valid; anything else raises `TypeError` after the response has already started.
- **Forgetting `id=`** and then expecting resume. Without ids, `Last-Event-ID` has nothing to report.
- **Being surprised by the empty first event** when `retry=` is set — it is expected; filter it client-side.
- **Using SSE when the client must send messages too.** That is a WebSocket's job; SSE is server-to-client only.
