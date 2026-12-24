"""The App: decorators, middleware, DI dispatch, error mapping, logging,
background jobs, and running on the Rust core (when the wheel is built) or
the pure-Python engine (when it is not).
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, get_type_hints

from ._json import dumps as _json_dumps
from .config import apply_env_overrides, load_config, validate
from .di import Depends, Providers, param_is_injected
from .errors import (
    BadRequest,
    ErrorHandlerRegistry,
    HTTPError,
    PayloadTooLarge,
    UnsupportedMediaType,
    ValidationError,
)
from .http import DEFAULT_MAX_BODY, HTTPServer, Request, Response
from .logs import Logger, access_log_from_env, level_from_env, normalize_access_log
from .router import Route, Router, convert_param
from .runtime import Scheduler, Shedder
from .sessions import SessionStore

try:  # the Rust core, when the maturin wheel is installed
    from . import _core as rust_core  # type: ignore[attr-defined,import-not-found]
except ImportError:  # pragma: no cover
    rust_core = None  # type: ignore[assignment]

__all__ = ["DI", "App", "Depends"]


def DI(type_: type, *, lazy: bool = False) -> Depends:
    """Explicit injection marker: `db: Database = DI(Database)`."""
    return Depends(type_, lazy=lazy)


@dataclass(frozen=True, slots=True)
class _ParamPlan:
    """One handler parameter, analyzed once at registration.

    Dispatch iterates the cached plan instead of calling
    inspect.signature() / get_type_hints() on every request. Only
    request-dependent decisions (path/query presence, provider lookup)
    are left to dispatch time, so providers registered or overridden
    after the route still take effect.
    """

    name: str
    annotation: Any
    default: Any
    marker: Depends | None
    is_request: bool


_STRING_ANNOTATIONS: dict[str, Any] = {
    "str": str, "int": int, "float": float, "bool": bool,
}


def _resolve_string_annotation(annotation: Any) -> Any:
    """Map a string annotation (future-annotations in user code) to a type
    where that is unambiguous; leave other names as strings for the
    provider-by-name fallback in _build_kwargs."""
    if not isinstance(annotation, str):
        return annotation
    text = annotation.strip().strip("'\"")
    if text == "Request" or text.endswith(".Request"):
        return Request
    return _STRING_ANNOTATIONS.get(text, annotation)


def _is_request_annotation(annotation: Any) -> bool:
    return annotation is Request or (
        inspect.isclass(annotation) and issubclass(annotation, Request))


def _is_body_model(annotation: Any) -> bool:
    """Dataclass / TypedDict / pydantic / msgspec Struct parameter =
    request body, validated before the handler runs."""
    if not isinstance(annotation, type):
        return False
    import dataclasses

    return dataclasses.is_dataclass(annotation) or hasattr(
        annotation, "__total__") or any(
            base.__name__ in ("BaseModel", "Struct")
            for base in annotation.__mro__[1:])


def _validate_body(request: Request, annotation: type) -> Any:
    """Parse + validate the JSON body into the model type; 422 with a
    readable message on failure (never a bare 500 for bad input)."""
    body = request.body
    if not body:
        raise ValidationError(
            f"request body required: expected JSON for {annotation.__name__}")
    # pydantic first (its own validation semantics).
    if any(base.__name__ == "BaseModel" for base in annotation.__mro__[1:]):
        try:
            if hasattr(annotation, "model_validate_json"):
                return annotation.model_validate_json(body)  # type: ignore[attr-defined]
            from ._json import loads as _loads

            return annotation.parse_obj(_loads(body))  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 - validation boundary
            raise ValidationError(f"invalid body: {exc}") from exc
    try:
        import msgspec

        return msgspec.json.Decoder(annotation).decode(body)
    except ImportError:  # pragma: no cover - msgspec is a dependency
        pass
    except Exception as exc:  # noqa: BLE001 - validation boundary
        raise ValidationError(f"invalid body: {exc}") from exc
    # Stdlib fallback: construct dataclass/TypedDict from decoded JSON.
    from ._json import loads as _loads

    try:
        data = _loads(body)
    except Exception as exc:  # noqa: BLE001
        raise ValidationError(f"invalid JSON body: {exc}") from exc
    if not isinstance(data, dict):
        raise ValidationError("request body must be a JSON object")
    import dataclasses

    if dataclasses.is_dataclass(annotation):
        fields = {f.name for f in dataclasses.fields(annotation)}
        missing = [f.name for f in dataclasses.fields(annotation)
                   if f.default is dataclasses.MISSING
                   and f.default_factory is dataclasses.MISSING  # type: ignore[comparison-overlap]
                   and f.name not in data]
        if missing:
            raise ValidationError(
                f"invalid body: missing field(s) {', '.join(missing)}")
        return annotation(**{k: v for k, v in data.items() if k in fields})
    return data


def _is_fast_sync(handler: Callable[..., Any], plan: Any,
                  opts: dict[str, Any]) -> bool:
    """True when the handler can be driven synchronously on the Rust
    tokio thread: no await in its bytecode (so it cannot suspend or
    need a running loop), simple params only, no upload enforcement.
    Anything else takes the normal handler-loop path."""
    if opts.get("max_size") is not None or opts.get("allowed_types"):
        return False
    code = getattr(handler, "__code__", None)
    if code is None:
        return False
    import dis

    if any(ins.opname in ("GET_AWAITABLE", "YIELD_FROM")
           for ins in dis.get_instructions(handler)):
        return False
    for param in plan:
        if param.marker is not None or _is_body_model(param.annotation):
            return False
    return True


def _build_call_plan(handler: Callable[..., Any]) -> tuple[_ParamPlan, ...]:
    try:
        hints = get_type_hints(handler)
    except Exception:  # noqa: BLE001 - unresolvable user annotations
        # e.g. a type defined inside a function under future-annotations;
        # raw signature annotations + string handling below still apply.
        hints = {}
    try:
        signature = inspect.signature(handler)
    except (TypeError, ValueError):
        return ()
    plan: list[_ParamPlan] = []
    for name, param in signature.parameters.items():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL,
                          inspect.Parameter.VAR_KEYWORD):
            continue  # *args/**kwargs receive nothing from the framework
        annotation = _resolve_string_annotation(
            hints.get(name, param.annotation))
        _injected, marker = param_is_injected(param, annotation)
        is_request = _is_request_annotation(annotation) or (
            name == "request" and annotation is inspect.Parameter.empty)
        plan.append(_ParamPlan(name, annotation, param.default, marker,
                               is_request))
    return tuple(plan)


class App:
    def __init__(
        self,
        config: str | dict | None = None,
        config_schema: Any = None,
        *,
        max_body: int = DEFAULT_MAX_BODY,
        log_level: str | None = None,
        log_format: str | None = None,
        access_log: bool | float | str | None = None,
        log_sink: Callable[[dict[str, Any]], None] | None = None,
        debug: bool = False,
        handler_loops: int = 1,
        title: str = "Darter",
        version: str = "0.1.0",
        description: str | None = None,
        docs: bool = True,
        openapi_path: str = "/openapi.json",
        docs_path: str = "/docs",
        redoc_path: str | None = "/redoc",
        max_connections: int = 100_000,
        shed_at: float = 0.95,
        queue_timeout: float = 2.0,
    ) -> None:
        """access_log: per-request access line, OFF by default (a sync JSON
        line to stdout per request is expensive). True logs every request,
        a float in (0, 1) samples deterministically (0.1 = 1 in 10).
        Precedence: this argument > DARTER_ACCESS_LOG env > config
        ``access_log`` key > off. log_sink replaces the synchronous stdout
        sink (e.g. with a queue-backed callable). debug re-raises
        unhandled handler exceptions instead of returning 500.
        handler_loops: asyncio loops (threads) per worker process that
        Rust-engine handlers round-robin across; >1 spreads cross-thread
        wakeups and IO-bound handlers, but the GIL still serializes
        Python bytecode — workers=N processes scale CPU.
        max_connections/shed_at/queue_timeout: admission tiers — admit
        below shed_at*max_connections, TTL-queue up to queue_timeout
        seconds between there and max_connections, then 503."""
        self.router = Router()
        self.providers = Providers()
        self.error_handlers = ErrorHandlerRegistry()
        self.logger = Logger("darter", level=level_from_env(log_level or "info"),
                             sink=log_sink, fmt=log_format)
        if handler_loops < 1:
            raise ValueError("handler_loops must be >= 1")
        self.handler_loops = handler_loops
        self.title = title
        self.version = version
        self.description = description
        # OpenAPI + Swagger UI on by default (Litestar-style); docs=False
        # disables all three routes. Schema generation only — request
        # bodies are not validated against it.
        self.docs_enabled = docs
        self.openapi_path = openapi_path
        self.docs_path = docs_path
        self.redoc_path = redoc_path
        self._openapi_installed = False
        self._serving_rust = False
        self.max_connections = max_connections
        self.shed_at = shed_at
        self.queue_timeout = queue_timeout
        self.shedder = Shedder(
            soft_limit=int(max_connections * shed_at),
            hard_limit=max_connections)
        self.sessions = SessionStore()
        self.scheduler = Scheduler(self.logger)
        self.max_body = max_body
        self.debug = debug
        self._middleware: list[Callable[..., Any]] = []
        self._startup: list[Callable[..., Any]] = []
        self._background: list[asyncio.Task[Any]] = []
        self.rooms: Any = None  # bound to the engine at serve time
        self._server: Any = None
        self._access_log_counter = 0
        env_access_log = access_log_from_env()
        if access_log is not None:
            self.access_log = normalize_access_log(access_log)
        elif env_access_log is not None:
            self.access_log = env_access_log
        else:
            self.access_log = False  # config may still enable it below
        self._access_log_from_config = access_log is None and env_access_log is None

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
                self.logger.set_level(str(self.config.log_level))
            if self._access_log_from_config:
                config_access_log = getattr(self.config, "access_log", None)
                if config_access_log is not None:
                    self.access_log = normalize_access_log(config_access_log)
            if not self.debug and getattr(self.config, "debug", False):
                self.debug = True

    # -- registration ------------------------------------------------------
    def _add(self, path: str, methods: Sequence[str], handler: Callable[..., Any],
             **opts: Any) -> Route:
        if "types" in opts:
            opts["allowed_types"] = opts.pop("types")
        if opts.get("max_size") is not None:
            from .files import parse_size
            opts["max_size"] = parse_size(opts["max_size"])
        plan = _build_call_plan(handler)  # once, not per request
        tags = opts.pop("tags", None)
        summary = opts.pop("summary", None)
        status_code = opts.pop("status_code", None)
        route: Route | None = None
        for method in methods:
            route = self.router.add(path, method, handler, **opts)
            route.call_plan = plan
            route.tags = list(tags) if tags else None
            route.summary = summary
            route.status_code = status_code
            route.fast_sync = _is_fast_sync(handler, plan, opts)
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

    def static_route(self, path: str, value: Any, *, method: str = "GET",
                     status: int = 200,
                     headers: dict[str, str] | None = None,
                     content_type: str | None = None) -> Route:
        """Register a prebuilt response served without calling a handler.

        On the Rust engine the request never crosses into Python (no
        handler, middleware, DI or access log — that is the point); on
        the Python engine it is served from the same prebuilt bytes.
        `value` is coerced like a handler return: dict/list -> JSON,
        str -> text, bytes -> octet-stream. Ideal for health checks,
        version/info endpoints and truly static payloads:

            app.static_route("/healthz", {"status": "ok"})
        """
        response = self._coerce_response(value)
        if status != 200:
            response.status = status
        if content_type is not None:
            response.headers = [(k, v) for k, v in response.headers
                                if k.lower() != "content-type"]
            response.headers.append(("content-type", content_type))
        for key, val in (headers or {}).items():
            response.headers.append((key, val))
        if response._stream is not None:  # pragma: no cover - defensive
            raise ValueError("static_route value must not be a stream")
        static = (response.status, list(response.headers),
                  bytes(response.body or b""))
        return self.router.add(path, method, None, static=static)

    def static(self, path: str, *, method: str = "GET",
               status: int = 200) -> Callable[..., Any]:
        """Decorator form of static_route: the function runs ONCE at
        registration and its return value is served forever after.

            @app.static("/version")
            def version():
                return {"version": "1.2.3"}
        """
        def decorator(handler: Callable[..., Any]) -> Callable[..., Any]:
            value = handler()
            if inspect.isawaitable(value):
                raise TypeError("@app.static handler must be sync; it runs "
                                "once at registration")
            self.static_route(path, value, method=method, status=status)
            return handler
        return decorator

    def health_route(self, path: str = "/healthz") -> Route:
        """Dead-easy health check, served by the Rust fast path."""
        return self.static_route(path, {"status": "ok"})

    def websocket(self, path: str, **opts: Any) -> Callable[..., Any]:
        def decorator(handler: Callable[..., Any]) -> Callable[..., Any]:
            self.router.add(path, "GET", handler, websocket=True, **opts)
            return handler
        return decorator

    def middleware(self, handler: Callable[..., Any]) -> Callable[..., Any]:
        self._middleware.append(handler)
        return handler

    def error(self, exc_type: type[BaseException]) -> Callable[..., Any]:
        """Register a handler for an exception type (HTTP or not).

        The handler receives the exception and returns a Response (or a
        value coercible to one); it may be sync or async."""
        if not (inspect.isclass(exc_type)
                and issubclass(exc_type, BaseException)):
            raise TypeError(f"error() needs an exception type, got {exc_type!r}")

        def decorator(handler: Callable[..., Any]) -> Callable[..., Any]:
            self.error_handlers.register(exc_type, handler)
            return handler
        return decorator

    def provide(self, type_: type, factory: Callable[..., Any], scope: str = "app") -> None:
        self.providers.register(type_, factory, scope)

    def override(self, type_: type, factory: Callable[..., Any],
                 scope: str | None = None) -> None:
        """Replace a provider (test seam). Inherits the provider's scope
        unless ``scope`` is given."""
        self.providers.override(type_, factory, scope)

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
            self._background = [t for t in self._background if not t.done()]
            task = loop.create_task(self._guard(coro))
            self._background.append(task)
            return task
        # Rust engine: no Python asyncio loop is running; use the
        # background loop thread. Carry the log/request context over:
        # run_coroutine_threadsafe does not copy contextvars by itself.
        from .logs import current_context

        snapshot = current_context()

        async def run_with_context() -> None:
            from .logs import set_context

            set_context(snapshot)
            await self._guard(coro)

        return asyncio.run_coroutine_threadsafe(
            run_with_context(), _bg_loop())

    async def _guard(self, coro: Any) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - background task boundary
            self.logger.error("background_task_failed",
                              error=f"{type(exc).__name__}: {exc}")

    # -- dispatch ----------------------------------------------------------
    async def dispatch(self, request: Request, route: Route,
                       reader: Any = None, writer: Any = None) -> Response | None:
        request.app = self
        if route.static is not None:
            status, headers, body = route.static
            return Response(body, status=status, headers=dict(headers))
        if route.websocket:
            await self._dispatch_ws(request, route, reader, writer)
            return None
        return await self._dispatch_http(request, route)

    def translate_error(self, exc: BaseException) -> Response:
        """Sync error mapping. Async custom handlers cannot run here (their
        coroutine is closed and the default mapping applies); the HTTP
        server and Rust bridge use translate_error_async instead."""
        handler = self.error_handlers.handler_for(exc)
        if handler is not None:
            result = handler(exc)
            if inspect.iscoroutine(result):
                result.close()
            elif result is not None:
                return self._coerce_response(result)
        if isinstance(exc, HTTPError):
            from .errors import default_error_handler
            return default_error_handler(exc)
        raise exc

    async def translate_error_async(self, exc: BaseException) -> Response:
        """Error mapping that awaits async custom handlers. Raises ``exc``
        itself when no handler matches and it is not an HTTPError."""
        handler = self.error_handlers.handler_for(exc)
        if handler is not None:
            result = handler(exc)
            if inspect.isawaitable(result):
                result = await result
            if result is not None:
                return self._coerce_response(result)
        if isinstance(exc, HTTPError):
            from .errors import default_error_handler
            return default_error_handler(exc)
        raise exc

    # Backwards-compatible private name.
    _error_to_response = translate_error_async

    def _access_log_sampled(self) -> bool:
        setting = self.access_log
        if setting is True:
            return True
        if setting is False:
            return False
        # Deterministic sampling: 0.1 logs every 10th request.
        self._access_log_counter += 1
        every = max(1, round(1 / setting))
        return self._access_log_counter % every == 0

    def _bound_logger(self, request: Request) -> Logger:
        return self.logger.bind(request_id=uuid.uuid4().hex[:12],
                                method=request.method, path=request.path)

    async def _dispatch_http(self, request: Request, route: Route) -> Response:
        # Bind request context: every log line in this flow (handler,
        # DI, spawn, upstream) carries request_id/method/path.
        # Fresh context per request (sync-drive reuses tokio threads,
        # so never inherit a previous request's bound fields).
        from .logs import set_context

        set_context({"request_id": uuid.uuid4().hex[:12],
                     "method": request.method, "path": request.path})
        # No uuid/timing/logger-bind/access-line unless access logging is
        # opted in for this request (see App.__init__).
        assert route.handler is not None  # static routes handled in dispatch
        bound = self._bound_logger(request) if self._access_log_sampled() else None
        started = time.monotonic() if bound is not None else 0.0
        try:
            self._check_upload(request, route)
            kwargs = await self._build_kwargs(request, route)
            if self._middleware:
                response = await _make_chain(
                    request, route.handler, kwargs, self._middleware)()
            else:
                response = route.handler(**kwargs)
                if inspect.isawaitable(response):
                    response = await response
            if not isinstance(response, Response):
                response = self._coerce_response(response)
        except HTTPError as exc:
            response = await self._map_error(request, bound, exc)
        except Exception as exc:  # mapped below, not swallowed
            # Custom handlers run for non-HTTP exceptions too; only when
            # none matches does this become a 500 (or re-raise in debug).
            if self.error_handlers.handler_for(exc) is not None:
                response = await self._map_error(request, bound, exc)
            else:
                (bound or self._bound_logger(request)).error(
                    "unhandled_error", error=f"{type(exc).__name__}: {exc}")
                if self.debug:
                    raise
                response = Response.json(
                    {"error": "Internal Server Error"}, status=500)
        if bound is not None:
            bound.info("request", status=response.status,
                       duration_ms=round((time.monotonic() - started) * 1000, 2))
        return response

    async def _map_error(self, request: Request, bound: Logger | None,
                         exc: BaseException) -> Response:
        """translate_error_async, with a failing error handler becoming a
        logged 500 instead of escaping dispatch."""
        try:
            return await self.translate_error_async(exc)
        except Exception as handler_exc:  # error-handler boundary
            (bound or self._bound_logger(request)).error(
                "error_handler_failed",
                error=f"{type(handler_exc).__name__}: {handler_exc}")
            if self.debug:
                raise
            return Response.json({"error": "Internal Server Error"}, status=500)

    def _check_upload(self, request: Request, route: Route) -> None:
        if request._body_reader is not None:
            return  # the streaming handler owns parsing and enforcement
        if route.max_size is not None and len(request.body) > route.max_size:
            raise PayloadTooLarge(f"upload exceeds {route.max_size} bytes")
        if not route.allowed_types:
            return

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
        if rust_core is not None:
            # Rust-engine path: parse in the core, same guard semantics.
            try:
                parts = rust_core.parse_multipart_parts(request.body, content_type)
            except ValueError as exc:
                raise BadRequest(str(exc)) from exc
            for part in parts:
                if part.filename is not None:
                    guard.check_part_start(part.name, part.filename,
                                           part.content_type)
            return

        def check_part(name: str, filename: str | None, part_type: str | None) -> None:
            if filename is not None:
                guard.check_part_start(name, filename, part_type)

        parser = MultipartParser(str(boundary), check_part, lambda _data: None, lambda: None)
        parser.feed(request.body)
        parser.finish()

    async def _build_kwargs(self, request: Request, route: Route) -> dict[str, Any]:
        """Fill handler arguments from the route's cached call plan.

        Per parameter, in order: path capture, Request injection (by type
        -- including the string "Request" under future-annotations -- or
        an unannotated ``request``), DI marker, provider-by-type (or by
        name for unresolvable string annotations), query value, default.
        """
        plan = route.call_plan
        if plan is None:
            assert route.handler is not None
            # Route added directly via app.router.add(), bypassing _add.
            plan = _build_call_plan(route.handler)
            route.call_plan = plan
        cache: dict[type, Any] = {}
        kwargs: dict[str, Any] = {}
        path_params = request.path_params or {}
        for param in plan:
            name = param.name
            if name in path_params:
                kwargs[name] = convert_param(path_params[name], param.annotation)
                continue
            if param.is_request:
                kwargs[name] = request
                continue
            if param.marker is not None:
                if param.marker.is_factory:
                    kwargs[name] = await self.providers.resolve_factory(
                        param.marker.type_, cache)
                elif param.marker.lazy:
                    kwargs[name] = self.providers.lazy(param.marker.type_, cache)
                elif self.providers.knows(param.marker.type_):
                    kwargs[name] = await self.providers.resolve(
                        param.marker.type_, cache)
                else:
                    # Depends(SomeClass) with no provider: construct it
                    # per request (cached within the request).
                    kwargs[name] = await self.providers.resolve_factory(
                        param.marker.type_, cache)
                continue
            if _is_body_model(param.annotation):
                kwargs[name] = _validate_body(request, param.annotation)
                continue
            annotation = param.annotation
            provider_type: type | None = None
            if inspect.isclass(annotation) and self.providers.knows(annotation):
                provider_type = annotation
            elif isinstance(annotation, str):
                provider_type = self.providers.type_named(annotation)
            if provider_type is not None:
                kwargs[name] = await self.providers.resolve(provider_type, cache)
                continue
            if name in request.query:
                target_type = annotation
                if target_type is inspect.Parameter.empty:
                    target_type = (type(param.default)
                                   if param.default is not inspect.Parameter.empty
                                   else str)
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
            return
        facade = WsFacade(ws, self)
        assert route.handler is not None
        try:
            result = route.handler(request, facade)
            if inspect.isawaitable(result):
                await result
        except (ConnectionError, asyncio.IncompleteReadError):
            pass  # client disconnected; nothing useful left to send
        finally:
            if facade._rooms and self.rooms is not None:
                for room in list(facade._rooms):
                    self.rooms.leave(room, ws)
            if ws.state == "open":
                with contextlib.suppress(Exception):
                    await ws.close()
        return

    # -- SSE ----------------------------------------------------------------
    def sse(self, path: str, **opts: Any) -> Callable[..., Any]:
        """Decorator for SSE handlers.

        The handler takes the same injected parameters as an HTTP handler
        (``request: Request``, path/query params, DI) and returns an async
        event source (or a callable producing one, sync or async).
        Options: retry (ms reconnect hint), keepalive (seconds)."""
        def decorator(handler: Callable[..., Any]) -> Callable[..., Any]:
            async def endpoint(**kwargs: Any) -> Response:
                # kwargs were built by _dispatch_http from the user
                # handler's call plan (attached to the route below), so
                # annotated `request: Request` etc. inject correctly.
                source = handler(**kwargs)
                if inspect.isawaitable(source):
                    source = await source
                if callable(source):
                    source = source()
                if inspect.isawaitable(source):
                    source = await source
                from .sse import sse_response
                # The request, under whatever parameter name the handler
                # used (if it asked for one at all).
                request = next((v for v in kwargs.values()
                                if isinstance(v, Request)), None)
                return sse_response(request, source, retry=opts.get("retry"),
                                    keepalive=opts.get("keepalive"))

            route = self.router.add(
                path, "GET", endpoint,
                **{k: v for k, v in opts.items() if k in ("stream_body",)})
            route.call_plan = _build_call_plan(handler)
            route.sse = True
            return handler
        return decorator

    # -- OpenAPI ------------------------------------------------------------
    def openapi_schema(self) -> dict[str, Any]:
        """The generated OpenAPI 3.1 document for current routes."""
        from .openapi import generate_openapi

        return generate_openapi(self)

    def _install_openapi(self) -> None:
        """Register /openapi.json + /docs (+ /redoc) as static routes,
        generated from the final route table. Called at serve/run time;
        a user route on the same path wins."""
        if not self.docs_enabled or self._openapi_installed:
            return
        self._openapi_installed = True
        from .openapi import redoc_html, swagger_html

        existing = {route.path for route in self.router.routes}
        if self.openapi_path not in existing:
            self.static_route(self.openapi_path, self.openapi_schema())
        if self.docs_path not in existing:
            self.static_route(
                self.docs_path,
                swagger_html(self.openapi_path, self.title),
                content_type="text/html; charset=utf-8")
        if self.redoc_path and self.redoc_path not in existing:
            self.static_route(
                self.redoc_path,
                redoc_html(self.openapi_path, self.title),
                content_type="text/html; charset=utf-8")

    # -- running ------------------------------------------------------------
    def has_rust_core(self) -> bool:
        return rust_core is not None

    async def serve(self, host: str = "127.0.0.1", port: int = 8000,
                    *, reuse_port: bool = False) -> Any:
        """Pure-Python engine serve (also used by tests)."""
        from .websocket import Rooms
        self._install_openapi()
        self._serving_rust = False
        self.rooms = Rooms()
        self._server = HTTPServer(self)
        await self._run_startup()
        self.scheduler.start()
        server = await self._server.start(host, port, reuse_port=reuse_port)
        self.logger.info("listening", host=host, port=port, engine="python")
        return server

    async def _run_startup(self) -> None:
        for hook in self._startup:
            value = hook()
            if inspect.isawaitable(value):
                await value

    def run(self, host: str = "127.0.0.1", port: int = 8000,
            workers: int = 1) -> None:
        """Runs the app. Uses the Rust core when the wheel is installed;
        otherwise the pure-Python engine. With workers > 1, each worker
        is its own process binding the same port with SO_REUSEPORT (the
        kernel load-balances accepts); workers share nothing, so
        in-process state (rooms, sessions, DI app-scope) is per-worker.
        Worker processes are forked where fork is available; without it
        workers > 1 falls back to one process with a warning."""
        if workers < 1:
            raise ValueError("workers must be >= 1")
        if rust_core is not None:
            self._run_rust_workers(host, port, workers)
            return
        if workers > 1:
            import multiprocessing
            for _ in range(workers - 1):
                process = multiprocessing.Process(
                    target=self._run_python_sync, args=(host, port, True))
                process.daemon = True
                process.start()
        self._run_python_sync(host, port, workers > 1)

    def _run_python_sync(self, host: str, port: int,
                         reuse_port: bool = False) -> None:
        asyncio.run(self._serve_python(host, port, reuse_port))

    async def _serve_python(self, host: str, port: int,
                            reuse_port: bool = False) -> None:
        server = await self.serve(host, port, reuse_port=reuse_port)
        async with server:
            await server.serve_forever()

    def _run_rust_workers(self, host: str, port: int, workers: int) -> None:
        if workers == 1:
            self._run_rust(host, port)
            return
        import multiprocessing

        try:
            ctx = multiprocessing.get_context("fork")
        except ValueError:  # pragma: no cover - no fork on this platform
            self.logger.warning(
                "workers_no_fork", workers=workers,
                detail="fork unavailable; running one Rust worker process")
            self._run_rust(host, port)
            return
        children = []
        for _ in range(workers - 1):
            process = ctx.Process(
                target=_rust_worker_entry, args=(self, host, port), daemon=True)
            process.start()
            children.append(process)
        try:
            self._run_rust(host, port, reuse_port=True)
        finally:
            # Graceful shutdown: stop workers, don't orphan listeners.
            for process in children:
                if process.is_alive():
                    process.terminate()
            for process in children:
                process.join(timeout=5)

    def _run_rust(self, host: str, port: int, reuse_port: bool = False) -> None:
        assert rust_core is not None
        self._install_openapi()
        self._serving_rust = True
        core_server = rust_core.CoreServer()
        core_server.set_http_entry(self._rust_entry_sync)
        core_server.set_ws_entry(self._rust_ws_entry)
        for route in self.router.routes:
            if route.static is not None:
                status, headers, body = route.static
                route_id = core_server.add_static_route(
                    route.method, route.path, status, headers, body)
            elif route.websocket:
                route_id = core_server.add_ws_route(route.path)
            else:
                route_id = core_server.add_route(route.method, route.path)
            assert route_id == route.id, (route_id, route.id)
        self._run_startup_sync()
        core_server.configure(
            max_body=self.max_body, idle_timeout=65.0,
            max_connections=self.max_connections, shed_at=self.shed_at,
            queue_timeout=self.queue_timeout)
        if self.scheduler._jobs:
            # scheduled jobs run on the background thread's loop, since the
            # Rust engine owns the main loop
            self.scheduler.start_on(_bg_loop())
        self.logger.info("listening", host=host, port=port, engine="rust")
        # Handlers run on background asyncio loop(s); the Rust bridge
        # schedules each coroutine onto one (into_future needs a loop).
        core_server.serve(host, port, event_loops=_bg_loops(self.handler_loops),
                          reuse_port=reuse_port)

    def _run_startup_sync(self) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(self._run_startup())
        else:  # pragma: no cover - run() called from async code
            self.logger.warning("startup_hooks_skipped",
                                detail="event loop already running")

    # -- rust bridge ---------------------------------------------------------
    def _rust_entry_sync(self, py_request: Any) -> Any:
        """Rust bridge entry: fast-sync routes return a PyResponse
        directly (no handler-loop wakeup); everything else returns the
        coroutine for the bridge to schedule on a handler loop."""
        route_id = py_request.route_id
        if route_id is not None and 0 <= route_id < len(self.router.routes):
            route = self.router.routes[route_id]
            if route.fast_sync and not self._middleware \
                    and self.access_log is False:
                request = Request._from_rust(py_request)
                request.app = self
                try:
                    response = self._dispatch_http_sync(request, route)
                except Exception as exc:  # noqa: BLE001 - handler boundary
                    self.logger.error(
                        "unhandled_error",
                        error=f"{type(exc).__name__}: {exc}")
                    if self.debug:
                        raise
                    response = Response.json(
                        {"error": "Internal Server Error"}, status=500)
                return _rust_response(response)
        return self._rust_entry(py_request)

    def _dispatch_http_sync(self, request: Request, route: Route) -> Response:
        assert route.handler is not None
        # Fresh context per request (sync-drive reuses tokio threads,
        # so never inherit a previous request's bound fields).
        from .logs import set_context

        set_context({"request_id": uuid.uuid4().hex[:12],
                     "method": request.method, "path": request.path})
        try:
            kwargs: dict[str, Any] = {}
            path_params = request.path_params
            for param in route.call_plan or ():
                if param.name in path_params:
                    kwargs[param.name] = convert_param(
                        path_params[param.name], param.annotation)
                elif param.is_request:
                    kwargs[param.name] = request
                elif param.name in request.query:
                    kwargs[param.name] = convert_param(
                        request.query[param.name], param.annotation)
                elif param.default is inspect.Parameter.empty:
                    raise BadRequest(f"missing parameter: {param.name}")
            result = route.handler(**kwargs)
            if inspect.iscoroutine(result):
                # No await in bytecode: one send runs it to completion.
                try:
                    result.send(None)
                except StopIteration as done:
                    result = done.value
                else:  # pragma: no cover - defensive; close and fail loud
                    result.close()
                    raise RuntimeError("fast-sync handler suspended")
            if not isinstance(result, Response):
                result = self._coerce_response(result)
            return result
        except Exception as exc:
            if isinstance(exc, HTTPError) or \
                    self.error_handlers.handler_for(exc) is not None:
                return self.translate_error(exc)
            raise

    async def _rust_entry(self, py_request: Any) -> Any:
        # Rust already routed: route_id + params come over the bridge.
        # Python does not re-route, re-unquote or re-parse here.
        request = Request._from_rust(py_request)
        request.app = self
        route_id = request.route_id
        if route_id is None or not (0 <= route_id < len(self.router.routes)):
            return _rust_response(Response.json(
                {"error": "Not Found"}, status=404))
        route = self.router.routes[route_id]
        response = await self._dispatch_http(request, route)
        return _rust_response(response)

    async def _rust_ws_entry(self, py_request: Any, py_ws: Any) -> None:
        request = Request._from_rust(py_request)
        request.app = self
        route_id = request.route_id
        route = (self.router.routes[route_id]
                 if route_id is not None
                 and 0 <= route_id < len(self.router.routes) else None)
        if route is None or not route.websocket or route.handler is None:
            with contextlib.suppress(Exception):
                await py_ws.close(1000, "no such websocket route")
            return
        facade = WsFacade(py_ws, self, rust=True)
        try:
            result = route.handler(request, facade)
            if inspect.isawaitable(result):
                await result
        except Exception as exc:  # noqa: BLE001 - websocket handler boundary
            self.logger.error("ws_handler_failed",
                              error=f"{type(exc).__name__}: {exc}")
        finally:
            facade.leave_all_rooms()
            with contextlib.suppress(Exception):
                await py_ws.close(1000, "")

    def broadcast(self, room: str, message: str | bytes, *, skip_slow: bool = False) -> Any:
        """Broadcast to a room (works on both engines)."""
        if self._serving_rust:
            # rust engine rooms: send directly to member facades
            members = _RUST_ROOMS.get(room, ())
            return _broadcast_rust(members, message, skip_slow)
        if self.rooms is None:
            raise RuntimeError("app is not serving; no rooms to broadcast to")
        return self.rooms.broadcast(room, message, skip_slow=skip_slow)


def _rust_response(response: Response) -> Any:
    if rust_core is None:  # pragma: no cover
        return response
    stream = None
    body = None
    if response._stream is not None:
        stream = response._stream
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

    async def accept(self, *args: Any, **kwargs: Any) -> WsFacade:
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
        await self.send(_json_dumps(value).decode())

    async def receive(self) -> tuple[Any, ...]:
        if self._rust:
            # The Rust bridge exposes recv(), not receive().
            return _rust_message(await self._impl.recv())
        return await self._impl.receive()

    def pause(self) -> None:
        result = self._impl.pause()
        if inspect.isawaitable(result):
            # Rust pause is async; fire-and-forget on the running loop.
            asyncio.ensure_future(result)

    def unpause(self) -> None:
        result = self._impl.unpause()
        if inspect.isawaitable(result):
            asyncio.ensure_future(result)

    continue_flow = unpause

    async def close(self, code: int = 1000, reason: str = "") -> None:
        await self._impl.close(code, reason)

    def join(self, room: str) -> None:
        self._rooms.add(room)
        if self._rust:
            _RUST_ROOMS.setdefault(room, set()).add(self)
        elif self._app.rooms is not None:
            self._app.rooms.join(room, self._impl)

    def leave(self, room: str) -> None:
        self._rooms.discard(room)
        if self._rust:
            members = _RUST_ROOMS.get(room)
            if members:
                members.discard(self)
        elif self._app.rooms is not None:
            self._app.rooms.leave(room, self._impl)

    def leave_all_rooms(self) -> None:
        for room in list(self._rooms):
            self.leave(room)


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


_BG_LOOP: asyncio.AbstractEventLoop | None = None
_BG_THREAD: Any = None
_BG_LOOPS: list[asyncio.AbstractEventLoop] = []


def _bg_loop() -> asyncio.AbstractEventLoop:
    """A background asyncio loop on a daemon thread, for jobs when the Rust
    engine owns the main loop."""
    global _BG_THREAD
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
        if _BG_LOOP not in _BG_LOOPS:
            _BG_LOOPS.insert(0, _BG_LOOP)
    return _BG_LOOP


def _bg_loops(count: int) -> list[asyncio.AbstractEventLoop]:
    """``count`` background handler loops (one thread each), created
    once per process and reused. Loop 0 is the scheduler/spawn loop."""
    import threading

    loops = [_bg_loop()]
    while len(_BG_LOOPS) < count:
        ready: dict[str, asyncio.AbstractEventLoop] = {}

        def runner() -> None:  # pragma: no cover - thread body
            loop = asyncio.new_event_loop()
            ready["loop"] = loop
            asyncio.set_event_loop(loop)
            loop.run_forever()

        thread = threading.Thread(
            target=runner, daemon=True,
            name=f"darter-handler-{len(_BG_LOOPS)}")
        thread.start()
        while "loop" not in ready:  # pragma: no cover
            time.sleep(0.01)
        _BG_LOOPS.append(ready["loop"])
    return _BG_LOOPS[:count] if count > 1 else loops


def _broadcast_rust(members: Iterable[WsFacade], message: str | bytes,
                    skip_slow: bool) -> Any:
    # The Rust facade exposes no congestion signal, so skip_slow cannot
    # drop slow members here; everyone is sent to (a failed send drops
    # that member from the room).
    async def run() -> None:
        for member in list(members):
            try:
                await member.send(message)
            except Exception:  # noqa: BLE001 - one dead member, keep going
                member.leave_all_rooms()
    return asyncio.ensure_future(run())


def _make_chain(request: Request, handler: Callable[..., Any],
                kwargs: dict[str, Any],
                middleware: Sequence[Callable[..., Any]]) -> Callable[[], Any]:
    async def terminal() -> Any:
        result = handler(**kwargs)
        if inspect.isawaitable(result):
            result = await result
        return result

    chain = terminal
    for mw in reversed(middleware):
        next_call = chain

        async def apply(mw: Callable[..., Any] = mw,
                        next_call: Callable[[], Any] = next_call) -> Any:
            result = mw(request, next_call)
            if inspect.isawaitable(result):
                result = await result
            return result

        chain = apply
    return chain


def _rust_worker_entry(app: App, host: str, port: int) -> None:
    """Worker-process entry: die with the parent (Linux PDEATHSIG) so a
    killed parent never orphans SO_REUSEPORT listeners. The parent's
    blocking Rust serve cannot run Python signal handlers, so this is
    the reliable shutdown path; elsewhere the parent terminates
    children in its finally block."""
    try:
        import ctypes
        import signal

        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        pr_set_pdeathsig = 1
        libc.prctl(pr_set_pdeathsig, signal.SIGTERM)
    except Exception:  # noqa: BLE001,S110 - best effort, non-Linux
        pass
    app._run_rust(host, port, reuse_port=True)
