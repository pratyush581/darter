# Websockets

Websockets are a first-class feature: connect/accept, send/receive, ping/pong,
close codes, flow control, rooms and resume after a drop.

```python
import darter

app = darter.App()

@app.websocket("/ws")
async def chat(request, ws):
    await ws.accept()
    while True:
        kind, *rest = await ws.receive()
        if kind == "close":
            break
        if kind == "text":
            await ws.send(f"echo: {rest[0]}")
        elif kind == "binary":
            await ws.send(rest[0])
```

`receive()` returns a tuple whose first item is the message kind:

| kind | tuple | meaning |
|---|---|---|
| `"text"` | `("text", str)` | UTF-8 text message |
| `"binary"` | `("binary", bytes)` | binary message |
| `"ping"` | handled automatically; pong is sent | |
| `"pong"` | `("pong", bytes)` | pong response |
| `"close"` | `("close", code, reason)` | peer closed the connection |

Fragmented messages are reassembled, a new data frame during a fragmented
message closes with `1002`, an invalid UTF-8 text frame closes with `1002`, and
a message over `ws.max_message` closes with `1009`. Client frames must be
masked per RFC 6455. `ws.accept(subprotocol)` negotiates
`Sec-WebSocket-Protocol` when the client offers it.

## Closing

```python
await ws.close(1000, "goodbye")
```

`ws.close(code=1000, reason="")` sends a close frame if the connection is
still open. When the client sends close first, the server echoes the close
frame; handlers see `("close", code, reason)`.

## Flow control: pause and resume reading

`ws.pause()` stops reading the socket. Sends keep flowing, and the client hits
TCP backpressure. `ws.unpause()` (alias `ws.continue_flow()`) resumes reading;
messages that arrived in the meantime are delivered in order.

```python
@app.websocket("/ws")
async def controlled(request, ws):
    await ws.accept()
    while True:
        kind, *rest = await ws.receive()
        if kind == "close":
            break
        if kind == "text" and rest[0] == "/pause":
            ws.pause()
            app.spawn(unpause_later(ws))
        elif kind == "text":
            await ws.send(f"after:{rest[0]}")

async def unpause_later(ws):
    await asyncio.sleep(2)
    ws.unpause()
```

## Rooms and broadcast

Handlers call `ws.join(room)`; `app.broadcast(room, message)` sends to every
open member. A member that fails is removed from the room. `skip_slow=True`
writes without awaiting drain for congested clients.

```python
@app.websocket("/room/{room}")
async def room(request, ws):
    await ws.accept()
    ws.join(request.path_params["room"])
    while True:
        kind, *rest = await ws.receive()
        if kind == "close":
            break
        if kind == "text":
            await app.broadcast(request.path_params["room"],
                                f"chat: {rest[0]}")
```

`rooms` are cleaned up when the handler returns.

## Resume after a drop

The framework provides an append-only session log in `darter.sessions`:

```python
store = darter.sessions.SessionStore()

@app.websocket("/chat/{session_id}")
async def chat_session(request, ws):
    await ws.accept()
    session_id = request.path_params["session_id"]
    cursor = int(request.query.get("after", "0"))
    for event in store.events(session_id, after_seq=cursor):
        await ws.send_json(event.as_dict())
    while True:
        kind, *rest = await ws.receive()
        if kind == "close":
            break
        if kind == "text" and rest[0].startswith("/say "):
            store.append(session_id, "message", rest[0][5:])
```

A reconnecting client sends its last sequence number (`?after=N`); the server
replays only events after it. The in-memory store is correct within one
worker; `SessionStore(persist=callable)` is the hook for a durable backend
(Redis streams, Postgres, append-only file) and for cross-worker sessions.
