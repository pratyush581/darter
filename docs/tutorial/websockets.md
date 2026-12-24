# WebSockets

A WebSocket is a long-lived, two-way connection: either side can send a message at any time.
Use it for chat, live collaboration, and agent sessions where the server pushes as well as replies.

!!! tip "What this means"
    Your handler is just a loop: `receive()` a message, `send_json()` a reply. Rooms let you broadcast one message to every connected member, and `pause()` gives you real flow control when a consumer is slower than the producer.

## How do I…? (the short answers)

| Question | Answer |
|---|---|
| Echo / chat with one client? | Loop on `await ws.receive()`, reply with `await ws.send_json(...)` — [basic example](#basic-example) |
| Send one message to many clients (a room/channel)? | `ws.join("room")` in each handler, then `await app.broadcast("room", msg)` |
| Slow down a client that sends faster than I can process? | `ws.pause()` stops reading (their sends back up); `ws.unpause()` resumes — [flow control](#flow-control-pause-and-unpause) |
| Stop mid-task and ask the user "approve this?" before continuing? | `answer = await ws.gate("approve", timeout=120)` — your handler suspends exactly there until the client replies — [gate](#pause-for-user-approval-wsgate) |
| Survive a dropped connection without losing messages? | Log every event in `app.sessions` with a sequence number; on reconnect the client says where it left off and you replay — [resume](#resume-after-a-drop-the-session-log) |
| Know the client disconnected? | `receive()` returns `("close", code, reason)` — check `msg[0] == "close"` first |

**Pause vs gate — don't confuse them.** `pause()` is *flow control*: "stop
sending me data, I'm behind" — your handler keeps running, only reading
stops. `gate()` is *approval*: "I need a human decision before I take the
next step" — your handler itself suspends at that line. Different tools,
different problems; both are covered below.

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
| `await ws.gate(name, timeout=...)` | async | Suspend handler until client answers the gate frame (Phase 4) |
| `await ws.close(code=1000, reason="")` | async | Close with a status code |
| `ws.join(room)` / `ws.leave(room)` / `ws.leave_all_rooms()` | sync | Room membership |

`receive()` returns `("text", str)`, `("binary", bytes)`, `("pong", bytes)`, or `("close", code, reason)`.

!!! warning "Close is a 3-tuple"
    `kind, data = await ws.receive()` raises `ValueError` on every clean close, because the close message has three elements. Check `msg[0] == "close"` first, as in the example, then unpack the rest.

Pings are answered automatically and never returned to you. An abrupt disconnect arrives as `("close", 1006, "connection closed")`. Messages over 16 MiB close the connection with code `1009`; invalid UTF-8 text closes with `1002`.

## Rooms and broadcast

A *room* is just a named set of connected sockets — a chat channel, a
document's viewers, one user's devices. `ws.join(room)` adds this socket,
`ws.leave(room)` / `ws.leave_all_rooms()` remove it, and leaving is
automatic when the handler returns. `await app.broadcast(room, message)`
sends to every member of the room, **including the sender** (design your
client to recognise its own messages, e.g. by an id you include — there is
no `exclude=`). `skip_slow=True` writes without waiting for slow consumers
to drain on the Python engine; on the Rust engine it is ignored, since
there is no congestion signal. Calling `broadcast` before the app is
serving raises `RuntimeError`.

Rooms are **per worker process**: with `workers > 1`, broadcast reaches only
members connected to the same worker. There is no presence list ("who is in
the room?") built in — track that yourself if your UI needs it, in the same
place you track the room's state.

## Flow control: pause and unpause

`ws.pause()` stops reading from the socket while `send`/`send_json` keep
flowing. Your next `receive()` blocks; messages the client already sent wait
in order, and once the buffers fill, TCP backpressure (the network-level
"I'm full, slow down" signal) throttles the client itself. `ws.unpause()`
(alias `ws.continue_flow()`) resumes reading and the backlog arrives in
order, nothing dropped. Both are plain sync calls — no `await`.

When do you want this? Whenever *processing* is slower than *arriving*:
rendering tokens, writing to a slow database, running a model per message.
Without pause, unread messages pile up in memory; with it, the pressure
propagates to the sender instead.

```python
@app.websocket("/ingest")
async def ingest(request, ws):
    while True:
        msg = await ws.receive()
        if msg[0] == "close":
            break
        kind, data = msg
        if kind != "text":
            continue
        ws.pause()                       # stop the inflow while we work
        try:
            await process_slowly(data)   # sends still flow during this
            await ws.send_json({"done": data})
        finally:
            ws.unpause()                 # backlog now arrives, in order
```

Notes:

- `pause()` does not suspend your handler code — it only stops socket
  reads. If your handler is not waiting in `receive()`, the pause takes
  effect at the next `receive()`.
- Unpause from wherever makes sense: the same handler (above), a timer, or
  a background task (`app.spawn(...)`) — e.g. "pause until the user clicks
  resume in the UI", where the click arrives on a *different* connection.
- Don't pause forever: a client whose sends are stuck will eventually time
  out or disconnect, and its buffered messages are lost with the socket.
- On the Rust engine both calls are fire-and-forget (scheduled, not awaited
  by the caller), so a `receive()` issued in the same instant may still
  return one already-buffered message.

## Pause for user approval: `ws.gate`

> **New in Phase 4, both engines.** `ws.gate(...)` is the Phase-4
> approval primitive; the snippet below is syntax-checked and marked
> Phase 4 — it does not run against the pre-Phase-4 build.

Agent and workflow apps constantly need: "I'm about to do X — may I?"
`await ws.gate(name, timeout=...)` suspends your handler **exactly at that
line**, notifies the client, and resumes exactly there with the client's
answer when it replies. No state machine, no splitting the handler in two,
no polling: the local variables are still there when you wake up.

```python
@app.websocket("/agent/{session_id}")
async def agent(request, ws):
    while True:
        msg = await ws.receive()
        if msg[0] == "close":
            break
        kind, data = msg
        if kind != "text":
            continue
        plan = await make_plan(data)
        try:
            answer = await ws.gate("approve_plan", data=plan, timeout=120)
        except darter.GateTimeout:
            await ws.send_json({"type": "plan_expired"})
            continue                    # user never answered: don't proceed
        except darter.GateClosed:
            return                      # client disconnected while gated
        if answer == "approve":
            result = await execute(plan)   # resumes exactly here
            await ws.send_json({"type": "result", "result": result})
        else:
            await ws.send_json({"type": "plan_rejected"})
```

What happens on the wire:

```mermaid
sequenceDiagram
    participant H as Your handler
    participant C as Client
    H->>C: gate frame: type=gate, name=approve_plan, id=seq, data=plan, timeout=120
    Note over H: handler suspended at await ws.gate(...)
    C->>H: gate_response: name=approve_plan, id=seq, value=approve
    Note over H: resumes; answer == "approve"
```

The exact wire format (JSON text frames, both engines):

```json
{"type": "gate", "name": "approve_plan", "id": 7, "data": {"steps": ["..."]}, "timeout": 120}
{"type": "gate_response", "name": "approve_plan", "id": 7, "value": "approve"}
```

- The framework sends the **gate frame**: `name` (which question), `id`
  (a per-connection sequence number identifying this gate instance),
  `data` (the payload you passed as `data=...` — the plan/details the
  user is approving; omit it if the client already has the context), and
  `timeout` (seconds the client has to answer, so its UI can count down).
- The client replies **`gate_response`** echoing the same `name` **and
  `id`**, carrying its answer as `value` (`action` is accepted as an
  alias for `value`, for clients that think in actions). Echoing the
  `id` matters: a late answer to an earlier, already-timed-out gate must
  not resolve a later one. The returned value is what
  `await ws.gate(...)` returns — a string, a dict, whatever JSON the
  client sent. The `gate_response` is consumed by the framework; it is
  not delivered to your `receive()` loop.
- The `name` identifies *which* question is being answered, so one handler
  can gate sequentially on `"approve_plan"`, then `"confirm_payment"`, and
  so on. One gate at a time per handler: while gated, the handler is
  suspended and cannot open a second gate.
- **Timeout:** pass `timeout=` (seconds) and treat expiry as "no". On
  timeout, `darter.GateTimeout` is raised at the `await ws.gate(...)`
  line — catch it and continue with a safe default, as above, or let it
  propagate to close the connection. Always pass a timeout for human
  approval; people walk away.
- **Disconnect while gated:** if the client drops before answering,
  `darter.GateClosed` is raised at the gate line instead of hanging
  forever. The socket is already gone — clean up (release locks, mark
  the task abandoned) and return; don't try to `send_json` a goodbye.
- **Other messages while gated** are not processed — your handler is
  suspended, not looping on `receive()`. They queue in order and are
  delivered by `receive()` after the gate resolves. Sends from *other*
  tasks (a room broadcast, an `app.spawn` progress reporter) still flow to
  the client while it decides.
- Gate is not a security boundary: the answer comes from the client, so
  validate it like any client input (`answer == "approve"`, not truthiness),
  and re-check authorisation server-side before executing anything
  sensitive.

Client side, the whole contract is two frame types:

```javascript
socket.onmessage = (e) => {
  const msg = JSON.parse(e.data);
  if (msg.type === "gate") {
    // msg.data = what to approve, msg.timeout = seconds to answer
    showApprovalDialog(msg.name, msg.data, (choice) => {
      socket.send(JSON.stringify(
        {type: "gate_response", name: msg.name, id: msg.id, value: choice}));
    });
  }
};
```

## Resume after a drop: the session log

Connections drop; conversations should not. `app.sessions` is an append-only, per-session event log you can replay from a cursor:

```python
event = app.sessions.append(session_id, "token", token)
for e in app.sessions.events(session_id, after_seq=int(request.query.get("after", "0"))):
    await ws.send_json(e.as_dict())
```

Sequence numbers start at 1 per session. The pattern, step by step:

1. **Log before you send.** Every event goes through
   `app.sessions.append(session_id, type, data)`, which stamps it with the
   next sequence number; send `event.as_dict()` (which carries `seq`) so
   the client knows where it is.
2. **Client remembers its cursor.** It stores the highest `seq` it has
   processed.
3. **Reconnect with the cursor.** After a drop the client reconnects to
   `/ws/{session_id}?after=N`; your handler replays
   `events(session_id, after_seq=N)` — exactly the events it missed — then
   goes live.
4. **Dedupe by `seq` on the client.** Replay and live can overlap at the
   seam; ignoring `seq <= cursor` makes that harmless.

```mermaid
sequenceDiagram
    participant C as Client
    participant H as Handler
    C->>H: connect /ws/s1
    H->>C: seq 1, 2, 3 (each appended to app.sessions first)
    Note over C,H: connection drops; client cursor = 3
    H->>H: seq 4, 5 appended while client is away
    C->>H: reconnect /ws/s1?after=3
    H->>C: replay seq 4, 5, then live events
```

`app.sessions.last_seq(session_id)` and `trim_before(session_id, seq)`
manage the tail and the head — trim old events so a long-lived session's log
does not grow forever (a client reconnecting with a cursor older than the
trim point simply gets what remains; tell it to resync from scratch if that
gap matters). The same log backs SSE resume — see
[Server-Sent Events](sse.md#resume-with-last-event-id).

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
- **Confusing `pause()` with `gate()`.** Pause = "slow down, I'm behind" (flow control, handler keeps running). Gate = "may I proceed?" (handler suspends awaiting an answer).
- **Gating without a timeout.** A user who closed the tab leaves your handler suspended; `timeout=` plus a safe default is the fix.
- **Forgetting the sender is in the room.** Broadcast echoes back to the sender too; design message handling for that.
