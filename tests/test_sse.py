import asyncio

import darter
from darter import SSEEvent
from tests.conftest import TestClient


async def test_sse_events_ids_and_last_event_id():
    app = darter.App()
    seen_last_id: list[str | None] = []

    @app.sse("/events")
    async def events(request):
        seen_last_id.append(request.last_event_id())
        counter = int(request.last_event_id() or 0)
        async def source():
            for i in range(counter + 1, counter + 4):
                yield SSEEvent(data={"n": i}, event="tick", id=str(i))
        return source

    async with TestClient(app) as client:
        response = await client.request("GET", "/events", headers={"last-event-id": "2"})
        assert response.headers["content-type"].startswith("text/event-stream")
        body = response.body.decode()
        assert "event: tick" in body
        assert "id: 3" in body
        assert '"n": 3' in body
        assert body.count("\n\n") >= 3
        assert seen_last_id[-1] == "2"


async def test_sse_retry_hint_and_keepalive():
    app = darter.App()

    @app.sse("/slow", retry=5000, keepalive=0.05)
    async def slow(request):
        async def source():
            yield SSEEvent(data="one", retry=5000)
            await asyncio.sleep(0.2)  # longer than keepalive -> comment ping
            yield SSEEvent(data="two")
        return source

    async with TestClient(app) as client:
        response = await client.request("GET", "/slow")
        body = response.body.decode()
        assert "retry: 5000" in body
        assert ": keep-alive" in body
        assert body.index("data: one") < body.index(": keep-alive") < body.index("data: two")


async def test_sse_plain_strings_and_dicts():
    app = darter.App()

    @app.sse("/plain")
    async def plain(request):
        async def source():
            yield "raw"
            yield {"structured": True}
        return source

    async with TestClient(app) as client:
        response = await client.request("GET", "/plain")
        body = response.body.decode()
        assert "data: raw\n" in body
        assert '"structured": true' in body
