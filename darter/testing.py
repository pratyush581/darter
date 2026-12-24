"""Sync TestClient: drive an App over real sockets, no async boilerplate.

    from darter.testing import TestClient

    with TestClient(app) as client:
        resp = client.get("/users/42")
        assert resp.status_code == 200
        assert resp.json() == {"user_id": 42}

Runs the pure-Python engine on an ephemeral port in a background
thread (same engine as app.serve()); requests use http.client.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import threading
from typing import Any

from ._json import dumps as _json_dumps
from ._json import loads as _json_loads

__all__ = ["TestClient", "TestResponse"]


class TestResponse:
    def __init__(self, status: int, headers: dict[str, str],
                 body: bytes) -> None:
        self.status_code = status
        self.status = status
        self.headers = headers
        self.content = body
        self.body = body

    def json(self) -> Any:
        return _json_loads(self.content)

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", "replace")

    def __repr__(self) -> str:  # pragma: no cover
        return f"<TestResponse {self.status_code}>"


class TestClient:
    __test__ = False

    def __init__(self, app: Any) -> None:
        self.app = app
        self.port: int | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._server: Any = None
        self._ready = threading.Event()

    def __enter__(self) -> TestClient:
        def runner() -> None:
            loop = asyncio.new_event_loop()
            self._loop = loop
            asyncio.set_event_loop(loop)

            async def start() -> None:
                self._server = await self.app.serve("127.0.0.1", 0)
                self.port = self._server.sockets[0].getsockname()[1]
                self._ready.set()

            loop.run_until_complete(start())
            loop.run_forever()

        self._thread = threading.Thread(
            target=runner, daemon=True, name="darter-testclient")
        self._thread.start()
        if not self._ready.wait(timeout=10):
            raise RuntimeError("TestClient server did not start")
        return self

    def __exit__(self, *exc: object) -> None:
        if self._loop is None:
            return

        async def shutdown() -> None:
            http_server = getattr(self.app, "_server", None)
            if http_server is not None:
                http_server.close_connections()
            # Hooks + app-scoped DI teardown run here (drain already
            # moot: connections were force-closed above).
            app_shutdown = getattr(self.app, "shutdown", None)
            if app_shutdown is not None:
                await app_shutdown(timeout=0, delay=0)
            else:  # pragma: no cover - foreign app object
                scheduler = getattr(self.app, "scheduler", None)
                if scheduler is not None:
                    await scheduler.stop()
            if self._server is not None:
                self._server.close()
                with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
                    await asyncio.wait_for(self._server.wait_closed(), timeout=5)

        future = asyncio.run_coroutine_threadsafe(shutdown(), self._loop)
        with contextlib.suppress(Exception):
            future.result(timeout=10)
        self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=5)

    def request(self, method: str, path: str, *,
                headers: dict[str, str] | None = None,
                body: bytes | str | None = None,
                json: Any = None, params: dict[str, Any] | None = None,
                timeout: float = 10.0) -> TestResponse:
        if self.port is None:
            raise RuntimeError("use TestClient as a context manager")
        if params:
            from urllib.parse import urlencode

            path = f"{path}?{urlencode(params)}"
        payload: bytes | None
        hdrs = dict(headers or {})
        if json is not None:
            payload = _json_dumps(json)
            hdrs.setdefault("content-type", "application/json")
        elif isinstance(body, str):
            payload = body.encode()
        else:
            payload = body
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.port, timeout=timeout)
        try:
            connection.request(method, path, body=payload, headers=hdrs)
            raw = connection.getresponse()
            data = raw.read()
            return TestResponse(
                raw.status,
                {k.lower(): v for k, v in raw.getheaders()}, data)
        finally:
            connection.close()

    def get(self, path: str, **kwargs: Any) -> TestResponse:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> TestResponse:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs: Any) -> TestResponse:
        return self.request("PUT", path, **kwargs)

    def patch(self, path: str, **kwargs: Any) -> TestResponse:
        return self.request("PATCH", path, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> TestResponse:
        return self.request("DELETE", path, **kwargs)

    def head(self, path: str, **kwargs: Any) -> TestResponse:
        return self.request("HEAD", path, **kwargs)
