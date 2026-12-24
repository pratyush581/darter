"""Phase 4: p99 tail work — sync-drive widening, socket options,
request-id cost, opt-in GC tuning."""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import json

import pytest

import darter
from darter.app import _is_sync_drive, _resume_dispatch
from darter.http import Request
from darter.logs import current_context


class FakePyRequest:
    """Stand-in for the Rust bridge request object."""

    def __init__(self, route_id: int, method: str = "POST", path: str = "/echo",
                 body: bytes = b'{"n": 42}', params: dict | None = None,
                 query: dict | None = None,
                 headers: list | None = None) -> None:
        self.route_id = route_id
        self.method = method
        self.path = path
        self.raw_query = ""
        self.body = body
        self.params = params or {}
        self.query = query or {}
        self.headers = headers or [("content-type", "application/json")]


def _body_of(response) -> bytes:
    body = response.body
    return bytes(body) if body else b""


# -- sync-drive eligibility ---------------------------------------------------

def _eligible(app: darter.App) -> bool:
    route = app.router.routes[-1]
    return route.sync_drive


def test_sync_drive_await_request_json_text_form() -> None:
    app = darter.App(docs=False)

    @app.post("/echo")
    async def echo(request):
        return {"got": await request.json()}

    @app.post("/text")
    async def text(request: Request):
        return {"got": await request.text("utf-8")}

    @app.post("/form")
    async def form(req: Request):
        return {"got": await req.form()}

    assert [r.sync_drive for r in app.router.routes] == [True, True, True]
    assert not any(r.fast_sync for r in app.router.routes)


def test_sync_drive_rejects_other_awaits() -> None:
    app = darter.App(docs=False)

    @app.get("/sleep")
    async def sleepy(request):
        await asyncio.sleep(0)
        return {}

    async def helper():
        return 1

    @app.get("/helper")
    async def via_helper(request):
        return {"v": await helper()}

    @app.get("/var")
    async def via_var(request):
        coro = request.json()
        return {"got": await coro}

    @app.get("/mixed")
    async def mixed(request):
        data = await request.json()
        await asyncio.sleep(0)
        return data

    @app.get("/not-request")
    async def not_request(other):
        return {"got": await other.json()}

    assert not any(r.sync_drive for r in app.router.routes)


def test_sync_drive_rejects_async_iteration_and_di() -> None:
    app = darter.App(docs=False)

    @app.get("/aiter")
    async def aiter(request):
        out = [chunk async for chunk in request.body_stream()]
        return {"n": len(out)}

    class Db:
        pass

    @app.get("/di")
    async def di(request, db: Db = darter.DI(Db)):  # noqa: B008
        return {"got": await request.json()}

    assert not any(r.sync_drive for r in app.router.routes)


def test_sync_drive_entry_returns_response_without_loop() -> None:
    app = darter.App(docs=False)

    @app.post("/echo")
    async def echo(request):
        return {"got": await request.json()}

    result = app._rust_entry_sync(FakePyRequest(0))
    assert not inspect.iscoroutine(result)
    assert result.status == 200
    assert json.loads(_body_of(result)) == {"got": {"n": 42}}


def test_sync_drive_entry_error_mapping() -> None:
    app = darter.App(docs=False)

    @app.post("/echo")
    async def echo(request):
        await request.json()
        raise darter.HTTPError("nope", status=418)

    result = app._rust_entry_sync(FakePyRequest(0))
    assert result.status == 418


def test_sync_drive_skipped_with_middleware_or_access_log() -> None:
    app = darter.App(docs=False)

    @app.middleware
    async def mw(request, next_call):
        return await next_call()

    @app.post("/echo")
    async def echo(request):
        return {"got": await request.json()}

    result = app._rust_entry_sync(FakePyRequest(0))
    assert inspect.iscoroutine(result)
    result.close()

    app2 = darter.App(docs=False, access_log=True)

    @app2.post("/echo")
    async def echo2(request):
        return {"got": await request.json()}

    result2 = app2._rust_entry_sync(FakePyRequest(0))
    assert inspect.iscoroutine(result2)
    result2.close()


def test_sync_drive_skipped_when_provider_registered_later() -> None:
    app = darter.App(docs=False)

    class Db:
        pass

    @app.post("/echo")
    async def echo(request, db: Db = None):  # type: ignore[assignment]
        return {"got": await request.json()}

    assert _eligible(app)
    app.provide(Db, lambda: Db())
    result = app._rust_entry_sync(FakePyRequest(0))
    assert inspect.iscoroutine(result)
    result.close()


# -- resume wrapper (Task stepping emulation) ----------------------------------

async def test_resume_suspending_sync_drive_handler(monkeypatch) -> None:
    """If the allowlisted call suspends anyway (here: a patched text()
    that really sleeps), dispatch resumes on the loop and the request
    log context bound in the first segment is still visible."""
    app = darter.App(docs=False)
    seen: dict = {}

    @app.post("/echo")
    async def echo(request):
        data = await request.json()
        seen.update(current_context())
        return {"got": data}

    async def slow_json(self):  # noqa: ANN001 - monkeypatch stand-in
        await asyncio.sleep(0.01)
        return {"n": 42}

    monkeypatch.setattr(Request, "json", slow_json)
    result = app._rust_entry_sync(FakePyRequest(0))
    assert inspect.iscoroutine(result)  # suspended -> resume coroutine
    response = await result
    assert response.status == 200
    assert json.loads(_body_of(response)) == {"got": {"n": 42}}
    assert seen["method"] == "POST"
    assert seen["path"] == "/echo"
    assert seen["request_id"]


async def test_resume_future_result_and_exception() -> None:
    loop = asyncio.get_running_loop()
    ok: asyncio.Future = loop.create_future()
    bad: asyncio.Future = loop.create_future()

    async def handler():
        first = await ok
        try:
            await bad
        except ValueError:
            return first + 1
        return -1  # pragma: no cover

    coro = handler()
    yielded = coro.send(None)
    assert yielded is ok
    resume = asyncio.ensure_future(
        _resume_dispatch(coro, yielded, contextvars.copy_context()))
    ok.set_result(41)
    await asyncio.sleep(0)
    bad.set_exception(ValueError("boom"))
    assert await resume == 42


async def test_resume_sleep0_and_bad_yield() -> None:
    async def sleepy():
        await asyncio.sleep(0)
        return "done"

    coro = sleepy()
    yielded = coro.send(None)
    assert yielded is None
    assert await _resume_dispatch(
        coro, yielded, contextvars.copy_context()) == "done"

    def bad():
        yield 123

    gen = bad()
    yielded = next(gen)
    with pytest.raises(RuntimeError, match="bad yield"):
        await _resume_dispatch(gen, yielded, contextvars.copy_context())


def test_is_sync_drive_no_code_object() -> None:
    assert _is_sync_drive(len, ()) is False


def test_request_ids_unique_12_hex() -> None:
    from darter.app import _next_request_id

    ids = {_next_request_id() for _ in range(10_000)}
    assert len(ids) == 10_000
    assert all(len(i) == 12 and int(i, 16) >= 0 for i in ids)


async def test_python_engine_sets_tcp_nodelay() -> None:
    """Accepted sockets get TCP_NODELAY (Rust engine already did);
    check via a handler that inspects... the server-side socket is not
    handler-visible, so connect raw and ask the OS about our end is
    not it either — instead capture the writer the server accepts."""
    import socket as socket_mod

    from darter.http import HTTPServer

    app = darter.App(docs=False)

    @app.get("/")
    async def hello():
        return {"hello": "world"}

    server = HTTPServer(app)
    accepted: list = []
    original = server._handle_connection

    async def spy(reader, writer):  # noqa: ANN001, ANN202
        task = asyncio.ensure_future(original(reader, writer))
        await asyncio.sleep(0)  # let _handle_connection set the option
        sock = writer.get_extra_info("socket")
        accepted.append(sock.getsockopt(
            socket_mod.IPPROTO_TCP, socket_mod.TCP_NODELAY))
        await task

    server._handle_connection = spy  # type: ignore[method-assign]
    await app._run_startup()
    srv = await server.start("127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET / HTTP/1.1\r\nhost: x\r\nconnection: close\r\n\r\n")
        await writer.drain()
        data = await asyncio.wait_for(reader.read(-1), timeout=5)
        assert b'"hello"' in data
        writer.close()
        assert accepted == [1]
    finally:
        server.close_connections()
        srv.close()
        await srv.wait_closed()


def test_gc_tuning_opt_in_env_subprocess() -> None:
    """DARTER_GC is opt-in and applied once; default leaves GC alone.
    Subprocess so freeze/off cannot leak into the test process."""
    import os
    import subprocess
    import sys

    code = (
        "import gc, darter\n"
        "from darter.app import _apply_gc_tuning\n"
        "print(_apply_gc_tuning())\n"
        "print(_apply_gc_tuning())\n"  # once per process
        "print(gc.isenabled(), gc.get_threshold(), gc.get_freeze_count() > 0)\n"
    )
    env = dict(os.environ, DARTER_GC="freeze,tune,bogus")
    result = subprocess.run([sys.executable, "-c", code], env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    assert lines[0] == "['freeze', 'tune']", lines
    assert lines[1] == "[]", lines
    assert lines[2] == "True (100000, 50, 50) True", lines

    env = dict(os.environ, DARTER_GC="off")
    result = subprocess.run([sys.executable, "-c", code], env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[2].startswith("False")

    env = {k: v for k, v in os.environ.items() if k != "DARTER_GC"}
    result = subprocess.run([sys.executable, "-c", code], env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    # Default GC threshold is version-dependent (700,10,10 pre-3.13;
    # 2000,10,10 on 3.13+): assert untouched, not a hard-coded value.
    assert lines[0] == "[]" and lines[2].startswith("True (") \
        and not lines[2].startswith("True (100000,")


from dataclasses import dataclass as _dataclass


@_dataclass
class _CreateUser:
    name: str
    age: int


@_dataclass
class _UserOut:
    id: int
    name: str


def test_typed_payload_and_response_classes():
    from darter.testing import TestClient

    CreateUser, UserOut = _CreateUser, _UserOut

    app = darter.App()

    @app.post("/users")
    async def create(payload: _CreateUser) -> _UserOut:
        return _UserOut(id=1, name=payload.name)

    with TestClient(app) as client:
        r = client.post("/users", json={"name": "Ada", "age": 36})
        assert r.status_code == 200
        assert r.json() == {"id": 1, "name": "Ada"}
        assert client.post("/users", json={"name": "Ada"}).status_code == 422
