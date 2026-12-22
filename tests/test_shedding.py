"""Load-shedding tier tests, end to end.

- Rust engine (through the PyO3 bridge): TTL admission queue, hard-limit 503,
  request.load_level / app.load_level propagation, and a connection storm.
- Python engine: the same tiers via the asyncio Shedder.

The core-native storm tests live in crates/darter-core/tests.
"""

import asyncio
import socket
import threading
import time

import pytest

import darter
from darter.runtime import Shedder
from tests.conftest import TestClient

rust_core = pytest.importorskip("darter._core", reason="darter._core wheel not built")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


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


def _shedding_app() -> darter.App:
    app = darter.App()

    @app.get("/level")
    async def level(request):
        return {"level": request.load_level, "app_level": app.load_level}

    return app


async def _open_idle(port: int):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    return reader, writer


async def test_rust_engine_shedding_tiers(rust_serve):
    app = _shedding_app()
    app.shedder = Shedder(soft_limit=2, hard_limit=3, queue_ttl=1.0)
    port = rust_serve(app)
    await _wait_ready(port)
    async with TestClient(app, start_server=False) as client:
        client.port = port

        # tier 0: nothing held, request below the soft limit
        response = await client.request("GET", "/level")
        assert response.status == 200
        assert response.json()["level"] == 0

        # tier 1: one idle connection held pushes us over the soft limit
        held = [await _open_idle(port)]
        await asyncio.sleep(0.1)
        response = await client.request("GET", "/level")
        assert response.status == 200, response.body
        assert response.json()["level"] == 1
        assert response.json()["app_level"] == 1

        # tier 2: three idle connections fill the hard limit -> immediate 503
        held.append(await _open_idle(port))
        held.append(await _open_idle(port))
        await asyncio.sleep(0.2)
        response = await client.request("GET", "/level")
        assert response.status == 503, response.body

        for _, writer in held:
            writer.close()
        await asyncio.sleep(0.3)
        response = await client.request("GET", "/level")
        assert response.status == 200 and response.json()["level"] == 0


async def test_rust_engine_connection_storm(rust_serve):
    app = _shedding_app()
    app.shedder = Shedder(soft_limit=1, hard_limit=3, queue_ttl=0.2)
    port = rust_serve(app)
    await _wait_ready(port)
    async with TestClient(app, start_server=False) as client:
        client.port = port
        results = await asyncio.gather(
            *[client.request("GET", "/level") for _ in range(12)],
            return_exceptions=True,
        )
        verdicts = []
        for result in results:
            if isinstance(result, Exception):
                pytest.fail(f"storm request raised: {result!r}")
            assert result.status in (200, 503), result.status
            verdicts.append(result.status)
        assert len(verdicts) == 12
        # the server stayed up: after the storm it serves fully again
        await asyncio.sleep(0.4)
        response = await client.request("GET", "/level")
        assert response.status == 200 and response.json()["level"] == 0


def rust_serve_fixture(app: darter.App) -> int:
    port = _free_port()
    threading.Thread(target=app._run_rust, args=("127.0.0.1", port), daemon=True).start()
    return port


@pytest.fixture
async def rust_serve():
    def make(app: darter.App) -> int:
        return rust_serve_fixture(app)

    yield make


async def test_python_engine_shedding_tiers():
    app = _shedding_app()
    app.shedder = Shedder(soft_limit=2, hard_limit=3, queue_ttl=1.0)
    async with TestClient(app) as client:
        response = await client.request("GET", "/level")
        assert response.json()["level"] == 0

        held = [await _open_idle(client.port)]
        await asyncio.sleep(0.1)
        response = await client.request("GET", "/level")
        assert response.status == 200
        assert response.json()["level"] == 1
        assert response.json()["app_level"] == 1

        held.append(await _open_idle(client.port))
        held.append(await _open_idle(client.port))
        await asyncio.sleep(0.2)
        response = await client.request("GET", "/level")
        assert response.status == 503

        for _, writer in held:
            writer.close()
        await asyncio.sleep(0.2)
        response = await client.request("GET", "/level")
        assert response.status == 200 and response.json()["level"] == 0


async def test_python_engine_connection_storm():
    app = _shedding_app()
    app.shedder = Shedder(soft_limit=1, hard_limit=3, queue_ttl=0.2)
    async with TestClient(app) as client:
        results = await asyncio.gather(
            *[client.request("GET", "/level") for _ in range(12)],
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, Exception):
                pytest.fail(f"storm request raised: {result!r}")
            assert result.status in (200, 503)
        await asyncio.sleep(0.3)
        response = await client.request("GET", "/level")
        assert response.status == 200 and response.json()["level"] == 0
