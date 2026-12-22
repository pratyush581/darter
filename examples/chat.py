"""The agentic chat example: what Darter exists for.

- POST /upload: upload context files (size + type limits, declaratively)
- POST /chat/{id}: an agent turn. With LLM_UPSTREAM_BASE_URL set, the turn is
  a real upstream LLM proxied end to end: the pooled `Upstream` client
  (circuit breaker + retry) streams the upstream's SSE response token by
  token — each token is appended to the session log and yielded downstream
  the moment it arrives, with no whole-response buffering anywhere. Without
  it, a simulated agent keeps the example runnable standalone.
- GET /chat/{session_id}/events: reconnect/audit feed (SSE) with
  last-event-id resume
- /ws/{session_id}: websocket with rooms, flow control, replay-after-drop,
  and `/run <prompt>` streaming an agent turn token by token over the socket

Run: python examples/chat.py
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any, AsyncIterator

import darter
from darter import SSEEvent, parse_size, send_file
from darter.files import MultipartParser, UploadGuard
from darter.runtime import CircuitBreaker, Upstream
from darter.sessions import SessionStore

UPSTREAM_MODEL_PATH = "/v1/chat/stream"


def make_upstream(base_url: str) -> Upstream:
    """Pooled keep-alive client for the LLM API: bounded pool, circuit
    breaker, retry with backoff + jitter, streaming passthrough."""
    return Upstream(
        base_url,
        pool_size=16,
        breaker=CircuitBreaker(failure_threshold=5, reset_timeout=10.0),
        retry_options={"retries": 2, "backoff": 0.2},
    )


async def agent_tokens(
    app: Any, upstream: Upstream, session_id: str, prompt: str,
) -> AsyncIterator[SSEEvent]:
    """Proxies one upstream LLM turn end to end.

    The upstream's chunked SSE response is read as it arrives; every complete
    `data:` frame becomes one session-log event and one downstream SSE event
    immediately. Nothing buffers the whole response — on the upstream client,
    in the session log, or on the way to the browser.
    """
    status, _headers, reader = await upstream.request_stream(
        "POST", UPSTREAM_MODEL_PATH,
        body=json.dumps({"prompt": prompt, "session": session_id}).encode(),
        headers={"content-type": "application/json", "accept": "text/event-stream"},
    )
    if status != 200:
        raise darter.ServiceUnavailable(f"upstream returned {status}")
    buffer = b""
    while True:
        chunk = await reader.read()
        if not chunk:
            break
        buffer += chunk
        while b"\n\n" in buffer:
            raw, _sep, buffer = buffer.partition(b"\n\n")
            for line in raw.split(b"\n"):
                if not line.startswith(b"data: "):
                    continue
                data = line[6:].decode("utf-8")
                if data == "[DONE]":
                    app.sessions.append(session_id, "status", "done")
                    yield SSEEvent(data="done", event="status", id="done")
                    return
                token = json.loads(data)["token"]
                event = app.sessions.append(session_id, "token", token + " ")
                yield SSEEvent(data=token + " ", event="token", id=str(event.seq))


async def simulated_tokens(
    app: Any, session_store: SessionStore, session_id: str, prompt: str,
) -> AsyncIterator[SSEEvent]:
    """Fallback agent so the example runs without an upstream configured."""
    for token in f"{prompt} -> thinking… done.".split(" "):
        event = session_store.append(session_id, "token", token + " ")
        yield SSEEvent(data=token + " ", event="token", id=str(event.seq))
        await asyncio.sleep(0.05)
    session_store.append(session_id, "status", "done")
    yield SSEEvent(data="done", event="status", id="done")


def build_app(base_url: str | None = None) -> darter.App:
    """Builds the chat app. `base_url` points at the LLM API; without it (and
    without LLM_UPSTREAM_BASE_URL in the environment) turns are simulated."""
    app = darter.App(config={"title": "agent-chat"})
    resolved = base_url or os.environ.get("LLM_UPSTREAM_BASE_URL") or ""
    upstream = make_upstream(resolved) if resolved else None

    def turn_source(session_id: str, prompt: str) -> AsyncIterator[SSEEvent]:
        if upstream is not None:
            return agent_tokens(app, upstream, session_id, prompt)
        return simulated_tokens(app, app.sessions, session_id, prompt)

    # --- uploads: declarative size and type control ------------------------

    @app.post("/upload", max_size="10MB", types=["image/*", ".pdf", ".txt"])
    async def upload(request):
        ctype = request.content_type or ""
        boundary = ctype.split("boundary=")[-1].strip().strip('"')
        guard = UploadGuard(parse_size("10MB"), ["image/*", ".pdf", ".txt"])
        files: list[str] = []

        def on_part(name, filename, content_type):
            guard.check_part_start(name, filename, content_type)
            files.append(filename or name)

        parser = MultipartParser(boundary, on_part,
                                 lambda data: guard.check_bytes(len(data)),
                                 lambda: None)
        async for chunk in request.body_stream():
            parser.feed(chunk)
        parser.finish()
        return {"stored": files}

    # --- chat: agent turns streamed as SSE, event-sourced -------------------

    @app.post("/chat/{session_id}")
    async def chat(request, session_id: str):
        prompt = (await request.json())["prompt"]
        return darter.sse_response(request, turn_source(session_id, prompt),
                                   retry=3000, keepalive=15)

    # --- reconnect/audit feed with last-event-id resume ---------------------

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

    # --- websocket: rooms + flow control + replay after drop ----------------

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
            elif kind == "text" and data.startswith("/run "):
                # an agent turn streamed token by token over this socket
                async for sse_event in turn_source(session_id, data[5:]):
                    raw_id = str(sse_event.id) if sse_event.id is not None else ""
                    await ws.send_json({
                        "token": sse_event.data,
                        "type": sse_event.event,
                        "seq": int(raw_id) if raw_id.isdigit() else None,
                    })

    @app.on_start
    async def started():
        app.logger.info("example_ready", upstream=bool(resolved),
                        hint="try /ws/demo and /chat/demo")

    return app


async def _unpause_later(ws) -> None:
    await asyncio.sleep(2.0)
    ws.unpause()


app = build_app()

if __name__ == "__main__":
    app.run("127.0.0.1", 8000)
