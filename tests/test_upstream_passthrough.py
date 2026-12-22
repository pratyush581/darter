"""Integration test: the chat example proxies a real (fake) streaming LLM
upstream end to end.

The fake upstream is a real Darter server that streams an SSE response with
per-token delays. Assertions cover what "no whole-response buffering" means:
tokens arrive downstream one at a time (measured), in order, and each one is
already in the session event log as it passes — over SSE and over websocket.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import time

import pytest

import darter
from tests.conftest import TestClient


def _load_chat_example():
    path = os.path.join(os.path.dirname(__file__), os.pardir, "examples", "chat.py")
    spec = importlib.util.spec_from_file_location("darter_chat_example", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def chat_example():
    return _load_chat_example()


def _fake_upstream_app(delay: float = 0.05) -> darter.App:
    """A fake LLM API: POST /v1/chat/stream streams one SSE data frame per
    prompt word, paced, then [DONE] — chunked, like the real thing."""
    app = darter.App()

    @app.post("/v1/chat/stream")
    async def stream(request):
        body = await request.json()
        prompt = body["prompt"]

        async def source():
            for token in prompt.split():
                await asyncio.sleep(delay)
                yield f'data: {json.dumps({"token": token})}\n\n'
            yield "data: [DONE]\n\n"

        return darter.Response.stream(source, content_type="text/event-stream")

    return app


async def test_llm_passthrough_streams_token_by_token(chat_example):
    upstream_app = _fake_upstream_app()
    async with TestClient(upstream_app) as upstream_client:
        proxy_app = chat_example.build_app(
            base_url=f"http://127.0.0.1:{upstream_client.port}")
        async with TestClient(proxy_app) as proxy_client:
            # raw socket: read the response as it arrives, with timestamps
            reader, writer = await asyncio.open_connection("127.0.0.1", proxy_client.port)
            payload = json.dumps({"prompt": "hello streaming world now"}).encode()
            writer.write(
                (f"POST /chat/demo HTTP/1.1\r\nhost: t\r\nconnection: close\r\n"
                 f"content-type: application/json\r\n"
                 f"content-length: {len(payload)}\r\n\r\n").encode() + payload)
            await writer.drain()

            arrivals: list[tuple[float, str]] = []
            started = time.monotonic()
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=5)
                if not line:
                    break
                text = line.decode().strip()
                if text.startswith("data: "):
                    arrivals.append((time.monotonic(), text[6:]))
                if text == "data: done":
                    break
            total = time.monotonic() - started
            writer.close()

            tokens = [data for _t, data in arrivals if data != "done"]
            assert tokens == ["hello ", "streaming ", "world ", "now "], tokens
            assert arrivals[-1][1] == "done"

            # incremental, not buffered: the stream is spread over the
            # upstream's per-token delays instead of arriving in one burst
            first_at = arrivals[0][0]
            done_at = arrivals[-1][0]
            assert done_at - first_at >= 0.12, (first_at, done_at, total)
            assert total < 5.0

            # every token is already in the session event log, in order,
            # plus the terminal status event
            events = [(e.type, e.data) for e in proxy_app.sessions.events("demo")]
            assert events == [
                ("token", "hello "), ("token", "streaming "),
                ("token", "world "), ("token", "now "), ("status", "done"),
            ]


async def test_llm_passthrough_over_websocket(chat_example):
    upstream_app = _fake_upstream_app(delay=0.02)
    async with TestClient(upstream_app) as upstream_client:
        proxy_app = chat_example.build_app(
            base_url=f"http://127.0.0.1:{upstream_client.port}")
        async with TestClient(proxy_app) as proxy_client:
            ws = await proxy_client.websocket("/ws/demo")
            await ws.send_text("/run second agent turn")

            frames = []
            while True:
                frame = json.loads(await ws.recv_text())
                frames.append(frame)
                if frame.get("type") == "status":
                    break

            tokens = [f["token"] for f in frames if f["type"] == "token"]
            assert tokens == ["second ", "agent ", "turn "]
            assert frames[-1] == {"token": "done", "type": "status", "seq": None}

            events = [(e.type, e.data) for e in proxy_app.sessions.events("demo")]
            assert events == [
                ("token", "second "), ("token", "agent "), ("token", "turn "),
                ("status", "done"),
            ]
            await ws.close()


async def test_upstream_failure_maps_to_service_unavailable(chat_example):
    upstream_app = darter.App()

    @upstream_app.post("/v1/chat/stream")
    async def broken(request):
        raise darter.BadRequest("upstream is down")

    async with TestClient(upstream_app) as upstream_client:
        proxy_app = chat_example.build_app(
            base_url=f"http://127.0.0.1:{upstream_client.port}")
        async with TestClient(proxy_app) as proxy_client:
            response = await proxy_client.request(
                "POST", "/chat/demo",
                json_body={"prompt": "anything"},
            )
            # the proxy surfaces the upstream failure as 503, not a hang
            assert response.status == 503, response.body
            assert proxy_app.sessions.events("demo") == []
