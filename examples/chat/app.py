"""The agentic chat example: what Darter exists for.

- POST /upload: upload context files (size + type limits, declaratively)
- POST /chat: an "agent" turn; tokens stream to the client as SSE, every
  token is appended to the session's event log
- GET /chat/{session_id}/events: reconnect/audit feed (SSE) with
  last-event-id resume
- /ws/{session_id}: websocket with rooms, flow control, and replay-after-drop

Run: python examples/chat/app.py  (or: darter run app:app --app-dir examples/chat)
"""

from __future__ import annotations

import asyncio

import darter
from darter import SSEEvent, parse_size
from darter.files import MultipartParser, UploadGuard

app = darter.App(config={"title": "agent-chat"})


# --- uploads: declarative size and type control ----------------------------

@app.post("/upload", max_size="10MB", types=["image/*", ".pdf", ".txt"])
async def upload(request):
    ctype = request.content_type or ""
    boundary = ctype.split("boundary=")[-1].strip().strip('"')
    guard = UploadGuard(parse_size("10MB"), ["image/*", ".pdf", ".txt"])
    files: list[str] = []

    def on_part(name, filename, content_type):
        guard.check_part_start(name, filename, content_type)
        files.append(filename or name)

    parser = MultipartParser(boundary, on_part, lambda data: guard.check_bytes(len(data)),
                             lambda: None)
    async for chunk in request.body_stream():
        parser.feed(chunk)
    parser.finish()
    return {"stored": files}


# --- chat: agent turns streamed as SSE, event-sourced -----------------------

@app.post("/chat/{session_id}")
async def chat(request, session_id: str):
    prompt = (await request.json())["prompt"]

    async def agent_turn():
        # Pretend agent: tokenizes the prompt. In production this is where the
        # LLM API call goes: upstream.request_stream(...) passes tokens
        # through without whole-response buffering.
        for token in f"{prompt} -> thinking… done.".split(" "):
            event = app.sessions.append(session_id, "token", token + " ")
            yield SSEEvent(data=token + " ", event="token", id=str(event.seq))
            await asyncio.sleep(0.05)
        app.sessions.append(session_id, "status", "done")
        yield SSEEvent(data="done", event="status", id="done")

    return darter.sse_response(request, agent_turn(), retry=3000, keepalive=15)


# --- reconnect/audit feed with last-event-id resume -------------------------

@app.sse("/chat/{session_id}/events")
async def events(request, session_id: str):
    cursor = int(request.last_event_id() or 0)
    for event in app.sessions.events(session_id, after_seq=cursor):
        yield SSEEvent(data=event.data, event=event.type, id=str(event.seq))
    # live tail: every 0.5s check for new events
    last = max((e.seq for e in app.sessions.events(session_id)), default=cursor)
    while True:
        await asyncio.sleep(0.5)
        for event in app.sessions.events(session_id, after_seq=last):
            last = event.seq
            yield SSEEvent(data=event.data, event=event.type, id=str(event.seq))


# --- websocket: rooms + flow control + replay after drop --------------------

rooms: dict[str, set] = {}


@app.websocket("/ws/{session_id}")
async def socket(request, ws):
    await ws.accept()
    session_id = request.path_params["session_id"]
    room = f"chat:{session_id}"
    ws.join(room)
    # replay missed events after the client's cursor
    cursor = int(request.query.get("after", "0"))
    for event in app.sessions.events(session_id, after_seq=cursor):
        await ws.send_json(event.as_dict())
    while True:
        kind, data = await ws.receive()
        if kind == "close":
            break
        if kind == "text" and data == "/pause":
            ws.pause()          # stop reading: TCP backpressure upstream
            app.spawn(_unpause_later(ws))
        elif kind == "text" and data.startswith("/say "):
            event = app.sessions.append(session_id, "message", data[5:])
            await app.broadcast(room, event.as_dict().__repr__())


async def _unpause_later(ws) -> None:
    await asyncio.sleep(2.0)
    ws.unpause()


@app.on_start
async def started():
    app.logger.info("example_ready", hint="try /ws/demo and /chat/demo")


if __name__ == "__main__":
    app.run("127.0.0.1", 8000)
