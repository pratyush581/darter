# WebSockets

A WebSocket is a long-lived, two-way connection: either side can send a message at any time.
Use it for chat, live collaboration, and agent sessions where the server pushes as well as replies.

!!! tip "What this means"
    Your handler is just a loop: `receive()` a message, `send_json()` a reply. Rooms let you broadcast one message to every connected member, and `pause()` gives you real flow control when a consumer is slower than the producer.

## Basic example

```python
import darter

app = darter.App()

@app.websocket("/ws/{session_id}")
async def socket(request, ws):
    await ws.accept()                       # no-op; framework already accepted
    room = f"chat:{request.path_params['session_id']}"
    ws.join(room)
    while True:
        msg = await ws.receive()
        if msg[0] == "close":               # ("close", code, reason)
            break
        kind, data = msg
        if kind == "text" and data == "/pause":
            ws.pause()
            app.spawn(_unpause_later(ws))   # sends still flow while paused
        elif kind == "text":
            await ws.send_json({"echo": data})
            await app.broadcast(room, f"chat: {data}")
```

The handler always receives `(request, ws)` positionally — there is no path/query/dependency injection for websockets, so read `request.path_params` and `request.query` yourself. The handshake is accepted before your handler runs, so `await ws.accept()` is a harmless no-op kept for familiarity. When the handler returns, the socket is closed and room membership is removed automatically.

## The `ws` object

| Method | Sync/async | Meaning |
|---|---|---|
| `await ws.send(data)` | async | Send a text (`str`) or binary (`bytes`) frame |
| `await ws.send_json(value)` | async | JSON-encode and send as text |
| `await ws.receive()` | async | Next message — see tuples below |
| `ws.pause()` / `ws.unpause()` | sync | Stop/resume reading; sends keep flowing |
| `await ws.close(code=1000, reason="")` | async | Close with a status code |
| `ws.join(room)` / `ws.leave(room)` / `ws.leave_all_rooms()` | sync | Room membership |

`receive()` returns `("text", str)`, `("binary", bytes)`, `("pong", bytes)`, or `("close", code, reason)`.

!!! warning "Close is a 3-tuple"
    `kind, data = await ws.receive()` raises `ValueError` on every clean close, because the close message has three elements. Check `msg[0] == "close"` first, as in the example, then unpack the rest.

Pings are answered automatically and never returned to you. An abrupt disconnect arrives as `("close", 1006, "connection closed")`. Messages over 16 MiB close the connection with code `1009`; invalid UTF-8 text closes with `1002`.

## Rooms and broadcast

`await app.broadcast(room, message)` sends to every member of the room, including the sender. `skip_slow=True` writes without waiting for slow consumers to drain on the Python engine; on the Rust engine it is ignored, since there is no congestion signal. Calling `broadcast` before the app is serving raises `RuntimeError`.

## Flow control with pause

`ws.pause()` stops reading from the socket — `receive()` blocks and TCP backpressure slows the client — while `send`/`send_json` keep flowing. `ws.unpause()` (alias `ws.continue_flow()`) resumes, and the backlog arrives in order. This is the tool for "stop sending me tokens until I have rendered these".

## Resume after a drop: the session log

Connections drop; conversations should not. `app.sessions` is an append-only, per-session event log you can replay from a cursor:

```python
event = app.sessions.append(session_id, "token", token)
for e in app.sessions.events(session_id, after_seq=int(request.query.get("after", "0"))):
    await ws.send_json(e.as_dict())
```

Sequence numbers start at 1 per session. The pattern: append every event you send, have the client reconnect with `?after=N` (the last sequence it saw), and replay `events(session_id, after_seq=N)` before going live. `app.sessions.last_seq(session_id)` and `trim_before(session_id, seq)` manage the tail and the head.

!!! warning "Sessions are in-memory, per worker"
    The store lives in the worker process. It does not survive restarts or deploys, and with `workers>1` each worker has its own log — a reconnect may land on a worker that never saw the session. The `persist` hook on `SessionStore` is a write-only callback; there is no reload. For durable resume, build on your own store.

## Advanced / internals

- Middleware does not run for websocket routes, and there is no subprotocol selection, reject-before-accept, `ping()`, or `state` on the handler's `ws` object — the handshake is already accepted when you see it.
- Handler exceptions close the connection and are logged; there is no error-response mapping as with HTTP.
- With the Rust wheel installed but serving via `app.serve()` (the Python engine), `app.broadcast` targets the Rust room table and silently reaches nobody. Serve the way you broadcast: `app.run(...)` for the Rust engine.

## Common mistakes

- **Unpacking `receive()` into two variables** — breaks on close; check for `"close"` first.
- **Expecting DI or typed path parameters** in a websocket handler. It is `(request, ws)` only.
- **Treating sessions as durable.** In-memory and per worker; see the warning above.
- **Forgetting the sender is in the room.** Broadcast echoes back to the sender too; design message handling for that.
