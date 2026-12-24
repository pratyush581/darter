"""Lifespan + on_startup/on_shutdown order, error paths, shutdown_delay.

Order (Starlette/FastAPI-familiar): lifespan enter -> startup hooks ->
serve -> drain -> shutdown hooks -> lifespan exit -> app DI teardown.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time

import pytest

import darter
from darter.testing import TestClient
from tests.conftest import TestClient as AsyncTestClient


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_lifespan_order_and_state() -> None:
    events: list[str] = []

    @contextlib.asynccontextmanager
    async def lifespan(app):
        events.append("lifespan-enter")
        yield {"greeting": "hello"}
        events.append("lifespan-exit")

    app = darter.App(docs=False, lifespan=lifespan)

    @app.on_startup
    def sync_startup() -> None:
        events.append("startup-sync")

    @app.on_start  # legacy alias, same list, registration order
    async def async_startup() -> None:
        events.append("startup-async")

    @app.on_shutdown
    async def shutdown_hook() -> None:
        events.append("shutdown-hook")

    class Svc:
        pass

    def make_svc():
        yield Svc()
        events.append("di-teardown")

    app.provide(Svc, make_svc, scope="app")

    @app.get("/")
    async def index(svc: Svc):
        return {"greeting": app.state["greeting"],
                "events": list(events)}

    with TestClient(app) as client:
        resp = client.get("/")
        assert resp.status_code == 200
        assert resp.json()["greeting"] == "hello"
        assert resp.json()["events"] == [
            "lifespan-enter", "startup-sync", "startup-async"]
    assert events == [
        "lifespan-enter", "startup-sync", "startup-async",
        "shutdown-hook", "lifespan-exit", "di-teardown"]


async def test_startup_hook_failure_exits_lifespan_no_bind() -> None:
    events: list[str] = []

    @contextlib.asynccontextmanager
    async def lifespan(app):
        events.append("enter")
        try:
            yield
        except RuntimeError:
            events.append("exit-with-error")
            raise

    app = darter.App(docs=False, lifespan=lifespan)

    @app.on_startup
    def boom() -> None:
        raise RuntimeError("startup failed")

    @app.on_startup
    def never() -> None:  # pragma: no cover - must not run
        events.append("never")

    port = _free_port()
    with pytest.raises(RuntimeError, match="startup failed"):
        await app.serve("127.0.0.1", port)
    assert events == ["enter", "exit-with-error"]
    # Nothing bound: the port is immediately reusable.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))


async def test_lifespan_enter_failure_runs_no_hooks() -> None:
    events: list[str] = []

    @contextlib.asynccontextmanager
    async def lifespan(app):
        raise RuntimeError("enter failed")
        yield  # pragma: no cover

    app = darter.App(docs=False, lifespan=lifespan)

    @app.on_startup
    def hook() -> None:  # pragma: no cover - must not run
        events.append("hook")

    with pytest.raises(RuntimeError, match="enter failed"):
        await app.serve("127.0.0.1", 0)
    assert events == []


async def test_shutdown_errors_do_not_block_teardown() -> None:
    events: list[str] = []

    @contextlib.asynccontextmanager
    async def lifespan(app):
        yield
        events.append("lifespan-exit")
        raise RuntimeError("exit failed")

    app = darter.App(docs=False, lifespan=lifespan)

    @app.on_shutdown
    def bad_hook() -> None:
        events.append("bad-hook")
        raise RuntimeError("hook failed")

    @app.on_shutdown
    def good_hook() -> None:
        events.append("good-hook")

    class Svc:
        pass

    def make_svc():
        yield Svc()
        events.append("di-teardown")

    app.provide(Svc, make_svc, scope="app")

    @app.get("/")
    async def index(svc: Svc):
        return {"ok": True}

    async with AsyncTestClient(app) as client:
        assert (await client.request("GET", "/")).status == 200
    # conftest exit already shut down (timeout=0); errors were logged,
    # every stage still ran.
    assert events == ["bad-hook", "good-hook", "lifespan-exit",
                      "di-teardown"]


async def test_shutdown_delay_readiness_flips_first_still_serving() -> None:
    app = darter.App(docs=False, shutdown_delay=0.8, shutdown_timeout=5)
    app.add_readiness_check("db", lambda: True)

    @app.get("/")
    async def index():
        return {"ok": True}

    async with AsyncTestClient(app) as client:
        assert (await client.request("GET", "/readyz")).status == 200
        started = time.monotonic()
        shutdown_task = asyncio.ensure_future(app.shutdown())
        await asyncio.sleep(0.15)
        # Readiness already 503, but the app still serves during the
        # deregistration delay.
        assert (await client.request("GET", "/readyz")).status == 503
        assert (await client.request("GET", "/")).status == 200
        await asyncio.wait_for(shutdown_task, timeout=10)
        assert time.monotonic() - started >= 0.8


def _sigterm_drain(tmp_path, engine: str) -> None:
    """SIGTERM: readiness flips, delay serves, in-flight drains, hooks
    and lifespan run in order, process exits well inside a 30s
    ECS stopTimeout (delay 1s + drain budget 5s here)."""
    marker = tmp_path / f"marker-{engine}.txt"
    port = _free_port()
    force_python = (
        "import darter.app as _a; _a.rust_core = None\n"
        if engine == "python" else "")
    script = tmp_path / f"app_{engine}.py"
    script.write_text(f"""
import contextlib
{force_python}import darter

def mark(text):
    with open({str(marker)!r}, "a") as fh:
        fh.write(text + "\\n")

@contextlib.asynccontextmanager
async def lifespan(app):
    mark("lifespan-enter")
    yield
    mark("lifespan-exit")

app = darter.App(docs=False, lifespan=lifespan,
                 shutdown_delay=1.0, shutdown_timeout=5)
app.health_route()
app.add_readiness_check("db", lambda: True)

@app.on_startup
def startup():
    mark("startup")

@app.on_shutdown
def shutdown():
    mark("shutdown-hook")

@app.get("/slow")
async def slow():
    import asyncio
    await asyncio.sleep(0.6)
    return {{"done": True}}

app.run("127.0.0.1", {port})
""")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.getcwd()
    proc = subprocess.Popen(
        [sys.executable, str(script)], env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def get(path: str) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    try:
        deadline = time.time() + 20
        while True:
            try:
                if get("/healthz")[0] == 200:
                    break
            except OSError:
                pass
            if time.time() > deadline:
                raise AssertionError(f"server did not start: {proc.poll()}")
            time.sleep(0.1)
        assert get("/readyz")[0] == 200

        result: dict = {}

        def slow_request() -> None:
            status, body = get("/slow")
            result["status"] = status
            result["body"] = json.loads(body)

        thread = threading.Thread(target=slow_request)
        thread.start()
        time.sleep(0.2)  # in flight
        signalled = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        time.sleep(0.3)  # inside shutdown_delay
        assert get("/readyz")[0] == 503   # readiness flipped first
        assert get("/healthz")[0] == 200  # liveness still ok
        thread.join(timeout=15)
        assert result == {"status": 200, "body": {"done": True}}
        out, _ = proc.communicate(timeout=20)
        elapsed = time.monotonic() - signalled
        assert proc.returncode == 0, out
        # delay (1s) + drain of a 0.6s request, far inside 30s.
        assert 1.0 <= elapsed < 10, elapsed
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=10)
    assert marker.read_text().splitlines() == [
        "lifespan-enter", "startup", "shutdown-hook", "lifespan-exit"]


def test_sigterm_drain_python_engine(tmp_path) -> None:
    _sigterm_drain(tmp_path, "python")


@pytest.mark.skipif(not darter.App(docs=False).has_rust_core(),
                    reason="rust wheel not built")
def test_sigterm_drain_rust_engine(tmp_path) -> None:
    _sigterm_drain(tmp_path, "rust")
