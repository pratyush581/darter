"""Worker runner tests: SO_REUSEPORT workers, crash restarts, zero-downtime
handover, and the kill-a-worker-mid-session reconnect+resume integration.

The session log in this test lives outside the workers (a JSONL file behind
the framework's `SessionStore.persist` hook), which is the design that makes
worker death lose nothing: clients reconnect to any worker and replay.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import socket
import threading
import time

import pytest

import darter
from darter.sessions import SessionEvent, SessionStore
from darter.workers import Supervisor
from tests.conftest import TestWs

pytestmark = pytest.mark.skipif(
    os.name != "posix" or not hasattr(socket, "SO_REUSEPORT"),
    reason="SO_REUSEPORT workers need a POSIX kernel",
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def _wait_ready(port: int) -> None:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            _, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.close()
            return
        except OSError:
            await asyncio.sleep(0.05)
    raise RuntimeError("workers did not come up")


async def _get_status(port: int, path: str) -> int:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(
        f"GET {path} HTTP/1.1\r\nhost: t\r\nconnection: close\r\n\r\n".encode())
    await writer.drain()
    raw = await reader.read(-1)
    writer.close()
    return int(raw.split(b" ")[1])


async def _ws_connect(port: int, path: str) -> TestWs:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    key = base64.b64encode(os.urandom(12)).decode()
    request = (
        f"GET {path} HTTP/1.1\r\nhost: t\r\nupgrade: websocket\r\n"
        f"connection: Upgrade\r\nsec-websocket-key: {key}\r\n"
        "sec-websocket-version: 13\r\n\r\n"
    )
    writer.write(request.encode())
    await writer.drain()
    head = bytearray()
    while not bytes(head).endswith(b"\r\n\r\n"):
        head.extend(await reader.readexactly(1))
    text = bytes(head).decode()
    if "101" not in text.split("\r\n")[0]:
        raise RuntimeError(f"handshake failed: {text}")
    return TestWs(reader, writer)


class FileBackedSessions(SessionStore):
    """The session event log persisted to a JSONL file outside the workers,
    via the framework's persist hook. Any worker can replay any session."""

    def __init__(self, path) -> None:
        super().__init__(persist=self._persist_event)
        self.path = str(path)
        self._lock = threading.Lock()

    def _persist_event(self, session_id: str, event: SessionEvent) -> None:
        record = {"sid": session_id, **event.as_dict()}
        with self._lock, open(self.path, "a") as handle:
            handle.write(json.dumps(record) + "\n")

    def _hydrate(self, session_id: str) -> None:
        if not os.path.exists(self.path):
            return
        known = {e.seq for e in self._sessions.get(session_id, ())}
        with open(self.path) as handle:
            for line in handle:
                record = json.loads(line)
                if record["sid"] != session_id or record["seq"] in known:
                    continue
                event = SessionEvent(seq=record["seq"], type=record["type"],
                                     data=record["data"], ts=record["ts"])
                self._sessions.setdefault(session_id, []).append(event)
                self._next_seq[session_id] = max(
                    self._next_seq.get(session_id, 0), record["seq"])
                known.add(record["seq"])

    def events(self, session_id: str, after_seq: int = 0):
        self._hydrate(session_id)
        return super().events(session_id, after_seq)

    def last_seq(self, session_id: str) -> int:
        self._hydrate(session_id)
        return super().last_seq(session_id)


def _resume_app(path) -> darter.App:
    app = darter.App()
    app.sessions = FileBackedSessions(path)

    @app.websocket("/ws/{session_id}")
    async def socket(request, ws):
        await ws.accept()
        session_id = request.path_params["session_id"]
        cursor = int(request.query.get("after", "0"))
        for event in app.sessions.events(session_id, after_seq=cursor):
            await ws.send_json(event.as_dict())
        while True:
            kind, data = await ws.receive()
            if kind == "close":
                break
            if kind == "text" and data.startswith("/say "):
                event = app.sessions.append(session_id, "message", data[5:])
                await ws.send_json({"ack": event.seq})

    return app


@pytest.mark.parametrize("engine", ["rust", "python"])
async def test_kill_worker_mid_session_reconnect_and_resume(tmp_path, engine):
    if engine == "rust":
        pytest.importorskip("darter._core", reason="darter._core wheel not built")
    app = _resume_app(tmp_path / "sessions.jsonl")
    port = _free_port()
    supervisor = Supervisor(app, host="127.0.0.1", port=port, workers=2,
                            engine=engine, restart_backoff=0.05,
                            poll_interval=0.05)
    supervisor.start()
    try:
        await _wait_ready(port)

        # session opens on one of the workers
        ws = await _ws_connect(port, "/ws/demo")
        await ws.send_text("/say one")
        assert json.loads(await ws.recv_text())["ack"] == 1
        await ws.send_text("/say two")
        await asyncio.sleep(0.3)  # event 2 is durably logged
        try:  # consume the ack if it arrived before the kill
            await asyncio.wait_for(ws.recv_text(), timeout=0.2)
        except (asyncio.TimeoutError, ConnectionError, RuntimeError):
            pass

        # kill one worker outright (SIGKILL: a real crash, no drain)
        victim = supervisor.workers[0].process
        victim.kill()
        deadline = time.monotonic() + 10
        while supervisor.all_alive() < 2 and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert supervisor.all_alive() == 2, "supervisor replaced the crashed worker"

        # the client reconnects with its cursor; replay restores the session
        ws2 = None
        deadline = time.monotonic() + 10
        while ws2 is None and time.monotonic() < deadline:
            try:
                ws2 = await _ws_connect(port, "/ws/demo?after=1")
            except (OSError, RuntimeError):
                await asyncio.sleep(0.1)
        replay = json.loads(await ws2.recv_text())
        assert replay["seq"] == 2 and replay["data"] == "two", replay
        await ws2.close()
    finally:
        supervisor.stop(grace=1.0)


async def test_supervisor_restarts_crashed_workers(tmp_path):
    app = darter.App()

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    port = _free_port()
    supervisor = Supervisor(app, host="127.0.0.1", port=port, workers=2,
                            engine="python", restart_backoff=0.05,
                            poll_interval=0.05)
    supervisor.start()
    try:
        await _wait_ready(port)
        assert await _get_status(port, "/ping") == 200
        supervisor.workers[0].process.kill()
        deadline = time.monotonic() + 10
        while supervisor.all_alive() < 2 and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert supervisor.all_alive() == 2
        assert len(supervisor.crashes) == 1
        assert await _get_status(port, "/ping") == 200
    finally:
        supervisor.stop(grace=1.0)


async def test_handover_zero_downtime(tmp_path):
    app = darter.App()

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    port = _free_port()
    supervisor = Supervisor(app, host="127.0.0.1", port=port, workers=2,
                            engine="python", restart_backoff=0.05,
                            poll_interval=0.05)
    supervisor.start()
    try:
        await _wait_ready(port)
        failures: list[str] = []
        done = asyncio.Event()

        async def pinger() -> None:
            while not done.is_set():
                try:
                    status = await _get_status(port, "/ping")
                    if status != 200:
                        failures.append(f"status {status}")
                except Exception as exc:  # noqa: BLE001
                    failures.append(repr(exc))
                await asyncio.sleep(0.02)

        pinger_task = asyncio.create_task(pinger())
        await asyncio.sleep(0.3)

        old_workers = [w.process.pid for w in supervisor.workers]
        await asyncio.get_running_loop().run_in_executor(
            None, lambda: supervisor.handover(grace=3.0, settle=0.2))
        new_workers = [w.process.pid for w in supervisor.workers]
        assert set(new_workers).isdisjoint(old_workers), "new generation took over"

        await asyncio.sleep(0.3)
        done.set()
        await pinger_task
        assert not failures, failures

        # the drained generation is gone; the successors serve
        assert await _get_status(port, "/ping") == 200
    finally:
        supervisor.stop(grace=1.0)
