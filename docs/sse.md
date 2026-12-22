# SSE

Server-sent events are a decorator returning an async source. Darter formats
the wire protocol, including `event:`, `id:`, `retry:` hints and keep-alive
comments.

```python
import darter
from darter import SSEEvent

app = darter.App()

@app.sse("/events", retry=3000, keepalive=15)
async def events(request):
    cursor = int(request.last_event_id() or 0)

    async def source():
        for n in range(cursor + 1, cursor + 4):
            yield SSEEvent(data={"n": n}, event="tick", id=str(n))

    return source
```

The decorator accepts `retry` (milliseconds sent to the browser) and
`keepalive` (seconds between `: keep-alive` comments; `None` disables).
Without `keepalive`, events are forwarded as they arrive. With `keepalive`, a
pending event is not cancelled when a comment ping fires; the event still
arrives when ready.

A source can yield:

- `SSEEvent(data=..., event=..., id=..., retry=...)`,
- a plain `str` → a `data:` event,
- a `dict` → JSON in a `data:` event.

`request.last_event_id()` reads the `Last-Event-ID` request header, so the
handler can resume from its cursor. The response is `text/event-stream` with
`cache-control: no-cache` and `x-accel-buffering: no`, and echoes the seen
cursor in `x-last-event-id-seen` when present.

## Resume pattern

```python
@app.sse("/chat/{session_id}/events")
async def chat_events(request, session_id: str):
    cursor = int(request.last_event_id() or 0)
    for event in app.sessions.events(session_id, after_seq=cursor):
        yield SSEEvent(data=event.data, event=event.type, id=str(event.seq))
    last = max((e.seq for e in app.sessions.events(session_id)), default=cursor)
    while True:
        await asyncio.sleep(0.5)
        for event in app.sessions.events(session_id, after_seq=last):
            last = event.seq
            yield SSEEvent(data=event.data, event=event.type, id=str(event.seq))
```

Streaming responses write chunked HTTP/1.1 frames end to end. The Rust core
formats SSE with `darter._core.sse_format`; the Python engine has the same
wire format, so a client cannot tell which engine is serving it.
