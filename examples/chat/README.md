# Chat example — agentic streaming

What Darter exists for: long-lived, streaming, resumable sessions.

- `POST /chat/{session_id}` — an "agent" turn; tokens stream as SSE,
  every token appended to the session event log.
- `GET /chat/{session_id}/events` — reconnect/audit feed (SSE) with
  `Last-Event-ID` resume, then a live tail.
- `/ws/{session_id}` — websocket with rooms, `ws.pause()`/`unpause()`
  flow control, and replay-after-drop (`?after=N`).
- `POST /upload` — context files with declarative `max_size`/`types`
  limits, parsed with `MultipartParser` + `UploadGuard`.

```bash
python examples/chat/app.py
# or: darter run app:app --app-dir examples/chat --port 8000
curl -N -X POST localhost:8000/chat/demo \
  -H 'content-type: application/json' -d '{"prompt": "hello darter"}'
curl -F file=@README.md localhost:8000/upload
python examples/chat/smoke_test.py   # verified flows, no server needed
```

Sessions/rooms are in-memory per worker — this example is one process.
For approval pauses mid-turn see `ws.gate` in
[`docs/tutorial/websockets.md`](../../docs/tutorial/websockets.md).
