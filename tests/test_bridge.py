"""Bridge tests: these run against the Rust core (`darter._core`) driving
Python handlers, i.e. `maturin develop` + pytest. Skipped when the wheel is
not built (the pure-Python engine has its own suite).
"""

import asyncio
import os
import socket
import threading
import time

import pytest

import darter
from darter.files import UploadGuard, parse_size
from tests.conftest import TestClient

rust_core = pytest.importorskip("darter._core", reason="darter._core wheel not built")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
async def rust_serve():
    """Runs an app on the Rust engine in a daemon thread; yields (app, port)."""
    apps: list[darter.App] = []

    def make(app: darter.App) -> int:
        port = _free_port()
        thread = threading.Thread(target=app._run_rust, args=("127.0.0.1", port),
                                  daemon=True)
        thread.start()
        apps.append(app)
        return port

    yield make
    # daemon threads die with the process; nothing to join


async def _wait_ready(port: int) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            _, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.close()
            return
        except OSError:
            await asyncio.sleep(0.05)
    raise RuntimeError("rust engine did not start")


async def test_streaming_upload_counts_chunks_incrementally(rust_serve):
    app = darter.App()

    @app.post("/count", stream_body=True)
    async def count(request):
        chunks = 0
        total = 0
        sizes = []
        async for chunk in request.body_stream():
            chunks += 1
            total += len(chunk)
            sizes.append(len(chunk))
        return {"chunks": chunks, "total": total,
                "max_chunk": max(sizes, default=0)}

    port = rust_serve(app)
    await _wait_ready(port)
    async with TestClient(app, start_server=False) as client:
        client.port = port
        body = os.urandom(300_000)
        response = await client.request("POST", "/count", body=body)
        assert response.status == 200, response.body
        data = response.json()
        assert data["total"] == 300_000
        # the body arrived in bounded chunks through the bridge — not as one
        # buffered blob (the pump pushes at most 64KB per chunk)
        assert data["chunks"] > 1
        assert data["max_chunk"] <= 64 * 1024


async def test_upload_guard_rejects_partway_through(rust_serve):
    app = darter.App()
    seen_before_reject: list[int] = []

    @app.post("/limited", stream_body=True, max_size="10MB")
    async def limited(request):
        guard = UploadGuard(parse_size("64KB"), None)
        seen = 0
        try:
            async for chunk in request.body_stream():
                seen += len(chunk)
                guard.check_bytes(len(chunk))
        finally:
            seen_before_reject.append(seen)
        return {"ok": True}

    port = rust_serve(app)
    await _wait_ready(port)
    async with TestClient(app, start_server=False) as client:
        client.port = port
        # 5MB body, 64KB guard: the buffered engine would refuse the whole
        # body before the handler saw a byte; the streaming bridge lets the
        # handler consume up to the guard limit and reject mid-flight.
        body = os.urandom(5 * 1024 * 1024)
        response = await client.request("POST", "/limited", body=body)
        assert response.status == 413, response.body
        assert seen_before_reject, "handler ran"
        assert seen_before_reject[0] >= 64 * 1024, "bytes processed before rejection"


async def test_buffered_route_still_buffers(rust_serve):
    app = darter.App()

    @app.post("/echo")
    async def echo(request):
        body = bytes(request.body)
        return {"size": len(body), "tail": body[-4:].hex()}

    port = rust_serve(app)
    await _wait_ready(port)
    async with TestClient(app, start_server=False) as client:
        client.port = port
        payload = os.urandom(150_000)
        response = await client.request("POST", "/echo", body=payload)
        assert response.status == 200
        data = response.json()
        assert data["size"] == 150_000
        assert data["tail"] == payload[-4:].hex()
