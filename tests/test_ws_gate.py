"""ws.gate: handler pauses exactly there until the client answers.

Real sockets on the Python engine (tests/conftest.py TestClient) plus a
Rust-engine subprocess parity test: gate lives in WsFacade over
send/receive, so both engines inherit the same wire protocol:

  server -> {"type": "gate", "name": N, "id": I[, "data": D][, "timeout": S]}
  client -> {"type": "gate_response", "name": N, "id": I, "value": V}
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import socket
import struct
import subprocess
import sys
import time
import urllib.request
from typing import Any

import pytest

import darter
from tests.conftest import TestClient


async def recv_json(ws: Any) -> Any:
    return json.loads(await asyncio.wait_for(ws.recv_text(), timeout=5))


async def send_json(ws: Any, value: Any) -> None:
    await ws.send_text(json.dumps(value))


async def wait_for_event(events: list, timeout: float = 5) -> None:
    deadline = time.monotonic() + timeout
    while not events and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert events, "handler never recorded the expected event"


async def test_gate_blocks_notifies_and_resumes_with_value():
    app = darter.App()
    order: list[str] = []

    @app.websocket("/ws")
    async def handler(request, ws):
        await ws.accept()
        order.append("before")
        await ws.send_json({"step": "before"})
        value = await ws.gate("approve", timeout=5, data={"amount": 42})
        order.append("after")
        await ws.send_json({"step": "after", "value": value})

    async with TestClient(app) as client:
        ws = await client.websocket("/ws")
        assert await recv_json(ws) == {"step": "before"}
        frame = await recv_json(ws)
        assert frame == {"type": "gate", "name": "approve", "id": 1,
                         "data": {"amount": 42}, "timeout": 5}
        # Handler is parked at the gate: nothing else arrives.
        with pytest.raises((TimeoutError, asyncio.TimeoutError)):
            await asyncio.wait_for(ws.recv_text(), timeout=0.3)
        assert order == ["before"]
        await send_json(ws, {"type": "gate_response", "name": "approve",
                             "id": frame["id"], "value": {"ok": True}})
        assert await recv_json(ws) == {"step": "after", "value": {"ok": True}}
        assert order == ["before", "after"]
        await ws.close()


async def test_sequential_gates_reuse_name_and_response_forms():
    app = darter.App()

    @app.websocket("/ws")
    async def handler(request, ws):
        await ws.accept()
        first = await ws.gate("step")
        second = await ws.gate("step")          # same name, new id
        third = await ws.gate("step")
        await ws.send_json({"values": [first, second, third]})

    async with TestClient(app) as client:
        ws = await client.websocket("/ws")
        frame = await recv_json(ws)
        assert frame == {"type": "gate", "name": "step", "id": 1}
        # No id: matches the oldest pending gate of that name.
        await send_json(ws, {"type": "gate_response", "name": "step",
                             "value": 1})
        frame = await recv_json(ws)
        assert frame["id"] == 2
        # "action" is the alias when "value" is absent.
        await send_json(ws, {"type": "gate_response", "name": "step",
                             "id": 2, "action": "go"})
        frame = await recv_json(ws)
        assert frame["id"] == 3
        # Neither value nor action -> None.
        await send_json(ws, {"type": "gate_response", "name": "step", "id": 3})
        assert await recv_json(ws) == {"values": [1, "go", None]}
        await ws.close()


async def test_gate_timeout_then_late_and_unknown_responses_ignored():
    app = darter.App()

    @app.websocket("/ws")
    async def handler(request, ws):
        await ws.accept()
        try:
            await ws.gate("confirm", timeout=0.3)
            await ws.send_json({"result": "resumed"})
        except darter.GateTimeout as exc:
            await ws.send_json({"result": "timeout", "name": exc.name,
                                "timeout": exc.timeout})
        # Same name again: the late response to gate 1 must not resume it.
        value = await ws.gate("confirm", timeout=5)
        await ws.send_json({"result": "second", "value": value})

    async with TestClient(app) as client:
        ws = await client.websocket("/ws")
        frame = await recv_json(ws)
        assert frame["id"] == 1 and frame["timeout"] == 0.3
        assert await recv_json(ws) == {"result": "timeout",
                                       "name": "confirm", "timeout": 0.3}
        frame = await recv_json(ws)
        assert frame["id"] == 2
        # Late (old id), unknown id, and wrong name: all dropped.
        await send_json(ws, {"type": "gate_response", "name": "confirm",
                             "id": 1, "value": "late"})
        await send_json(ws, {"type": "gate_response", "name": "confirm",
                             "id": 999, "value": "unknown"})
        await send_json(ws, {"type": "gate_response", "name": "other",
                             "id": 2, "value": "wrong-name"})
        with pytest.raises((TimeoutError, asyncio.TimeoutError)):
            await asyncio.wait_for(ws.recv_text(), timeout=0.3)
        await send_json(ws, {"type": "gate_response", "name": "confirm",
                             "id": 2, "value": "fresh"})
        assert await recv_json(ws) == {"result": "second", "value": "fresh"}
        await ws.close()


async def test_disconnect_while_gated_raises_gate_closed():
    app = darter.App()
    events: list[tuple] = []

    @app.websocket("/ws")
    async def handler(request, ws):
        await ws.accept()
        try:
            await ws.gate("approve")
            events.append(("resumed",))
        except darter.GateClosed as exc:
            events.append(("closed", exc.name, exc.close_code))
        except ConnectionError:  # GateClosed must be a ConnectionError
            events.append(("connection-error",))

    async with TestClient(app) as client:
        ws = await client.websocket("/ws")
        assert (await recv_json(ws))["type"] == "gate"
        ws.writer.close()  # abrupt drop, no close frame
        await wait_for_event(events)
        assert events == [("closed", "approve", 1006)]


async def test_close_frame_while_gated_raises_gate_closed_with_code():
    app = darter.App()
    events: list[tuple] = []

    @app.websocket("/ws")
    async def handler(request, ws):
        await ws.accept()
        try:
            await ws.gate("approve")
        except darter.GateClosed as exc:
            events.append((exc.close_code, exc.close_reason))

    async with TestClient(app) as client:
        ws = await client.websocket("/ws")
        assert (await recv_json(ws))["type"] == "gate"
        await ws.send_close(1001, "going away")
        await wait_for_event(events)
        assert events == [(1001, "going away")]
        await ws.close()


async def test_cancelled_gate_cleans_up_and_late_response_is_dropped():
    app = darter.App()
    facades: list[Any] = []

    @app.websocket("/ws")
    async def handler(request, ws):
        await ws.accept()
        facades.append(ws)
        gate_task = asyncio.ensure_future(ws.gate("approve"))
        await asyncio.sleep(0.2)
        gate_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await gate_task
        await ws.send_json({"cancelled": True,
                            "waiters": len(ws._gate_waiters)})
        while True:
            message = await ws.receive()
            if message[0] == "close":
                break
            if message[0] == "text":
                await ws.send(f"echo:{message[1]}")

    async with TestClient(app) as client:
        ws = await client.websocket("/ws")
        frame = await recv_json(ws)
        assert await recv_json(ws) == {"cancelled": True, "waiters": 0}
        # Late response is protocol, not an application message.
        await send_json(ws, {"type": "gate_response", "name": "approve",
                             "id": frame["id"], "value": "late"})
        await ws.send_text("hello")
        assert await asyncio.wait_for(ws.recv_text(), timeout=5) == "echo:hello"
        assert facades[0]._gate_waiters == {}
        await ws.close()


async def test_messages_while_gated_are_buffered_for_receive_in_order():
    app = darter.App()

    @app.websocket("/ws")
    async def handler(request, ws):
        await ws.accept()
        value = await ws.gate("approve", timeout=5)
        first = await ws.receive()
        second = await ws.receive()
        await ws.send_json({"value": value, "buffered": [
            first[1], second[1].decode()]})

    async with TestClient(app) as client:
        ws = await client.websocket("/ws")
        frame = await recv_json(ws)
        await ws.send_text("one")
        await ws.send_binary(b"two")
        await send_json(ws, {"type": "gate_response", "name": "approve",
                             "id": frame["id"], "value": "yes"})
        assert await recv_json(ws) == {"value": "yes",
                                       "buffered": ["one", "two"]}
        await ws.close()


async def test_concurrent_receive_and_room_broadcast_while_gated():
    app = darter.App()

    @app.websocket("/room")
    async def handler(request, ws):
        await ws.accept()
        ws.join("lobby")
        received: list[str] = []

        async def receiver() -> None:
            while True:
                message = await ws.receive()
                if message[0] == "close":
                    return
                if message[0] == "text":
                    received.append(message[1])
                    await ws.send_json({"received": message[1]})

        task = asyncio.ensure_future(receiver())
        try:
            value = await ws.gate("approve", timeout=5)
            await ws.send_json({"gate": value, "received": received})
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async with TestClient(app) as client:
        alice = await client.websocket("/room")
        bob = await client.websocket("/room")
        frame_a = await recv_json(alice)
        frame_b = await recv_json(bob)
        # Broadcast reaches both gated members (sends keep flowing).
        await app.broadcast("lobby", "announcement")
        assert await asyncio.wait_for(alice.recv_text(), timeout=5) == \
            "announcement"
        assert await asyncio.wait_for(bob.recv_text(), timeout=5) == \
            "announcement"
        # Alice's ordinary message goes to her receiver task, not the gate.
        await alice.send_text("chat")
        assert await recv_json(alice) == {"received": "chat"}
        await send_json(alice, {"type": "gate_response", "name": "approve",
                                "id": frame_a["id"], "value": "ok"})
        assert await recv_json(alice) == {"gate": "ok", "received": ["chat"]}
        await send_json(bob, {"type": "gate_response", "name": "approve",
                              "id": frame_b["id"], "value": "ok"})
        assert (await recv_json(bob))["gate"] == "ok"
        await alice.close()
        await bob.close()


async def test_gate_while_paused_times_out_and_late_response_dropped():
    app = darter.App()

    @app.websocket("/ws")
    async def handler(request, ws):
        await ws.accept()
        ws.pause()
        try:
            await ws.gate("approve", timeout=0.3)
            result = "resumed"
        except darter.GateTimeout:
            result = "timeout"
        ws.unpause()
        await ws.send_json({"result": result})
        message = await ws.receive()
        await ws.send(f"next:{message[1]}")

    async with TestClient(app) as client:
        ws = await client.websocket("/ws")
        frame = await recv_json(ws)  # gate frame still sent while paused
        # Answered immediately, but the socket is not read while paused.
        await send_json(ws, {"type": "gate_response", "name": "approve",
                             "id": frame["id"], "value": "yes"})
        assert await recv_json(ws) == {"result": "timeout"}
        await ws.send_text("after")
        # The late gate_response is dropped; "after" is next for receive().
        assert await asyncio.wait_for(ws.recv_text(), timeout=5) == "next:after"
        await ws.close()


async def test_gate_while_paused_resumes_after_unpause():
    app = darter.App()

    @app.websocket("/ws")
    async def handler(request, ws):
        await ws.accept()
        ws.pause()

        async def later_unpause() -> None:
            await asyncio.sleep(0.2)
            ws.unpause()

        app.spawn(later_unpause())
        value = await ws.gate("approve", timeout=5)
        await ws.send_json({"value": value})

    async with TestClient(app) as client:
        ws = await client.websocket("/ws")
        frame = await recv_json(ws)
        await send_json(ws, {"type": "gate_response", "name": "approve",
                             "id": frame["id"], "value": "yes"})
        assert await recv_json(ws) == {"value": "yes"}
        await ws.close()


async def test_server_close_while_gated_wakes_handler():
    app = darter.App()
    events: list[tuple] = []

    @app.websocket("/ws")
    async def handler(request, ws):
        await ws.accept()

        async def closer() -> None:
            await asyncio.sleep(0.2)
            await ws.close(1012, "restart")

        app.spawn(closer())
        try:
            await ws.gate("approve")
        except darter.GateClosed as exc:
            events.append((exc.close_code, exc.close_reason))

    async with TestClient(app) as client:
        ws = await client.websocket("/ws")
        assert (await recv_json(ws))["type"] == "gate"
        opcode, payload = await asyncio.wait_for(ws.recv(), timeout=5)
        assert opcode == 8
        assert struct.unpack("!H", payload[:2])[0] == 1012
        await wait_for_event(events)
        assert events == [(1012, "restart")]
        await ws.close()


async def test_concurrent_gates_routed_by_id():
    app = darter.App()

    @app.websocket("/ws")
    async def handler(request, ws):
        await ws.accept()
        first, second = await asyncio.gather(
            ws.gate("first", timeout=5), ws.gate("second", timeout=5))
        await ws.send_json({"first": first, "second": second})

    async with TestClient(app) as client:
        ws = await client.websocket("/ws")
        frames = [await recv_json(ws), await recv_json(ws)]
        by_name = {frame["name"]: frame for frame in frames}
        # Answer in reverse order; each waiter gets its own value.
        for name in ("second", "first"):
            await send_json(ws, {"type": "gate_response", "name": name,
                                 "id": by_name[name]["id"], "value": name})
        assert await recv_json(ws) == {"first": "first", "second": "second"}
        await ws.close()


async def test_shutdown_while_gated_wakes_handler_with_1001():
    app = darter.App()
    events: list[tuple] = []

    @app.websocket("/ws")
    async def handler(request, ws):
        await ws.accept()
        try:
            await ws.gate("approve")
        except darter.GateClosed as exc:
            events.append((exc.close_code, exc.close_reason))

    async with TestClient(app) as client:
        ws = await client.websocket("/ws")
        assert (await recv_json(ws))["type"] == "gate"
        await asyncio.wait_for(app.shutdown(timeout=2), timeout=10)
        assert events == [(1001, "server shutting down")]
        await ws.close()


async def test_gate_validation_and_gate_after_close():
    from darter.app import WsFacade

    class FakeImpl:
        state = "open"

        async def send(self, data: str | bytes) -> None:
            raise ConnectionError("gone")

        async def receive(self) -> tuple:
            return ("close", 1006, "connection closed")

        async def close(self, code: int = 1000, reason: str = "") -> None:
            pass

    facade = WsFacade(FakeImpl(), app=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        await facade.gate("")
    with pytest.raises(ValueError):
        await facade.gate("x", timeout=0)
    with pytest.raises(ValueError):
        await facade.gate("x", timeout=-1)
    with pytest.raises(TypeError):
        await facade.gate("x", data=object())
    assert facade._gate_waiters == {}
    # Send on a dead socket surfaces as GateClosed, waiter cleaned up.
    with pytest.raises(darter.GateClosed):
        await facade.gate("x")
    assert facade._gate_waiters == {}
    await facade.close(1000, "done")
    with pytest.raises(darter.GateClosed):
        await facade.gate("x")
    # receive() after close: close tuple once, then ConnectionError.
    assert await facade.receive() == ("close", 1000, "done")
    with pytest.raises(ConnectionError):
        await facade.receive()


# -- Rust engine parity -----------------------------------------------------

RUST_APP = """
import darter

app = darter.App()
app.health_route()

@app.websocket("/ws")
async def handler(request, ws):
    await ws.accept()
    first = await ws.gate("approve", timeout=10, data={"n": 1})
    try:
        await ws.gate("confirm", timeout=0.3)
        second = "resumed"
    except darter.GateTimeout:
        second = "timeout"
    third = await ws.gate("approve", timeout=10)
    await ws.send_json({"first": first, "second": second, "third": third})

app.run("127.0.0.1", PORT)
"""


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class RawWs:
    """Minimal masked-frame websocket client over a real socket."""

    def __init__(self, port: int, path: str) -> None:
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        key = base64.b64encode(os.urandom(12)).decode()
        self.sock.sendall((
            f"GET {path} HTTP/1.1\r\nhost: test\r\nupgrade: websocket\r\n"
            f"connection: Upgrade\r\nsec-websocket-key: {key}\r\n"
            "sec-websocket-version: 13\r\n\r\n").encode())
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            chunk = self.sock.recv(1)
            assert chunk, "handshake EOF"
            head += chunk
        assert b"101" in head.split(b"\r\n")[0], head

    def send_text(self, text: str) -> None:
        payload = text.encode()
        assert len(payload) < 126
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes([0x81, 0x80 | len(payload)]) + mask + masked)

    def recv_text(self) -> str:
        head = self._read(2)
        length = head[1] & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read(8))[0]
        return self._read(length).decode()

    def _read(self, count: int) -> bytes:
        data = b""
        while len(data) < count:
            chunk = self.sock.recv(count - len(data))
            assert chunk, "socket EOF"
            data += chunk
        return data

    def close(self) -> None:
        self.sock.close()


@pytest.mark.skipif(not darter.App().has_rust_core(),
                    reason="Rust core (darter._core) not built")
def test_gate_on_rust_engine(tmp_path):
    port = _free_port()
    script = tmp_path / "rust_gate_app.py"
    script.write_text(RUST_APP.replace("PORT", str(port)))
    env = dict(os.environ)
    env["PYTHONPATH"] = os.getcwd()
    proc = subprocess.Popen(
        [sys.executable, str(script)], env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.time() + 20
        while True:
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/healthz", timeout=2) as resp:
                    assert resp.status == 200
                break
            except Exception:  # noqa: BLE001 - not up yet
                assert time.time() < deadline, "rust server did not start"
                assert proc.poll() is None, "rust server exited early"
                time.sleep(0.1)
        ws = RawWs(port, "/ws")
        try:
            frame = json.loads(ws.recv_text())
            assert frame == {"type": "gate", "name": "approve", "id": 1,
                             "data": {"n": 1}, "timeout": 10}
            ws.send_text(json.dumps(
                {"type": "gate_response", "name": "approve", "id": 1,
                 "value": "yes"}))
            frame = json.loads(ws.recv_text())
            assert frame["name"] == "confirm" and frame["id"] == 2
            # Let it time out server-side; next gate reuses "approve".
            frame = json.loads(ws.recv_text())
            assert frame == {"type": "gate", "name": "approve", "id": 3,
                             "timeout": 10}
            # Late response to the timed-out gate is ignored on Rust too.
            ws.send_text(json.dumps(
                {"type": "gate_response", "name": "confirm", "id": 2,
                 "value": "late"}))
            ws.send_text(json.dumps(
                {"type": "gate_response", "name": "approve", "id": 3,
                 "value": 7}))
            assert json.loads(ws.recv_text()) == {
                "first": "yes", "second": "timeout", "third": 7}
        finally:
            ws.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
