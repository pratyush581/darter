"""The App: decorators, middleware, DI dispatch, error mapping, logging,
background jobs, and running on the Rust core (when the wheel is built) or
the pure-Python engine (when it is not).
"""

from __future__ import annotations

import asyncio
import inspect
import signal
import time
import uuid
from typing import Any, Callable, Iterable, Optional, Sequence

from .config import apply_env_overrides, load_config, validate
from .di import Depends, Providers, param_is_injected
from .errors import (BadRequest, ErrorHandlerRegistry, HTTPError, MethodNotAllowed,
                     NotFound, PayloadTooLarge, UnsupportedMediaType)
from .logs import Logger, level_from_env
from .router import Router, Route, convert_param
from .runtime import Scheduler, Shedder
from .sessions import SessionStore
from .http import DEFAULT_MAX_BODY, HTTPServer, Request, Response

try:  # the Rust core, when the maturin wheel is installed
    from . import _core as rust_core  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    rust_core = None

__all__ = ["App", "Depends", "DI"]


def DI(type_: type, *, lazy: bool = False) -> Depends:
    """Explicit injection marker: `db: Database = DI(Database)`."""
    return Depends(type_, lazy=lazy)


class App:
    def __init__(
        self,
        config: str | dict | None = None,
        config_schema: Any = None,
        *,
        max_body: int = DEFAULT_MAX_BODY,
        log_level: str | None = None,
        io_uring: bool = False,
    ) -> None:
        # Request the io_uring accept path when the wheel was built with the
        # feature; falls back to epoll at runtime otherwise.
        self.io_uring = bool(io_uring)
        self.router = Router()
        self.providers = Providers()
        self.error_handlers = ErrorHandlerRegistry()
        self.logger = Logger("darter", level=level_from_env(log_level or "info"))
        self.shedder = Shedder()
        # last observed shedding tier (0 full, 1 degraded, 2 minimal);
        # handlers prefer request.load_level, which is per-request accurate
        self.load_level = 0
        self.sessions = SessionStore()
        self.scheduler = Scheduler(self.logger)
        self.max_body = max_body
        self._middleware: list[Callable[..., Any]] = []
        self._startup: list[Callable[..., Any]] = []
        self._background: list[asyncio.Task[Any]] = []
        self.rooms: Any = None  # bound to the engine at serve time
        self._server: Any = None

        self.config: Any = None
        if config is not None:
            if isinstance(config, str):
                raw = apply_env_overrides(load_config(config))
            elif isinstance(config, dict):
                raw = apply_env_overrides(config)
            else:  # pragma: no cover
                raise TypeError("config must be a path or a dict")
            self.config = validate(raw, config_schema)
            if log_level is None and getattr(self.config, "log_level", None):
                self.logger.set_level(str(getattr(self.config, "log_level")))

    # -- registration ------------------------------------------------------
    def _add(self, path: str, methods: Sequence[str], handler: Callable[..., Any],
             **opts: Any) -> Route:
        if "types" in opts:
            opts["allowed_types"] = opts.pop("types")
        if opts.get("max_size") is not None:
            from .files import parse_size
            opts["max_size"] = parse_size(opts["max_size"])
        route: Route | None = None
        for method in methods:
            route = self.router.add(path, method, handler, **opts)
        assert route is not None
        return route

    def route(self, path: str, methods: Sequence[str] = ("GET",), **opts: Any) -> Callable[..., Any]:
        def decorator(handler: Callable[..., Any]) -> Callable[..., Any]:
            self._add(path, methods, handler, **opts)
            return handler
        return decorator

    def get(self, path: str, **opts: Any) -> Callable[..., Any]:
        return self.route(path, ("GET",), **opts)

    def post(self, path: str, **opts: Any) -> Callable[..., Any]:
        return self.route(path, ("POST",), **opts)

    def put(self, path: str, **opts: Any) -> Callable[..., Any]:
        return self.route(path, ("PUT",), **opts)

    def patch(self, path: str, **opts: Any) -> Callable[..., Any]:
        return self.route(path, ("PATCH",), **opts)

    def delete(self, path: str, **opts: Any) -> Callable[..., Any]:
        return self.route(path, ("DELETE",), **opts)

    def head(self, path: str, **opts: Any) -> Callable[..., Any]:
        return self.route(path, ("HEAD",), **opts)

    def options(self, path: str, **opts: Any) -> Callable[..., Any]:
        return self.route(path, ("OPTIONS",), **opts)

    def websocket(self, path: str, **opts: Any) -> Callable[..., Any]:
        def decorator(handler: Callable[..., Any]) -> Callable[..., Any]:
            self.router.add(path, "GET", handler, websocket=True, **opts)
            return handler
        return decorator

    def middleware(self, handler: Callable[..., Any]) -> Callable[..., Any]:
        self._middleware.append(handler)
        return handler

    def error(self, exc_type: type[Exception]) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorator(handler: Callable[..., Any]) -> Callable[..., Any]:
            self.error_handlers.register(exc_type, handler)
            return handler
        return decorator

    def provide(self, type_: type, factory: Callable[..., Any], scope: str = "app") -> None:
        self.providers.register(type_, factory, scope)

    def override(self, type_: type, factory: Callable[..., Any]) -> None:
        self.providers.override(type_, factory)

    def on_start(self, handler: Callable[..., Any]) -> Callable[..., Any]:
        self._startup.append(handler)
        return handler

    def schedule(self, seconds: float) -> Callable[..., Any]:
        def decorator(job: Callable[..., Any]) -> Callable[..., Any]:
            self.scheduler.every(seconds, job)
            return job
        return decorator

    def spawn(self, coro: Any) -> Any:
        """Fire-and-forget background task with error logging."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            task = loop.create_task(self._guard(coro))
            self._background.append(task)
            return task
        # Rust engine: no Python asyncio loop is running; use the
        # background loop thread.
        return asyncio.run_coroutine_threadsafe(self._guard(coro), _bg_loop())

    async def _guard(self, coro: Any) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.logger.error("background_task_failed",
                              error=f"{type(exc).__name__}: {exc}")

    # -- dispatch ----------------------------------------------------------
    async def dispatch(self, request: Request, route: Route,
                       reader: Any = None, writer: Any = None) -> Optional[Response]:
        request.app = self
        if route.websocket:
            return await self._dispatch_ws(request, route, reader, writer)
        return await self._dispatch_http(request, route)

    def translate_error(self, exc: Exception) -> Response:
        """Sync error mapping (used directly by the HTTP server for 404/405)."""
        handler = self.error_handlers.handler_for(exc)
        if handler is not None:
            result = handler(exc)
            if isinstance(result, Response):
                return result
        if isinstance(exc, HTTPError):
            from .errors import default_error_handler
            return default_error_handler(exc)
        raise exc

    async def _error_to_response(self, exc: Exception) -> Response:
        handler = self.error_handlers.handler_for(exc)
        if handler is not None:
            result = handler(exc)
            if inspect.isawaitable(result):
                result = await result
            if isinstance(result, Response):
                return result
        if isinstance(exc, HTTPError):
            from .errors import default_error_handler
            return default_error_handler(exc)
        raise exc

    async def _dispatch_http(self, request: Request, route: Route) -> Response:
        started = time.monotonic()
        # tier observed by this request; handlers degrade on request.load_level
        self.load_level = int(getattr(request, "load_level", 0) or 0)
        request_id = uuid.uuid4().hex[:12]
        bound = self.logger.bind(request_id=request_id, method=request.method,
                                 path=request.path, load_level=self.load_level)
        try:
            self._check_upload(request, route)
            kwargs = await self._build_kwargs(request, route)
            call_next = _make_chain(request, route.handler, kwargs, self._middleware)
            response = await call_next()
            if not isinstance(response, Response):
                response = self._coerce_response(response)
        except HTTPError as exc:
            response = await self._error_to_response(exc)
        except Exception as exc:
            bound.error("unhandled_error", error=f"{type(exc).__name__}: {exc}")
            if getattr(self.config, "debug", False) or getattr(self, "debug", False):
                raise
            response = Response.json({"error": "Internal Server Error"}, status=500)
        duration_ms = round((time.monotonic() - started) * 1000, 2)
        bound.info("request", status=response.status, duration_ms=duration_ms)
        return response

    def _check_upload(self, request: Request, route: Route) -> None:
        streaming = request._body_reader is not None
        if not streaming and route.max_size is not None and len(request.body) > route.max_size:
            raise PayloadTooLarge(f"upload exceeds {route.max_size} bytes")
        if route.max_size is None and not route.allowed_types:
            return

        parser: Any = None
        if route.allowed_types:
            content_type = request.content_type or ""
            if not content_type.lower().startswith("multipart/form-data"):
                raise UnsupportedMediaType("expected multipart/form-data")
            from email.message import Message
            from .files import MultipartParser, UploadGuard

            header = Message()
            header["content-type"] = content_type
            boundary = header.get_param("boundary")
            if not boundary:
                raise BadRequest("missing multipart boundary")
            guard = UploadGuard(None, route.allowed_types)

            def check_part(name: str, filename: Optional[str], part_type: Optional[str]) -> None:
                if filename is not None:
                    guard.check_part_start(name, filename, part_type)

            parser = MultipartParser(str(boundary), check_part, lambda _data: None, lambda: None)

        if streaming:
            total = 0

            def validate_chunk(chunk: bytes) -> None:
                nonlocal total
                total += len(chunk)
                if route.max_size is not None and total > route.max_size:
                    raise PayloadTooLarge(f"upload exceeds {route.max_size} bytes")
                if parser is not None:
                    parser.feed(chunk)

            request.state["_upload_check"] = validate_chunk
            request.state["_upload_finish"] = parser.finish if parser is not None else None
        elif parser is not None:
            parser.feed(request.body)
            parser.finish()

    async def _build_kwargs(self, request: Request, route: Route) -> dict[str, Any]:
        signature = inspect.signature(route.handler)
        cache: dict[type, Any] = {}
        kwargs: dict[str, Any] = {}
        for name, param in signature.parameters.items():
            annotation = param.annotation
            if name in (request.path_params or {}):
                kwargs[name] = convert_param(request.path_params[name], annotation)
                continue
            if annotation is Request or (name == "request" and annotation is
                                         inspect.Parameter.empty):
                kwargs[name] = request
                continue
            injected, marker = param_is_injected(param, annotation)
            if injected:
                type_ = marker.type_ if marker else annotation
                if marker and marker.lazy:
                    kwargs[name] = self.providers.lazy(type_, cache)
                else:
                    kwargs[name] = await self.providers.resolve(type_, cache)
                continue
            if inspect.isclass(annotation) and self.providers.knows(annotation):
                kwargs[name] = await self.providers.resolve(annotation, cache)
                continue
            if name in request.query:
                target_type = annotation
                if target_type is inspect.Parameter.empty:
                    target_type = type(param.default) if param.default is not inspect.Parameter.empty else str
                kwargs[name] = convert_param(request.query[name], target_type)
                continue
            if param.default is not inspect.Parameter.empty:
                continue
            raise BadRequest(f"missing parameter: {name}")
        return kwargs

    def _coerce_response(self, value: Any) -> Response:
        if value is None:
            return Response.empty(204)
        if isinstance(value, Response):
            return value
        if isinstance(value, tuple) and len(value) == 2:
            status, payload = value
            response = self._coerce_response(payload)
            response.status = status
            return response
        if isinstance(value, (dict, list)):
            return Response.json(value)
        if isinstance(value, str):
            return Response.text(value)
        if isinstance(value, (bytes, bytearray)):
            return Response(bytes(value), content_type="application/octet-stream")
        if inspect.isasyncgen(value) or hasattr(value, "__aiter__"):
            return Response.stream(value, content_type="text/event-stream")
        return Response.text(str(value))

    # -- websocket (python engine) ------------------------------------------
    async def _dispatch_ws(self, request: Request, route: Route,
                           reader: Any, writer: Any) -> None:
        from .websocket import WebSocket
        ws = WebSocket(reader, writer, request)
        try:
            await ws.accept()
        except (ValueError, ConnectionError):
            return None
        facade = WsFacade(ws, self)
        try:
            await route.handler(request, facade)
        finally:
            if facade._rooms:
                for room in list(facade._rooms):
                    assert self.rooms is not None
                    self.rooms.leave(room, ws)
            if ws.state == "open":
                try:
                    await ws.close()
                except Exception:  # noqa: S110
                    pass
        return None

    # -- SSE ----------------------------------------------------------------
    def sse(self, path: str, **opts: Any) -> Callable[..., Any]:
        """Decorator for SSE handlers: handler(request) -> async event source."""
        def decorator(handler: Callable[..., Any]) -> Callable[..., Any]:
            route: Route | None = None

            async def endpoint(request: Request) -> Response:
                assert route is not None
                kwargs = await self._build_kwargs(request, route)
                source = handler(**kwargs)
                if inspect.isawaitable(source):
                    source = await source
                if callable(source):
                    source = source()
                from .sse import sse_response
                return sse_response(request, source, retry=opts.get("retry"),
                                    keepalive=opts.get("keepalive"))

            route = self.router.add(path, "GET", endpoint, **{k: v for k, v in opts.items()
                                                                if k in ("stream_body",)})
            return handler
        return decorator

    # -- running ------------------------------------------------------------
    def has_rust_core(self) -> bool:
        return rust_core is not None

    async def serve(self, host: str = "127.0.0.1", port: int = 8000,
                    reuse_port: bool = False) -> Any:
        """Pure-Python engine serve (also used by tests). With `reuse_port`
        (POSIX), the listener binds with SO_REUSEPORT so several worker
        processes can share one port."""
        from .websocket import Rooms
        self.rooms = Rooms()
        self._server = HTTPServer(self)
        await self._run_startup()
        self.scheduler.start()
        server = await self._server.start(host, port, reuse_port=reuse_port)
        self.logger.info("listening", host=host, port=port, engine="python",
                         reuse_port=reuse_port)
        return server

    async def _run_startup(self) -> None:
        for hook in self._startup:
            value = hook()
            if inspect.isawaitable(value):
                await value

    def run(self, host: str = "127.0.0.1", port: int = 8000,
            workers: int = 1) -> None:
        """Runs the app. Uses the Rust core when the wheel is installed;
        otherwise the pure-Python engine.

        With workers > 1, a supervisor forks one worker process per slot;
        every worker binds the same port with SO_REUSEPORT (shared-nothing:
        the kernel load-balances accepts, a worker crash kills only its
        connections), restarts crashed workers, and drains them gracefully
        on SIGTERM / deploys (stop accepting, finish in-flight, hand over).
        """
        if workers > 1:
            from .workers import Supervisor
            Supervisor(self, host, port, workers).run_forever()
            return
        self.run_single(host, port)

    def run_single(self, host: str = "127.0.0.1", port: int = 8000,
                   engine: Optional[str] = None) -> None:
        """One worker process body: binds SO_REUSEPORT, serves, and drains
        in-flight connections on SIGTERM before exiting."""
        engine = engine or ("rust" if rust_core is not None else "python")
        if engine == "rust":
            self._run_rust(host, port, reuse_port=True)
            return
        asyncio.run(self._serve_python_drainable(host, port))

    async def _serve_python_drainable(self, host: str, port: int) -> None:
        await self.serve(host, port, reuse_port=True)
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()

        def on_term(signum: int, frame: Any) -> None:
            loop.call_soon_threadsafe(stop.set)

        signal.signal(signal.SIGTERM, on_term)
        await stop.wait()
        await self.drain()

    async def drain(self, grace: float = 10.0) -> None:
        """Stops accepting and waits (bounded by `grace`) for in-flight
        connections to finish — the zero-downtime handover step."""
        if self._server is None:  # pragma: no cover
            return
        self.logger.info("draining", grace=grace)
        self._server.close()
        deadline = time.monotonic() + grace
        while self._server.in_flight > 0 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        self.logger.info("drained", in_flight=self._server.in_flight)

    def _run_rust(self, host: str = "127.0.0.1", port: int = 8000,
                  reuse_port: bool = False) -> None:
        assert rust_core is not None
        core_server = rust_core.CoreServer()
        core_server.set_http_entry(self._rust_entry)
        core_server.set_ws_entry(self._rust_ws_entry)
        for route in self.router.routes:
            if route.websocket:
                core_server.add_ws_route(route.path)
            else:
                core_server.add_route(route.method, route.path,
                                      stream_body=bool(getattr(route, "stream_body", False)))
        self._run_startup_sync()
        core_server.configure(
            max_body=self.max_body,
            max_connections=self.shedder.hard_limit,
            idle_timeout=65.0,
            soft_limit=self.shedder.soft_limit,
            queue_ttl=self.shedder.queue_ttl,
        )
        if self.scheduler._jobs:
            # scheduled jobs run on the background thread's loop, since the
            # Rust engine owns the main loop
            self.scheduler.start_on(_bg_loop())
        self.logger.info("listening", host=host, port=port, engine="rust",
                         reuse_port=reuse_port, io_uring=self.io_uring)
        core_server.serve(host, port, reuse_port=reuse_port, drain_grace=10.0,
                          io_uring=self.io_uring)

    def _run_startup_sync(self) -> None:
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():  # pragma: no cover
                return
            loop.run_until_complete(self._run_startup())
        except RuntimeError:
            asyncio.run(self._run_startup())

    # -- rust bridge ---------------------------------------------------------
    async def _rust_entry(self, py_request: Any) -> Any:
        request = Request(
            py_request.method, _target(py_request), "HTTP/1.1",
            _headers_from(py_request),
        )
        request.query = dict(py_request.query)
        request.path_params = dict(py_request.params)
        request.load_level = int(getattr(py_request, "load_level", 0) or 0)
        request.app = self
        if py_request.has_body_stream:
            # streaming route on the Rust core: the body arrives chunk by
            # chunk from the socket pump; nothing was buffered
            request._body_reader = py_request.body_stream()
        else:
            request.body = bytes(py_request.body)
        route, params, allowed = self.router.resolve(request.method, request.path)
        if route is None:
            if request.method == "OPTIONS" and allowed:
                return _rust_response(Response.empty(200, {"allow": ", ".join(allowed)}))
            exc = (MethodNotAllowed(headers={"allow": ", ".join(allowed)}) if allowed
                   else NotFound())
            return _rust_response(self.translate_error(exc))
        request.path_params = params or {}
        response = await self._dispatch_http(request, route)
        return _rust_response(response)

    async def _rust_ws_entry(self, py_request: Any, py_ws: Any) -> None:
        request = Request(
            py_request.method, _target(py_request), "HTTP/1.1",
            _headers_from(py_request),
        )
        request.query = dict(py_request.query)
        request.path_params = dict(py_request.params)
        request.app = self
        route, _params, _allowed = self.router.resolve(request.method, request.path)
        if route is None or not route.websocket:
            try:
                await py_ws.close(1000, "no such websocket route")
            except Exception:  # noqa: S110
                pass
            return
        facade = WsFacade(py_ws, self, rust=True)
        try:
            await route.handler(request, facade)
        except Exception as exc:
            self.logger.error("ws_handler_failed",
                              error=f"{type(exc).__name__}: {exc}")
        finally:
            if facade._rooms and rust_core is not None:
                pass  # rust rooms are app-level; facade handles them
            try:
                await py_ws.close(1000, "")
            except Exception:  # noqa: S110
                pass

    def broadcast(self, room: str, message: str | bytes, *, skip_slow: bool = False) -> Any:
        """Broadcast to a room (works on both engines)."""
        if rust_core is not None:
            # rust engine rooms: send directly to member facades
            members = _RUST_ROOMS.get(room, ())
            return _broadcast_rust(members, message, skip_slow)
        assert self.rooms is not None
        return self.rooms.broadcast(room, message, skip_slow=skip_slow)


def _target(py_request: Any) -> str:
    path = py_request.path
    raw_query = py_request.raw_query
    return f"{path}?{raw_query}" if raw_query else path


def _headers_from(py_request: Any) -> Any:
    from .http import Headers
    return Headers([(k, v) for k, v in py_request.headers])


def _rust_response(response: Response) -> Any:
    if rust_core is None:  # pragma: no cover
        return response
    stream = None
    body = None
    if response.stream is not None:
        stream = response.stream
    elif response.body is not None:
        body = bytes(response.body)
    headers = list(response.headers) + [("set-cookie", c) for c in response._set_cookies]
    return rust_core.PyResponse(response.status, headers, body, stream)


class WsFacade:
    """The websocket object handlers see. Same API on both engines."""

    def __init__(self, impl: Any, app: App, *, rust: bool = False) -> None:
        self._impl = impl
        self._rust = rust
        self._app = app
        self._rooms: set[str] = set()

    async def accept(self, *args: Any, **kwargs: Any) -> "WsFacade":
        if hasattr(self._impl, "accept") and getattr(self._impl, "state", None) == "connecting":
            await self._impl.accept(*args, **kwargs)
        return self

    async def send(self, data: str | bytes) -> None:
        if self._rust:
            if isinstance(data, str):
                await self._impl.send_text(data)
            else:
                await self._impl.send_binary(list(data))
        else:
            await self._impl.send(data)

    async def send_json(self, value: Any) -> None:
        import json
        await self.send(json.dumps(value))

    async def receive(self) -> tuple[Any, ...]:
        message = await self._impl.receive()
        if self._rust:
            return _rust_message(message)
        return message

    def pause(self) -> None:
        self._impl.pause()

    def unpause(self) -> None:
        self._impl.unpause()

    continue_flow = unpause

    async def close(self, code: int = 1000, reason: str = "") -> None:
        await self._impl.close(code, reason)

    def join(self, room: str) -> None:
        self._rooms.add(room)
        if self._rust:
            _RUST_ROOMS.setdefault(room, set()).add(self)
        else:
            assert self._app.rooms is not None
            self._app.rooms.join(room, self._impl)

    def leave(self, room: str) -> None:
        self._rooms.discard(room)
        if self._rust:
            members = _RUST_ROOMS.get(room)
            if members:
                members.discard(self)
        else:
            assert self._app.rooms is not None
            self._app.rooms.leave(room, self._impl)


_RUST_ROOMS: dict[str, set[WsFacade]] = {}


def _rust_message(raw: Any) -> tuple[Any, ...]:
    if isinstance(raw, str):
        return ("text", raw)
    if isinstance(raw, (bytes, bytearray)):
        return ("binary", bytes(raw))
    if isinstance(raw, tuple) and raw:
        kind = str(raw[0])
        if kind == "close" and len(raw) >= 3:
            return ("close", raw[1], raw[2])
        if len(raw) >= 2:
            return (kind, raw[1])
    return ("binary", raw)


_BG_LOOP: Optional[asyncio.AbstractEventLoop] = None
_BG_THREAD: Any = None


def _bg_loop() -> asyncio.AbstractEventLoop:
    """A background asyncio loop on a daemon thread, for jobs when the Rust
    engine owns the main loop."""
    global _BG_LOOP, _BG_THREAD
    if _BG_LOOP is None or _BG_LOOP.is_closed():
        import threading

        def runner() -> None:  # pragma: no cover
            global _BG_LOOP
            loop = asyncio.new_event_loop()
            _BG_LOOP = loop
            asyncio.set_event_loop(loop)
            loop.run_forever()

        _BG_THREAD = threading.Thread(target=runner, daemon=True, name="darter-bg")
        _BG_THREAD.start()
        while _BG_LOOP is None:  # pragma: no cover
            time.sleep(0.01)
    return _BG_LOOP


def _broadcast_rust(members: Iterable[WsFacade], message: str | bytes,
                    skip_slow: bool) -> Any:
    async def run() -> None:
        for member in list(members):
            try:
                if skip_slow:
                    continue
                await member.send(message)
            except Exception:
                pass
    return asyncio.ensure_future(run())


def _make_chain(request: Request, handler: Callable[..., Any],
                kwargs: dict[str, Any],
                middleware: Sequence[Callable[..., Any]]) -> Callable[[], Any]:
    async def terminal() -> Any:
        return await handler(**kwargs)

    chain: Callable[[], Any] = terminal
    for mw in reversed(middleware):
        next_call = chain

        async def apply(mw: Callable[..., Any] = mw, next_call: Callable[[], Any] = next_call) -> Any:
            return await mw(request, next_call)

        chain = apply
    return chain
