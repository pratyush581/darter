import asyncio

import darter
from darter.sessions import SessionStore
from tests.conftest import TestClient


async def test_echo_close_and_codes():
    app = darter.App()

    @app.websocket("/ws")
    async def handler(request, ws):
        await ws.accept()
        while True:
            kind, data = await ws.receive()
            if kind == "close":
                break
            if kind == "text":
                await ws.send_json({"echo": data})
            elif kind == "binary":
                await ws.send(data)

    async with TestClient(app) as client:
        ws = await client.websocket("/ws")
        await ws.send_text("hello")
        opcode, payload = await ws.recv()
        assert opcode == 1 and b"hello" in payload
        await ws.send_close(1000)
        # server echoes close
        for _ in range(50):
            opcode, payload = await ws.recv()
            if opcode == 8:
                break
            await asyncio.sleep(0.01)
        assert opcode == 8


async def test_ping_auto_pong():
    app = darter.App()

    @app.websocket("/ws")
    async def handler(request, ws):
        await ws.accept()
        while True:
            kind, _data = await ws.receive()
            if kind == "close":
                break

    async with TestClient(app) as client:
        ws = await client.websocket("/ws")
        await ws._send_frame(0x9, b"keepme", masked=True)  # ping
        opcode, payload = await ws.recv()
        assert opcode == 0xA and payload == b"keepme"  # pong
        await ws.close()


async def test_pause_resume_flow_control():
    app = darter.App()

    @app.websocket("/ws")
    async def handler(request, ws):
        await ws.accept()

        async def later_unpause():
            await asyncio.sleep(0.2)
            ws.unpause()

        while True:
            kind, data = await ws.receive()
            if kind == "close":
                break
            if kind == "text" and data == "pause":
                ws.pause()
                app.spawn(later_unpause())
                continue
            if kind == "text":
                # while paused nothing is read from the socket; after
                # unpause the backlog arrives in order — flow control works
                await ws.send(f"after:{data}")

    async with TestClient(app) as client:
        ws = await client.websocket("/ws")
        await ws.send_text("pause")
        await ws.send_text("queued")
        text = await ws.recv_text()
        assert text == "after:queued"
        await ws.close()


async def test_rooms_broadcast():
    app = darter.App()

    @app.websocket("/room/{room}")
    async def room(request, ws):
        await ws.accept()
        ws.join(request.path_params["room"])
        while True:
            kind, data = await ws.receive()
            if kind == "close":
                break
            if kind == "text":
                await app.broadcast(request.path_params["room"], f"chat: {data}")

    async with TestClient(app) as client:
        alice = await client.websocket("/room/lobby")
        bob = await client.websocket("/room/lobby")
        await alice.send_text("hi")
        text = await alice.recv_text()
        assert text == "chat: hi"
        text = await bob.recv_text()
        assert text == "chat: hi"
        await alice.close()
        await bob.close()


async def test_resume_from_session_log():
    """The resume-after-drop story: events land in the session log; a
    reconnecting client replays everything after its cursor."""
    app = darter.App()
    store = SessionStore()

    @app.websocket("/chat/{session_id}")
    async def chat(request, ws):
        await ws.accept()
        session_id = request.path_params["session_id"]
        cursor = int(request.query.get("after", "0"))
        for event in store.events(session_id, after_seq=cursor):
            await ws.send_json(event.as_dict())
        while True:
            kind, data = await ws.receive()
            if kind == "close":
                break
            if kind == "text" and data.startswith("/say "):
                event = store.append(session_id, "message", data[5:])
                await app.broadcast(f"chat:{session_id}", event.as_dict().__repr__())

    store.append("s1", "message", "first")
    store.append("s1", "message", "second")

    async with TestClient(app) as client:
        ws = await client.websocket("/chat/s1")
        await ws.send_close(1000)

        # reconnect with cursor=1: only the missed event replays
        ws = await client.websocket("/chat/s1?after=1")
        text = await ws.recv_text()
        assert "second" in text
        await ws.send_close(1000)
