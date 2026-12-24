"""The App: decorators, middleware, DI dispatch, error mapping, logging,
background jobs, and running on the Rust core (when the wheel is built) or
the pure-Python engine (when it is not).
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import gc
import inspect
import itertools
import os
import time
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, get_args, get_origin, get_type_hints

from ._json import dumps as _json_dumps
from ._json import loads as _json_loads
from .background import BackgroundTask, BackgroundTasks, as_background_tasks
from .config import (
    apply_env_overrides,
    load_config,
    load_env_config,
    resolve_env,
    validate,
)
from .cors import CORSConfig, apply_cors, cors_from_arg, is_preflight, preflight_response
from .cors import make_cors as _make_cors
from .di import Depends, DIContext, Providers, param_is_injected
from .errors import (
    BadRequest,
    ErrorHandlerRegistry,
    GatewayTimeout,
    HTTPError,
    PayloadTooLarge,
    UnsupportedMediaType,
    ValidationError,
    default_error_handler,
    error_response,
)
from .http import DEFAULT_MAX_BODY, HTTPServer, Request, Response
from .logs import Logger, access_log_from_env, level_from_env, normalize_access_log
from .params import ParamMarker
from .router import Route, Router, convert_param
from .runtime import Scheduler, Shedder
from .security import SecurityScheme, normalize_security
from .sessions import SessionStore
from .websocket import GateClosed, GateTimeout

try:  # the Rust core, when the maturin wheel is installed
    from . import _core as rust_core  # type: ignore[attr-defined,import-not-found]
except ImportError:  # pragma: no cover
    rust_core = None  # type: ignore[assignment]

__all__ = ["DI", "App", "Depends"]

# Request ids: 12 hex chars, unique per process. A counter seeded once
# from os.urandom replaces uuid.uuid4().hex[:12] per request (measured
# ~4.0us vs ~0.3us; at 22k req/s uuid alone was ~9% of service time,
# plus a getrandom syscall in the tail). itertools.count next() is
# atomic under the GIL, so tokio/handler threads cannot collide.
_REQUEST_IDS = itertools.count(int.from_bytes(os.urandom(6), "big"))


def _next_request_id() -> str:
    return f"{next(_REQUEST_IDS) & 0xFFFF_FFFF_FFFF:012x}"


_GC_TUNING_APPLIED = False


def _apply_gc_tuning(logger: Logger | None = None) -> list[str]:
    """Opt-in GC tuning from DARTER_GC (comma-separated), applied once
    per process by App.run() and worker entries. Default: untouched.

    Phase-4 profile: GC pauses under load were 1-2ms gen1 collections,
    rare at >0.5ms — not the p99 driver — so this is a knob for
    operators who measure otherwise, not a default. Modes:
      freeze  gc.collect() + gc.freeze(): objects alive now (imports,
              app, routes) leave the generational collector, so later
              collections scan only request-era objects. Cycles among
              frozen objects are never collected.
      tune    gc.set_threshold(100_000, 50, 50): far fewer, larger
              collections than the (700, 10, 10) default; trades
              memory headroom for pause frequency.
      off     gc.disable(): reference cycles leak until process exit
              (refcounting still frees acyclic objects immediately).
              Only for short-lived or cycle-free workers.
    Unknown tokens are warned about and ignored."""
    global _GC_TUNING_APPLIED
    if _GC_TUNING_APPLIED:
        return []
    _GC_TUNING_APPLIED = True
    raw = os.environ.get("DARTER_GC", "").strip().lower()
    if not raw:
        return []
    applied: list[str] = []
    for token in (part.strip() for part in raw.split(",")):
        if token == "freeze":
            gc.collect()
            gc.freeze()
        elif token == "tune":
            gc.set_threshold(100_000, 50, 50)
        elif token == "off":
            gc.disable()
        elif token:
            if logger is not None:
                logger.warning("gc_tuning_unknown", mode=token,
                               detail="DARTER_GC modes: freeze, tune, off")
            continue
        else:
            continue
        applied.append(token)
    if applied and logger is not None:
        logger.info("gc_tuning", modes=applied)
    return applied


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
    param_marker: ParamMarker | None = None


_STRING_ANNOTATIONS: dict[str, Any] = {
    "str": str, "int": int, "float": float, "bool": bool, "list": list,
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
    if "|" in text:  # "int | None" under future-annotations
        parts = [part.strip() for part in text.split("|")
                 if part.strip() not in ("None", "NoneType")]
        if len(parts) == 1:
            return _resolve_string_annotation(parts[0])
    if text.startswith(("list[", "List[")) and text.endswith("]"):
        inner = _resolve_string_annotation(text[text.index("[") + 1:-1])
        return list[inner] if isinstance(inner, type) else list  # type: ignore[valid-type]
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


def _annotation_allows_none(annotation: Any) -> bool:
    args = get_args(annotation)
    return bool(args) and type(None) in args


def _convert_marker_value(raw: str, annotation: Any) -> Any:
    """Header/cookie/query conversion: Optional[X] -> X, list[X] ->
    comma-split, otherwise the shared scalar converter."""
    if annotation is inspect.Parameter.empty:
        return raw
    args = [a for a in get_args(annotation) if a is not type(None)]
    if len(args) == 1 and len(get_args(annotation)) > 1:
        return _convert_marker_value(raw, args[0])
    if get_origin(annotation) in (list, tuple, set) or annotation is list:
        inner = args[0] if args else str
        values = [convert_param(part.strip(), inner)
                  for part in raw.split(",") if part.strip() != ""]
        return values
    return convert_param(raw, annotation)


def _validate_body(request: Request, annotation: type) -> Any:
    """Parse + validate the JSON body into the model type; 422 with a
    readable message on failure (never a bare 500 for bad input)."""
    body = request.body
    if not body:
        raise ValidationError(
            f"request body required: expected JSON for {annotation.__name__}",
            errors=[{"loc": ["body"], "msg": "field required",
                     "type": "missing"}])
    # pydantic first (its own validation semantics).
    if any(base.__name__ == "BaseModel" for base in annotation.__mro__[1:]):
        try:
            if hasattr(annotation, "model_validate_json"):
                return annotation.model_validate_json(body)  # type: ignore[attr-defined]
            from ._json import loads as _loads

            return annotation.parse_obj(_loads(body))  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 - validation boundary
            raise ValidationError(
                f"invalid body: {exc}",
                errors=[{"loc": ["body"], "msg": str(exc),
                         "type": "value_error"}]) from exc
    try:
        import msgspec

        return msgspec.json.Decoder(annotation).decode(body)
    except ImportError:  # pragma: no cover - msgspec is a dependency
        pass
    except Exception as exc:  # noqa: BLE001 - validation boundary
        raise ValidationError(
            f"invalid body: {exc}",
            errors=[{"loc": ["body"], "msg": str(exc),
                     "type": "value_error"}]) from exc
    # Stdlib fallback: construct dataclass/TypedDict from decoded JSON.
    from ._json import loads as _loads

    try:
        data = _loads(body)
    except Exception as exc:  # noqa: BLE001
        raise ValidationError(
            f"invalid JSON body: {exc}",
            errors=[{"loc": ["body"], "msg": str(exc),
                     "type": "json_invalid"}]) from exc
    if not isinstance(data, dict):
        raise ValidationError(
            "request body must be a JSON object",
            errors=[{"loc": ["body"], "msg": "expected a JSON object",
                     "type": "type_error"}])
    import dataclasses

    if dataclasses.is_dataclass(annotation):
        fields = {f.name for f in dataclasses.fields(annotation)}
        missing = [f.name for f in dataclasses.fields(annotation)
                   if f.default is dataclasses.MISSING
                   and f.default_factory is dataclasses.MISSING  # type: ignore[comparison-overlap]
                   and f.name not in data]
        if missing:
            raise ValidationError(
                f"invalid body: missing field(s) {', '.join(missing)}",
                errors=[{"loc": ["body", field_name],
                         "msg": "field required", "type": "missing"}
                        for field_name in missing])
        return annotation(**{k: v for k, v in data.items() if k in fields})
    return data


# Opcodes that need a running loop / async iteration machinery.
_ASYNC_ONLY_OPS = frozenset({
    "BEFORE_ASYNC_WITH", "GET_AITER", "GET_ANEXT", "SETUP_ASYNC_WITH",
    "YIELD",
})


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

    # GET_AITER/GET_ANEXT (async for) suspend without GET_AWAITABLE;
    # they must not slip into the no-await class.
    if any(ins.opname in ("GET_AWAITABLE", "YIELD_FROM")
           or ins.opname in _ASYNC_ONLY_OPS
           for ins in dis.get_instructions(handler)):
        return False
    if opts.get("security") is not None or opts.get("timeout") is not None:
        return False
    for param in plan:
        if param.marker is not None or param.param_marker is not None \
                or _is_body_model(param.annotation) \
                or param.annotation is BackgroundTasks \
                or param.annotation == "BackgroundTasks":
            return False
    return True


# Request methods that are async for API symmetry but never suspend on
# the Rust engine (the body is already buffered before dispatch):
# awaiting them runs inline, so a handler whose awaits are ONLY these
# calls on its request parameter can be sync-driven like a no-await
# handler. Measured Phase 4: POST /echo awaiting request.json() took
# the handler-loop path at ~9-10k req/s with p99 13-47ms (cross-thread
# wakeup + GIL convoy), while the same handler parsing request.body
# synchronously did ~19-22k req/s. The wakeup, not the parse, was the
# cost. Anything not provably in this class stays on the handler loop.
_SYNC_AWAIT_METHODS = frozenset({"form", "json", "text"})
_ARG_LOAD_OPS = frozenset({
    "KW_NAMES", "LOAD_CONST", "LOAD_DEREF", "LOAD_FAST",
    "LOAD_FAST_CHECK", "LOAD_GLOBAL",
})
_RECEIVER_OPS = frozenset({"LOAD_DEREF", "LOAD_FAST", "LOAD_FAST_CHECK"})


def _await_is_request_call(instructions: list[Any], index: int,
                           request_names: set[str]) -> bool:
    """True when instructions[index] (GET_AWAITABLE) awaits a call of an
    allowlisted method on the request parameter, e.g.
    ``await request.json()`` / ``await request.text(enc)``. Conservative
    bytecode pattern match across 3.10-3.13 (LOAD_METHOD/CALL_METHOD,
    PRECALL, LOAD_ATTR/CALL): any shape it does not recognize returns
    False and the handler keeps the handler-loop path."""
    j = index - 1
    if j < 0 or instructions[j].opname not in (
            "CALL", "CALL_FUNCTION", "CALL_METHOD"):
        return False
    j -= 1
    if j >= 0 and instructions[j].opname == "PRECALL":
        j -= 1
    # Skip simple argument loads (constants, locals, kw names). A call,
    # attribute load, or anything complex in the arguments bails out.
    scanned = 0
    while j >= 0 and instructions[j].opname in _ARG_LOAD_OPS and scanned < 4:
        j -= 1
        scanned += 1
    if j < 1:
        return False
    method = instructions[j]
    if method.opname not in ("LOAD_ATTR", "LOAD_METHOD") \
            or method.argval not in _SYNC_AWAIT_METHODS:
        return False
    receiver = instructions[j - 1]
    return receiver.opname in _RECEIVER_OPS \
        and receiver.argval in request_names


def _is_sync_drive(handler: Callable[..., Any], plan: Any) -> bool:
    """True when the full dispatch coroutine may be *started*
    synchronously on the Rust tokio thread: every await in the handler
    is an allowlisted request-body call (above), no async iteration /
    async with, no DI markers. If dispatch still suspends (async error
    handler, a body reader, user code behind the allowlisted call),
    _resume_dispatch continues it on the handler loop with Task
    stepping semantics, so suspension stays correct; the only
    assumption is the same one fast_sync already makes — code in the
    first segment does not need a running loop. Handlers awaiting
    anything else (sleep, helper coroutines, IO) are not eligible and
    never leave the handler loop."""
    if any(param.marker is not None for param in plan):
        return False
    if getattr(handler, "__code__", None) is None:
        return False
    import dis

    instructions = list(dis.get_instructions(handler))
    request_names = {param.name for param in plan if param.is_request}
    for index, ins in enumerate(instructions):
        if ins.opname in _ASYNC_ONLY_OPS:
            return False
        if ins.opname == "GET_AWAITABLE" and not _await_is_request_call(
                instructions, index, request_names):
            return False
        if ins.opname == "YIELD_FROM":
            # 3.10 await machinery: GET_AWAITABLE, LOAD_CONST None,
            # YIELD_FROM. A bare yield-from is a generator handler.
            prev = index - 1
            if prev >= 0 and instructions[prev].opname == "LOAD_CONST":
                prev -= 1
            if prev < 0 or instructions[prev].opname != "GET_AWAITABLE":
                return False
    return True


def _throw_into(coro: Any, exc: BaseException) -> Any:
    # Single-arg throw() is 3.12+; older versions need the 3-arg form.
    import sys

    if sys.version_info >= (3, 12):
        return coro.throw(exc)
    return coro.throw(type(exc), exc, exc.__traceback__)


async def _resume_dispatch(coro: Any, yielded: Any,
                           ctx: contextvars.Context) -> Any:
    """Continue a sync-driven dispatch coroutine that suspended, on the
    handler loop. Emulates asyncio.Task stepping, which is the only
    protocol a coroutine running under a Task ever sees: a yielded
    Future is waited on (its result/exception delivered by resuming /
    throwing into the coroutine), a yielded None is sleep(0), anything
    else is a bad yield. Each step runs inside the context captured at
    sync-drive start, so request log context bound in the first
    segment is still bound after the hop to the loop thread."""
    while True:
        try:
            if yielded is None:
                await asyncio.sleep(0)
            elif isinstance(yielded, asyncio.Future):
                # Task protocol: the inner await set the future's
                # blocking flag when it yielded it; the driver clears
                # it before waiting, or awaiting the same future here
                # raises "await wasn't used with future".
                with contextlib.suppress(AttributeError):
                    yielded._asyncio_future_blocking = False  # noqa: SLF001
                await yielded
            else:
                coro.close()
                raise RuntimeError(f"Task got bad yield: {yielded!r}")
        except asyncio.CancelledError:
            try:
                yielded = ctx.run(coro.throw, asyncio.CancelledError)
            except StopIteration:
                raise
            continue
        except BaseException as exc:  # noqa: BLE001 - yielded future raised: throw in
            try:
                yielded = ctx.run(_throw_into, coro, exc)
            except StopIteration as done:
                return done.value
            continue
        try:
            yielded = ctx.run(coro.send, None)
        except StopIteration as done:
            return done.value


def _build_call_plan(handler: Callable[..., Any]) -> tuple[_ParamPlan, ...]:
    try:
        hints = get_type_hints(handler, include_extras=True)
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
        annotation = hints.get(name, param.annotation)
        param_marker: ParamMarker | None = None
        marker: Depends | None = None
        # Python 3.10 get_type_hints wraps Annotated[...] params whose
        # default is None in Optional[Annotated[...]]; unwrap so the
        # marker inside is still seen.
        if get_origin(annotation) is not Annotated:
            for arg in get_args(annotation):
                if get_origin(arg) is Annotated:
                    annotation = arg
                    break
        if get_origin(annotation) is Annotated:
            args = get_args(annotation)
            annotation = args[0] if args else annotation
            for meta in args[1:]:
                if isinstance(meta, ParamMarker):
                    param_marker = meta
                elif isinstance(meta, Depends):
                    marker = meta
        annotation = _resolve_string_annotation(annotation)
        if isinstance(param.default, ParamMarker):
            param_marker = param.default
        if marker is None:
            _injected, marker = param_is_injected(param, annotation)
        is_request = _is_request_annotation(annotation) or (
            name == "request" and annotation is inspect.Parameter.empty)
        plan.append(_ParamPlan(name, annotation, param.default, marker,
                               is_request, param_marker))
    return tuple(plan)


def _normalize_prefix(prefix: str, root_path: str | None) -> str:
    if root_path is not None:
        if prefix and prefix.rstrip("/") != root_path.rstrip("/"):
            raise ValueError("prefix and root_path disagree")
        prefix = root_path
    prefix = (prefix or "").strip()
    if prefix in ("", "/"):
        return ""
    if not prefix.startswith("/"):
        raise ValueError(f"prefix must start with '/': {prefix!r}")
    if any(ch in prefix for ch in " ?#"):
        raise ValueError(f"invalid prefix: {prefix!r}")
    return prefix.rstrip("/")


class App:
    def __init__(
        self,
        config: str | os.PathLike[str] | dict | None = None,
        config_schema: Any = None,
        *,
        env: str | None = None,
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
        cors: Any = None,
        problem_details: bool = True,
        request_timeout: float | None = None,
        shutdown_timeout: float = 10.0,
        shutdown_delay: float = 0.0,
        lifespan: Callable[..., Any] | None = None,
        templates: Any = None,
        proxy_headers: bool | int = False,
        health_routes: bool = True,
        idle_timeout: float = 65.0,
        security: Any = None,
        oauth: Any = None,
        prefix: str = "",
        root_path: str | None = None,
    ) -> None:
        """env: environment name for env-wise config, e.g. App(env="prod").
        Selection precedence: this argument > DARTER_ENV > APP_ENV (first
        non-empty, lower-cased); the result is exposed as app.env (None when
        no env is selected) and mirrored into app.config.env. With an env
        selected, an env config file is required and an optional base file
        is deep-merged under it (env wins; lists/scalars replace), then
        DARTER_* variables override everything:
        App(env="prod") loads ./config.prod.toml over ./config.toml
        (.toml/.json/.yaml/.yml, first existing wins);
        App(config="config/{env}.toml") loads config/prod.toml over
        config/config.toml; App(config="config.{env}.toml") loads
        config.prod.toml over config.toml; a plain path with an env,
        App(config="settings.toml", env="prod"), loads settings.prod.toml
        over settings.toml. A missing env file raises ConfigError listing
        every path tried — the base file alone never suffices once an env
        is selected. A dict config never triggers a file search (env only
        labels it); with no env selected and no {env} placeholder, config
        behaves exactly as before (path or dict, DARTER_* overrides), and
        an "env" key in that config merely labels app.env without loading
        any env file. access_log: per-request access line, OFF by default
        (a sync JSON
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
        seconds between there and max_connections, then 503.
        cors: True (any origin), a list of origins, a kwargs dict for
        add_cors, or a CORSConfig. problem_details: RFC 7807
        application/problem+json error bodies (default; False restores
        the legacy {"error": ...} body). request_timeout: per-handler
        deadline in seconds (504 on expiry; per-route timeout= wins).
        shutdown_timeout: graceful-shutdown drain deadline.
        shutdown_delay: seconds between the shutdown signal (readiness
        flips to 503 immediately) and closing the listener / draining,
        while still serving — for load-balancer deregistration (ALB:
        set deregistration_delay >= this). Keep
        shutdown_delay + shutdown_timeout inside the orchestrator's
        stop timeout (ECS stopTimeout, default 30s).
        lifespan: async-context-manager callable, FastAPI-style:
        ``@asynccontextmanager async def lifespan(app): ...; yield``.
        Order (Starlette/FastAPI-familiar): lifespan enter, then
        on_startup/on_start hooks; at shutdown, after in-flight drain,
        on_shutdown hooks, then lifespan exit, then app-scope DI
        teardown. A dict yielded by the lifespan is merged into
        ``app.state``. Runs once per worker process.
        proxy_headers: trust X-Forwarded-For/Proto/Host/Port for
        request.client_ip/scheme/host/url. True = one trusted proxy
        hop (e.g. ALB); an int = that many hops. ONLY enable behind a
        proxy that sets/appends these headers — direct clients can
        spoof them. X-Forwarded-Prefix is never trusted for routing
        (see prefix). health_routes: auto-install GET /healthz
        (static liveness fast path) and /readyz (readiness, flips 503
        on shutdown) unless you registered your own; False opts out.
        idle_timeout: keep-alive idle seconds per connection; keep it
        above the ALB idle timeout (default 60s) so the ALB closes
        first and no 502 race occurs.
        security: global security requirement spec (see
        add_security_scheme); per-route security= overrides it.
        oauth: a darter.auth.OAuth2Config for the Swagger page —
        enables PKCE (initOAuth) and the oauth2-redirect page so the
        Authorize button runs the real redirect flow. Usually
        unnecessary: a scheme built via OAuth2Config.security_scheme()
        carries its config and is picked up automatically; pass
        oauth= when the scheme was declared separately.
        prefix (alias root_path): mount every route — user, static,
        health/readiness, websocket, SSE, /openapi.json, /docs,
        /redoc — under this path prefix, e.g. App(prefix="/custom")
        serves /custom/... only (unprefixed paths 404). Trailing
        slash is normalized away; "" (default) is unchanged. For a
        reverse proxy that does NOT strip the mount path. The
        X-Forwarded-Prefix header is deliberately NOT respected:
        routing is registered statically on both engines, so set
        prefix= to match the proxy mount instead of trusting a
        per-request header. OpenAPI paths stay relative and
        servers=[{"url": prefix}] carries the mount (Swagger/ReDoc
        fetch the prefixed schema URL)."""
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
        self.prefix = _normalize_prefix(prefix, root_path)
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
        if isinstance(max_body, str):
            from .files import parse_size
            max_body = parse_size(max_body)
        self.max_body = max_body
        self._cors: CORSConfig | None = cors_from_arg(cors)
        self.problem_details = problem_details
        if request_timeout is not None and request_timeout <= 0:
            raise ValueError("request_timeout must be > 0")
        self.request_timeout = request_timeout
        if shutdown_timeout < 0:
            raise ValueError("shutdown_timeout must be >= 0")
        self.shutdown_timeout = shutdown_timeout
        if shutdown_delay < 0:
            raise ValueError("shutdown_delay must be >= 0")
        self.shutdown_delay = shutdown_delay
        self._lifespan = lifespan
        self._lifespan_cm: Any = None
        self.state: dict[str, Any] = {}
        self._templates: Any = None
        if templates is not None:
            self.set_templates(templates)
        if isinstance(proxy_headers, bool):
            self._proxy_hops = 1 if proxy_headers else 0
        elif isinstance(proxy_headers, int) and proxy_headers >= 0:
            self._proxy_hops = proxy_headers
        else:
            raise ValueError(
                "proxy_headers must be a bool or a non-negative int "
                f"(trusted hops): {proxy_headers!r}")
        self.health_routes = health_routes
        if idle_timeout <= 0:
            raise ValueError("idle_timeout must be > 0")
        self.idle_timeout = idle_timeout
        self._security_schemes: dict[str, SecurityScheme] = {}
        self._global_security = security
        self.oauth = oauth
        self._readiness_checks: list[tuple[str, Callable[..., Any], float]] = []
        self._shutdown_hooks: list[Callable[..., Any]] = []
        self._shutting_down = False
        self._shutdown_done = False
        self._framework_routes_installed = False
        self._async_server: Any = None
        self._active_ws: set[Any] = set()
        self._factory_plans: dict[int, tuple[_ParamPlan, ...]] = {}
        self.providers.param_resolver = self._resolve_factory_kwargs
        self.debug = debug
        self._middleware: list[Callable[..., Any]] = []
        self._outer_middleware: list[Callable[..., Any]] = []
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

        # Env-wise config: env= arg > DARTER_ENV > APP_ENV (resolve_env).
        # With an env selected the env file is required and deep-merged
        # over the optional base file; DARTER_* overrides land on top.
        # Without one, config= behaves exactly as it always has.
        self.env: str | None = resolve_env(env)
        self.config: Any = None
        config_path = os.fspath(config) if isinstance(
            config, (str, os.PathLike)) else None
        if isinstance(config, dict):
            # A dict is already the config: env only labels it, no file
            # search (pass a path or no config for file conventions).
            raw = apply_env_overrides(config)
        elif config_path is not None and self.env is None \
                and "{env}" not in config_path:
            raw = apply_env_overrides(load_config(config_path))
        elif config is not None and config_path is None:
            raise TypeError("config must be a path or a dict")
        elif config_path is not None or self.env is not None:
            raw = apply_env_overrides(load_env_config(config_path, self.env))
        else:
            raw = None
        if raw is not None:
            if self.env is not None:
                # Mirror the selection into the tree, after overrides, so
                # app.config.env always agrees with app.env even when the
                # env came from the argument and DARTER_ENV says otherwise.
                raw["env"] = self.env
            elif isinstance(raw, dict) and isinstance(raw.get("env"), str) \
                    and raw["env"].strip():
                # No env selected: an "env" key in the config labels
                # app.env but never triggers an env-file load.
                self.env = raw["env"].strip().lower()
                raw["env"] = self.env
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
    def _prefixed(self, path: str) -> str:
        if not self.prefix:
            return path
        if path == "/":
            return self.prefix + "/"
        return self.prefix + path

    def _add(self, path: str, methods: Sequence[str], handler: Callable[..., Any],
             **opts: Any) -> Route:
        if "types" in opts:
            opts["allowed_types"] = opts.pop("types")
        if opts.get("max_size") is not None:
            from .files import parse_size
            opts["max_size"] = parse_size(opts["max_size"])
        if opts.get("max_body") is not None:
            from .files import parse_size
            opts["max_body"] = parse_size(opts["max_body"])
        if opts.get("timeout") is not None and opts["timeout"] <= 0:
            raise ValueError("route timeout must be > 0")
        plan = _build_call_plan(handler)  # once, not per request
        tags = opts.pop("tags", None)
        summary = opts.pop("summary", None)
        status_code = opts.pop("status_code", None)
        already_prefixed = opts.pop("_already_prefixed", False)
        full_path = path if already_prefixed else self._prefixed(path)
        paths = [full_path]
        if self.prefix and path == "/" and not already_prefixed:
            paths.append(self.prefix)  # /custom alias for /custom/
        route: Route | None = None
        for route_path in paths:
            for method in methods:
                route = self.router.add(route_path, method, handler, **opts)
                route.call_plan = plan
                route.tags = list(tags) if tags else None
                route.summary = summary
                route.status_code = status_code
                route.fast_sync = _is_fast_sync(handler, plan, opts) and \
                    self.request_timeout is None \
                    and self._global_security is None
                route.sync_drive = route.fast_sync or _is_sync_drive(handler, plan)
                if route_path == self.prefix and path == "/":
                    route.name = "__prefix_root_alias__"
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
        route = self.router.add(self._prefixed(path), method, None,
                                static=static)
        if self.prefix and path == "/":
            alias = self.router.add(self.prefix, method, None,
                                    static=static)
            alias.name = "__prefix_root_alias__"
        return route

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

    def static_files(self, path: str, directory: str | os.PathLike[str],
                     *, index: str | None = "index.html",
                     cache_control: str | None = "public, max-age=3600",
                     follow_symlinks: bool = False) -> Route:
        """Serve a directory of static files under a mount path:

            app.static_files("/static", "static/")

        Nested paths work (catch-all route, both engines); the mount
        root and directories serve ``index`` when present (no listing
        otherwise). Path traversal (``..``, encoded or not) and, unless
        ``follow_symlinks``, symlinks escaping the directory are 404.
        Responses carry ETag/Last-Modified/Cache-Control, honor
        If-None-Match/If-Modified-Since (304), single Range (206) and
        If-Range. This is a normal handler route (middleware, auth and
        gzip apply), not the prebuilt-bytes fast path of static_route:
        files are streamed from disk per request. HEAD works via the
        GET fallback. The directory must exist at registration."""
        if not path.startswith("/") or "{" in path or "}" in path:
            raise ValueError(
                f"static_files path must be a literal mount: {path!r}")
        mount = path.rstrip("/")  # "" for root mount "/"
        root = os.path.realpath(os.fspath(directory))
        if not os.path.isdir(root):
            raise ValueError(
                f"static_files directory does not exist: {directory!r}")

        async def serve_static(request: Request,
                               file_path: str = "") -> Response:
            from email.utils import formatdate, parsedate_to_datetime

            from .errors import NotFound
            from .files import send_file

            parts = []
            for part in file_path.split("/"):
                if part in ("", "."):
                    continue
                if part == ".." or "\x00" in part:
                    raise NotFound()
                parts.append(part)
            candidate = os.path.join(root, *parts) if parts else root
            real = os.path.realpath(candidate)
            if not follow_symlinks and os.path.commonpath(
                    [real, root]) != root:
                raise NotFound()
            try:
                stat = await asyncio.to_thread(os.stat, real)
            except OSError:
                raise NotFound() from None
            import stat as stat_module

            if stat_module.S_ISDIR(stat.st_mode):
                if not index:
                    raise NotFound()
                real = os.path.realpath(os.path.join(real, index))
                if not follow_symlinks and os.path.commonpath(
                        [real, root]) != root:
                    raise NotFound()
                try:
                    stat = await asyncio.to_thread(os.stat, real)
                except OSError:
                    raise NotFound() from None
            if not stat_module.S_ISREG(stat.st_mode):
                raise NotFound()
            etag = f'"{stat.st_mtime_ns:x}-{stat.st_size:x}"'
            last_modified = formatdate(stat.st_mtime, usegmt=True)
            headers: dict[str, str] = {"etag": etag,
                                       "last-modified": last_modified}
            if cache_control is not None:
                headers["cache-control"] = cache_control
            if_none_match = request.headers.get("if-none-match")
            if if_none_match is not None:
                candidates = [value.strip().removeprefix("W/")
                              for value in if_none_match.split(",")]
                if "*" in candidates or etag in candidates:
                    return Response.empty(304, headers=headers)
            else:
                if_modified_since = request.headers.get(
                    "if-modified-since")
                if if_modified_since:
                    try:
                        since = parsedate_to_datetime(if_modified_since)
                    except (TypeError, ValueError):
                        since = None
                    if since is not None and int(stat.st_mtime) <= \
                            int(since.timestamp()):
                        return Response.empty(304, headers=headers)
            if_range = request.headers.get("if-range")
            honor_range = if_range is None or \
                if_range.strip().removeprefix("W/") in (etag, last_modified)
            return await send_file(request, real, headers=headers,
                                   honor_range=honor_range)

        route = self._add(f"{mount}/{{file_path:path}}", ("GET",),
                          serve_static, tags=["static"],
                          summary=f"Static files from {directory}")
        route.fast_sync = False
        return route

    def websocket(self, path: str, **opts: Any) -> Callable[..., Any]:
        def decorator(handler: Callable[..., Any]) -> Callable[..., Any]:
            self.router.add(self._prefixed(path), "GET", handler,
                            websocket=True, **opts)
            return handler
        return decorator

    def middleware(self, handler: Callable[..., Any]) -> Callable[..., Any]:
        """Inner middleware: wraps the handler only (outermost first).
        Error responses mapped outside it are not covered; built-ins
        prefer add_middleware/add_request_id/add_gzip/add_rate_limit."""
        self._middleware.append(handler)
        return handler

    def add_middleware(self, middleware: Callable[..., Any]) -> Any:
        """Outer middleware: wraps the whole dispatch including error
        mapping (validation/auth/handler errors), outermost first in
        registration order. Applies to dispatched HTTP routes; not
        websockets, static fast-path routes, or router 404/405."""
        self._outer_middleware.append(middleware)
        return middleware

    def add_request_id(self, **kwargs: Any) -> Any:
        """Honor/generate X-Request-ID, bind log context. Add first."""
        from .middleware import RequestIdMiddleware

        return self.add_middleware(RequestIdMiddleware(**kwargs))

    def add_gzip(self, minimum_size: int = 500, **kwargs: Any) -> Any:
        """Gzip compressible responses >= minimum_size bytes."""
        from .middleware import GZipMiddleware

        return self.add_middleware(
            GZipMiddleware(minimum_size, **kwargs))

    def add_rate_limit(self, limit: int, window: float = 60.0,
                       **kwargs: Any) -> Any:
        """Per-worker in-memory token bucket: limit/window per key
        (default client IP); 429 problem + Retry-After over limit."""
        from .middleware import RateLimitMiddleware

        return self.add_middleware(
            RateLimitMiddleware(limit, window, **kwargs))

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

    def on_startup(self, handler: Callable[..., Any]) -> Callable[..., Any]:
        """Register a startup hook (sync or async). Runs after the
        lifespan context is entered, before the server accepts
        connections; a raising hook aborts startup (lifespan is exited
        with the error, later hooks do not run, nothing binds).
        Alias of on_start."""
        return self.on_start(handler)

    def on_shutdown(self, handler: Callable[..., Any]) -> Callable[..., Any]:
        """Register a shutdown hook (sync or async). Runs on graceful
        shutdown after in-flight requests drain, before app-scoped DI
        teardown."""
        self._shutdown_hooks.append(handler)
        return handler

    def add_cors(self, origins: Any = "*", **kwargs: Any) -> CORSConfig:
        """Enable CORS: app.add_cors(origins=["https://example.com"],
        credentials=True, expose_headers=["x-total"], max_age=3600).
        Call before run()/serve()."""
        self._cors = _make_cors(origins, **kwargs)
        return self._cors

    def add_security_scheme(self, name: str,
                            scheme: SecurityScheme) -> SecurityScheme:
        """Declare an OpenAPI security scheme (darter.api_key /
        bearer / oauth2). Require it per route with security="name"
        or globally with App(security="name"). Enforcement happens
        only when the scheme carries a verify callable."""
        if not isinstance(scheme, SecurityScheme):
            raise TypeError(
                "scheme must come from darter.api_key/bearer/oauth2")
        self._security_schemes[name] = scheme
        return scheme

    def mount_admin(self, path: str = "/admin", **kwargs: Any) -> Any:
        """Mount the read-only admin page (darter.admin): HTML/JSON
        snapshot of routes/workers/shedder + your providers=.
        Deny-by-default: no token (token= or DARTER_ADMIN_TOKEN env)
        means every request 404s. Returns the handler."""
        from .admin import mount_admin

        return mount_admin(self, path=path, **kwargs)

    def add_readiness_check(self, name: str, check: Callable[..., Any],
                            *, timeout: float = 2.0) -> Callable[..., Any]:
        """Register a /readyz check: sync/async callable returning
        truthy/None when ready, falsy or raising when not. The
        /readyz route is installed automatically at serve time
        (unless you registered your own). Liveness stays the static
        /healthz fast path; readiness is never cached."""
        self._readiness_checks.append((name, check, timeout))
        return check

    def set_templates(self, engine: Any) -> Any:
        """Set the template engine: a directory (Jinja2 if installed,
        optional 'templates' extra), a Jinja2 Environment, an object
        with render(name, context), or a callable(name, context)."""
        from .templates import Templates

        self._templates = Templates(engine)
        return self._templates

    def render(self, name: str, context: dict[str, Any] | None = None,
               *, request: Request | None = None, status: int = 200,
               headers: dict[str, str] | None = None,
               background: Any = None) -> Response:
        """Render a template to an HTML response:
        ``return app.render("index.html", {"user": u}, request=request)``.
        The request is added to the context as ``request`` when given
        and not already present. Synchronous render."""
        if self._templates is None:
            raise RuntimeError(
                "no templates configured: pass App(templates=...) or "
                "call app.set_templates(...) first")
        ctx = dict(context or {})
        if request is not None:
            ctx.setdefault("request", request)
        html = self._templates.render(name, ctx)
        return Response.html(html, status=status, headers=headers,
                             background=background)

    def ready_route(self, path: str = "/readyz") -> Route:
        """Explicit readiness route (same handler auto-installed when
        checks are registered)."""
        return self._add(path, ("GET",), self._readyz_handler,
                         tags=["health"], summary="Readiness probe")

    async def _readyz_handler(self, request: Request) -> Response:
        checks: dict[str, str] = {}
        ready = not self._shutting_down
        if self._shutting_down:
            checks["shutdown"] = "draining"
        for name, check, timeout in self._readiness_checks:
            try:
                result = check()
                if inspect.isawaitable(result):
                    result = await asyncio.wait_for(result, timeout)
                ok = result is not False
                checks[name] = "ok" if ok else "not ready"
            except Exception as exc:  # noqa: BLE001 - check boundary
                ok = False
                checks[name] = f"error: {type(exc).__name__}: {exc}"
            ready = ready and ok
        return Response.json(
            {"status": "ready" if ready else "not_ready",
             "checks": checks},
            status=200 if ready else 503)

    def _install_framework_routes(self) -> None:
        """Auto /readyz (when checks exist) + CORS preflight OPTIONS
        routes, registered before serving so both engines route them
        identically (the Rust core would otherwise answer OPTIONS
        itself, bypassing CORS). A user route on the same path wins."""
        if self._framework_routes_installed:
            return
        self._framework_routes_installed = True
        existing = {(route.method, route.path)
                    for route in self.router.routes}
        if self.health_routes:
            # Zero-config ALB/container probes: /healthz is static
            # liveness (fast path, stays 200 while draining), /readyz
            # is dynamic readiness (checks + shutdown flip). A user
            # route on either path wins.
            healthz = self._prefixed("/healthz")
            if ("GET", healthz) not in existing:
                self.health_route()
                existing.add(("GET", healthz))
            readyz = self._prefixed("/readyz")
            if ("GET", readyz) not in existing:
                self.ready_route()
                existing.add(("GET", readyz))
        if self._cors is not None:
            paths = {route.path for route in self.router.routes
                     if not route.websocket}
            for path in sorted(paths):
                if ("OPTIONS", path) in existing:
                    continue

                async def options_handler(request: Request) -> Response:
                    allowed = sorted({
                        route.method for route in self.router.routes
                        if route.path == request.path
                        and not route.websocket})
                    return Response.empty(
                        200, headers={"allow": ", ".join(allowed)})

                route = self._add(path, ("OPTIONS",), options_handler,
                                  name="__cors_options__",
                                  _already_prefixed=True)
                route.fast_sync = False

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

    def background(self, task: Any, *args: Any, **kwargs: Any) -> Any:
        """Schedule background work right now (not after a response):
        app.background(fn, *args) for a sync/async callable, or pass a
        BackgroundTask/BackgroundTasks/coroutine. Like spawn(), errors
        are logged; returns the Task/Future. For after-response work
        use the BackgroundTasks handler parameter or
        Response(background=...)."""
        tasks: BackgroundTasks | None
        if args or kwargs:
            tasks = BackgroundTasks([BackgroundTask(task, *args, **kwargs)])
        else:
            tasks = as_background_tasks(task)
        assert tasks is not None
        return self.spawn(tasks.run_all(self.logger))

    def _schedule_background(self, response: Response) -> None:
        """Run response.background once, after the response. Called by
        the engines at their send points (see darter.background)."""
        tasks = response.background
        if tasks and not response._background_scheduled:
            response._background_scheduled = True
            self.spawn(tasks.run_all(self.logger))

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

    def translate_error(self, exc: BaseException,
                        request: Request | None = None) -> Response:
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
            return default_error_handler(
                exc, problem=self.problem_details,
                instance=request.path if request is not None else None)
        raise exc

    async def translate_error_async(self, exc: BaseException,
                                    request: Request | None = None,
                                    ) -> Response:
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
            return default_error_handler(
                exc, problem=self.problem_details,
                instance=request.path if request is not None else None)
        raise exc

    # Backwards-compatible private name.
    _error_to_response = translate_error_async

    def _problem_500(self, request: Request | None = None) -> Response:
        return error_response(
            500, "Internal Server Error", problem=self.problem_details,
            instance=request.path if request is not None else None)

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

    def _request_id(self, request: Request) -> str:
        request_id = request.state.get("request_id")
        if not request_id:
            request_id = _next_request_id()
            request.state["request_id"] = request_id
        return str(request_id)

    def _bound_logger(self, request: Request) -> Logger:
        return self.logger.bind(request_id=self._request_id(request),
                                method=request.method, path=request.path)

    async def _dispatch_http(self, request: Request, route: Route) -> Response:
        # Route pattern (not the concrete path) for outer middleware,
        # audit logs and metrics: request.state["route_path"].
        request.state["route_path"] = route.path
        if not self._outer_middleware:
            return await self._dispatch_http_core(request, route)

        async def terminal() -> Response:
            return await self._dispatch_http_core(request, route)

        chain = _make_chain(request, terminal, {}, self._outer_middleware)
        return await chain()  # type: ignore[no-any-return]

    async def _dispatch_http_core(self, request: Request,
                                  route: Route) -> Response:
        # Bind request context: every log line in this flow (handler,
        # DI, spawn, upstream) carries request_id/method/path.
        # Fresh context per request (sync-drive reuses tokio threads,
        # so never inherit a previous request's bound fields).
        from .logs import set_request_context

        set_request_context(self._request_id(request),
                            request.method, request.path)
        assert route.handler is not None  # static routes handled in dispatch
        bound = self._bound_logger(request) if self._access_log_sampled() else None
        started = time.monotonic() if bound is not None else 0.0
        ctx = DIContext(request, route)
        ctx.background_tasks = BackgroundTasks()
        response: Response
        produced = False
        try:
            timeout = route.timeout if route.timeout is not None \
                else self.request_timeout
            inner = self._dispatch_http_inner(request, route, ctx, timeout)
            if timeout is not None:
                try:
                    response = await asyncio.wait_for(inner, timeout)
                except asyncio.TimeoutError as exc:
                    raise GatewayTimeout(
                        f"handler timed out after {timeout:g}s") from exc
            else:
                response = await inner
            produced = True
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
                    await self._close_ctx(ctx, bound, request)
                    raise
                response = self._problem_500(request)
        injected = ctx.background_tasks if produced else None
        if injected:
            if response.background:
                merged = BackgroundTasks()
                merged.tasks = list(injected.tasks) + \
                    list(response.background.tasks)
                response.background = merged
            else:
                response.background = injected
        if self._cors is not None and not is_preflight(request):
            apply_cors(self._cors, request, response)
        if bound is not None:
            bound.info("request", status=response.status,
                       duration_ms=round((time.monotonic() - started) * 1000, 2))
        if response._stream is not None and ctx.teardowns:
            # Dependencies live until the stream is exhausted (SSE
            # handlers may use them while producing events).
            response._stream = self._stream_with_teardown(
                response._stream, ctx, bound, request)
            response.stream = response._stream  # type: ignore[method-assign]
        else:
            await self._close_ctx(ctx, bound, request)
        return response

    async def _close_ctx(self, ctx: DIContext, bound: Logger | None,
                         request: Request) -> None:
        try:
            await ctx.aclose()
        except Exception as exc:  # noqa: BLE001 - teardown boundary
            (bound or self._bound_logger(request)).error(
                "dependency_teardown_failed",
                error=f"{type(exc).__name__}: {exc}")

    async def _stream_with_teardown(self, stream: Any, ctx: DIContext,
                                    bound: Logger | None,
                                    request: Request) -> Any:
        try:
            async for chunk in stream:
                yield chunk
        finally:
            await self._close_ctx(ctx, bound, request)

    async def _dispatch_http_inner(self, request: Request, route: Route,
                                   ctx: DIContext,
                                   timeout: float | None) -> Response:
        if self._cors is not None and is_preflight(request):
            return preflight_response(self._cors, request)
        self._check_body_limit(request, route)
        self._check_upload(request, route)
        await self._enforce_security(request, route)
        assert route.handler is not None
        kwargs = await self._build_kwargs(request, route, ctx)
        if self._middleware:
            response = await _make_chain(
                request, route.handler, kwargs, self._middleware)()
        elif timeout is not None and not inspect.iscoroutinefunction(
                route.handler):
            # A sync handler would block the loop and wait_for could
            # never fire; run it in a thread so the 504 is real. The
            # thread itself cannot be killed if it overruns.
            response = await asyncio.to_thread(route.handler, **kwargs)
            if inspect.isawaitable(response):
                response = await response
        else:
            response = route.handler(**kwargs)
            if inspect.isawaitable(response):
                response = await response
        if not isinstance(response, Response):
            response = self._coerce_response(response)
        return response

    def effective_max_body(self, route: Route) -> int:
        """Per-route cap (max_body=, else legacy max_size=) wins over
        the app-global cap, in either direction."""
        if route.max_body is not None:
            return route.max_body
        if route.max_size is not None:
            return route.max_size
        return self.max_body

    def _check_body_limit(self, request: Request, route: Route) -> None:
        if request._body_reader is not None:
            return  # streaming: the body reader enforces the same cap
        cap = self.effective_max_body(route)
        if request._body is not None:
            size = len(request._body)
        else:
            # Rust engine, body not materialized: the core already
            # enforced the largest route cap; use Content-Length so a
            # smaller per-route cap is checked without copying the
            # body out of Rust. Chunked bodies have no length header
            # and fall back to measuring the buffered body.
            length = request.headers.get("content-length")
            if length is not None and length.strip().isdigit():
                size = int(length)
            elif request.method in ("GET", "HEAD", "DELETE", "OPTIONS"):
                return  # no body expected; core cap already applied
            else:
                size = len(request.body)
        if size > cap:
            raise PayloadTooLarge(f"request body exceeds {cap} bytes")

    async def _enforce_security(self, request: Request, route: Route) -> None:
        spec = route.security if route.security is not None \
            else self._global_security
        for name, scopes in normalize_security(spec):
            scheme = self._security_schemes.get(name)
            if scheme is None:
                raise RuntimeError(
                    f"route {route.method} {route.path} requires unknown "
                    f"security scheme {name!r}; call add_security_scheme")
            await scheme.enforce(request, name, scopes)

    async def _map_error(self, request: Request, bound: Logger | None,
                         exc: BaseException) -> Response:
        """translate_error_async, with a failing error handler becoming a
        logged 500 instead of escaping dispatch."""
        try:
            return await self.translate_error_async(exc, request)
        except Exception as handler_exc:  # error-handler boundary
            (bound or self._bound_logger(request)).error(
                "error_handler_failed",
                error=f"{type(handler_exc).__name__}: {handler_exc}")
            if self.debug:
                raise
            return self._problem_500(request)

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

    async def _resolve_factory_kwargs(self, factory: Callable[..., Any],
                                      ctx: DIContext) -> dict[str, Any]:
        """Nested DI: a factory's own parameters resolve exactly like
        handler parameters (Request, Depends, providers, header/cookie/
        query/path params)."""
        plan = self._factory_plans.get(id(factory))
        if plan is None:
            plan = _build_call_plan(factory)
            self._factory_plans[id(factory)] = plan
        assert ctx.request is not None and ctx.route is not None
        return await self._build_kwargs(ctx.request, ctx.route, ctx,
                                        plan=plan)

    async def _build_kwargs(self, request: Request, route: Route,
                            ctx: DIContext | None = None,
                            plan: tuple[_ParamPlan, ...] | None = None,
                            ) -> dict[str, Any]:
        """Fill handler/factory arguments from a cached call plan.

        Per parameter, in order: Header/Cookie/Query marker, path
        capture, Request injection, DI marker, body model,
        provider-by-type, query value, default."""
        if plan is None:
            plan = route.call_plan
            if plan is None:
                assert route.handler is not None
                # Route added directly via app.router.add(), bypassing _add.
                plan = _build_call_plan(route.handler)
                route.call_plan = plan
        if ctx is None:
            ctx = DIContext(request, route)
        kwargs: dict[str, Any] = {}
        # No bridge params conversion for param-less routes.
        path_params = request.path_params if route.params else {}
        for param in plan:
            name = param.name
            if param.annotation is BackgroundTasks or \
                    param.annotation == "BackgroundTasks":
                if ctx.background_tasks is None:
                    ctx.background_tasks = BackgroundTasks()
                kwargs[name] = ctx.background_tasks
                continue
            if param.param_marker is not None:
                kwargs[name] = self._param_marker_value(request, param)
                continue
            if name in path_params:
                kwargs[name] = convert_param(path_params[name], param.annotation)
                continue
            if param.is_request:
                kwargs[name] = request
                continue
            if param.marker is not None:
                if param.marker.is_factory:
                    kwargs[name] = await self.providers.resolve_factory(
                        param.marker.type_, ctx)
                elif param.marker.lazy:
                    kwargs[name] = self.providers.lazy(param.marker.type_, ctx)
                elif self.providers.knows(param.marker.type_):
                    kwargs[name] = await self.providers.resolve(
                        param.marker.type_, ctx)
                else:
                    # Depends(SomeClass) with no provider: construct it
                    # per request (cached within the request).
                    kwargs[name] = await self.providers.resolve_factory(
                        param.marker.type_, ctx)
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
                kwargs[name] = await self.providers.resolve(provider_type, ctx)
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
            raise ValidationError(
                f"missing parameter: {name}",
                errors=[{"loc": ["query", name],
                         "msg": "field required", "type": "missing"}])
        return kwargs

    def _param_marker_value(self, request: Request,
                            param: _ParamPlan) -> Any:
        """Header()/Cookie()/Query() value: convert, default, or 422."""
        marker = param.param_marker
        assert marker is not None
        wire = marker.wire_name(param.name)
        if marker.source == "header":
            raw = request.headers.get(wire)
        elif marker.source == "cookie":
            raw = request.cookies.get(wire)
        else:
            raw = request.query.get(wire)
        if raw is None:
            if not marker.required:
                return marker.default
            if param.default is not inspect.Parameter.empty and \
                    not isinstance(param.default, ParamMarker):
                return param.default
            if _annotation_allows_none(param.annotation):
                return None
            raise ValidationError(
                f"missing {marker.source} parameter: {wire}",
                errors=[{"loc": [marker.source, wire],
                         "msg": "field required", "type": "missing"}])
        try:
            return _convert_marker_value(raw, param.annotation)
        except BadRequest as exc:
            raise ValidationError(
                f"invalid {marker.source} parameter {wire}: {raw!r}",
                errors=[{"loc": [marker.source, wire],
                         "msg": f"invalid value: {raw!r}",
                         "type": "value_error"}]) from exc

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
        # Typed response class: dataclass / msgspec Struct / pydantic model
        import dataclasses as _dc
        if _dc.is_dataclass(value) and not isinstance(value, type):
            return Response.json(_dc.asdict(value))
        if type(value).__module__.startswith("msgspec") or hasattr(
                type(value), "__struct_fields__"):
            try:
                import msgspec as _ms
                return Response.json(_ms.to_builtins(value))
            except Exception:
                pass
        if hasattr(value, "model_dump"):
            return Response.json(value.model_dump(mode="json"))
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
        request.state["route_path"] = route.path
        try:
            await self._enforce_security(request, route)
        except HTTPError as exc:
            response = await self.translate_error_async(exc, request)
            body = response.body or b""
            head = [f"HTTP/1.1 {response.status} Unauthorized\r\n",
                    f"content-length: {len(body)}\r\n",
                    "connection: close\r\n"]
            head += [f"{k}: {v}\r\n" for k, v in response.headers]
            writer.write(("".join(head) + "\r\n").encode() + body)
            with contextlib.suppress(Exception):
                await writer.drain()
            return
        from .websocket import WebSocket
        ws = WebSocket(reader, writer, request)
        try:
            await ws.accept()
        except (ValueError, ConnectionError):
            return
        facade = WsFacade(ws, self)
        self._active_ws.add(facade)
        assert route.handler is not None
        try:
            result = route.handler(request, facade)
            if inspect.isawaitable(result):
                await result
        except (ConnectionError, asyncio.IncompleteReadError):
            pass  # client disconnected; nothing useful left to send
        finally:
            facade._cleanup()
            self._active_ws.discard(facade)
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
                self._prefixed(path), "GET", endpoint,
                **{k: v for k, v in opts.items()
                   if k in ("stream_body", "timeout", "security",
                            "max_body")})
            route.tags = list(opts["tags"]) if opts.get("tags") else None
            route.summary = opts.get("summary")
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
        from .openapi import oauth2_redirect_html, redoc_html, swagger_html

        existing = {route.path for route in self.router.routes}
        schema_url = self._prefixed(self.openapi_path)
        if schema_url not in existing:
            self.static_route(self.openapi_path, self.openapi_schema())
        # OAuth2 Authorize redirect: PKCE config from App(oauth=...) or
        # from a scheme built by OAuth2Config.security_scheme(); the
        # redirect page is served whenever an oauth2 scheme exists so
        # the flow can complete (register <origin><docs>/oauth2-redirect
        # with the provider).
        oauth = self.oauth
        has_oauth2 = oauth is not None
        for scheme in self._security_schemes.values():
            if scheme.kind == "oauth2":
                has_oauth2 = True
                if oauth is None:
                    oauth = scheme.oauth_config
        redirect_path = None
        if has_oauth2 and self.docs_path:
            redirect_path = self.docs_path.rstrip("/") + "/oauth2-redirect"
            if self._prefixed(redirect_path) not in existing:
                self.static_route(
                    redirect_path, oauth2_redirect_html(),
                    content_type="text/html; charset=utf-8")
        if self._prefixed(self.docs_path) not in existing:
            self.static_route(
                self.docs_path,
                swagger_html(
                    schema_url, self.title, oauth=oauth,
                    oauth_redirect_path=(self._prefixed(redirect_path)
                                         if redirect_path else None)),
                content_type="text/html; charset=utf-8")
        if self.redoc_path and self._prefixed(self.redoc_path) not in existing:
            self.static_route(
                self.redoc_path,
                redoc_html(schema_url, self.title),
                content_type="text/html; charset=utf-8")

    # -- running ------------------------------------------------------------
    def has_rust_core(self) -> bool:
        return rust_core is not None

    async def serve(self, host: str = "127.0.0.1", port: int = 8000,
                    *, reuse_port: bool = False) -> Any:
        """Pure-Python engine serve (also used by tests)."""
        from .websocket import Rooms
        self._install_framework_routes()
        self._install_openapi()
        self._serving_rust = False
        self._shutting_down = False
        self._shutdown_done = False
        self.rooms = Rooms()
        self._server = HTTPServer(self,
                                  idle_timeout=self.idle_timeout)
        await self._run_startup()
        try:
            server = await self._server.start(host, port,
                                              reuse_port=reuse_port)
        except BaseException:
            # Startup succeeded but binding failed: unwind symmetrically
            # (shutdown hooks, then lifespan exit) instead of leaking
            # lifespan resources.
            await self._run_shutdown_hooks()
            await self._exit_lifespan_logged()
            raise
        self.scheduler.start()
        self._async_server = server
        self.logger.info("listening", host=host, port=port, engine="python")
        return server

    async def shutdown(self, timeout: float | None = None,
                       delay: float | None = None) -> None:
        """Graceful shutdown (Python engine): readiness flips to 503
        first; after ``delay`` seconds (default shutdown_delay, still
        serving so a load balancer can deregister this target) the
        listener closes, websockets get a 1001 close, in-flight
        requests drain for up to ``timeout`` seconds (default
        shutdown_timeout), remaining connections are force-closed,
        then on_shutdown hooks, lifespan exit, and app-scoped DI
        teardown run. Idempotent. On the Rust engine, SIGTERM/SIGINT
        drives the same sequence; hooks/lifespan/teardown run when
        run() returns."""
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self._shutting_down = True
        drain_timeout = self.shutdown_timeout if timeout is None else timeout
        wait = self.shutdown_delay if delay is None else delay
        if wait > 0:
            self.logger.info(
                "shutdown_delay", delay=wait,
                detail="readiness is 503; still serving while the "
                       "load balancer deregisters this target")
            await asyncio.sleep(wait)
        if self._async_server is not None:
            self._async_server.close()
        http_server = self._server
        if http_server is not None and hasattr(http_server, "begin_shutdown"):
            http_server.begin_shutdown()
        for facade in list(self._active_ws):
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    facade.close(1001, "server shutting down"), timeout=2)
        if http_server is not None and hasattr(http_server, "drain"):
            drained = await http_server.drain(drain_timeout)
            if not drained and drain_timeout > 0:
                self.logger.warning(
                    "shutdown_drain_timeout", timeout=drain_timeout,
                    detail="force-closing remaining connections")
            http_server.close_connections()
        if self._async_server is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    self._async_server.wait_closed(), timeout=5)
        await self._run_shutdown_hooks()
        await self._exit_lifespan_logged()
        with contextlib.suppress(Exception):
            await self.scheduler.stop()
        await self.providers.aclose_app()
        self.logger.flush()

    async def _run_shutdown_hooks(self) -> None:
        for hook in self._shutdown_hooks:
            try:
                value = hook()
                if inspect.isawaitable(value):
                    await value
            except Exception as exc:  # noqa: BLE001 - hook boundary
                self.logger.error(
                    "shutdown_hook_failed",
                    error=f"{type(exc).__name__}: {exc}")

    def _run_shutdown_sync(self) -> None:
        """Hooks + lifespan exit + app DI teardown after the Rust core
        returns. Runs on the background handler loop — the same loop
        the lifespan was entered on and handlers ran on — so lifespan
        resources bound to that loop close cleanly."""
        self._shutting_down = True
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            future = asyncio.run_coroutine_threadsafe(
                self._shutdown_tail(), _bg_loop())
            future.result()
        else:  # pragma: no cover - run() called from async code
            self.logger.warning("shutdown_hooks_skipped",
                                detail="event loop already running")

    async def _shutdown_tail(self) -> None:
        await self._run_shutdown_hooks()
        await self._exit_lifespan_logged()
        with contextlib.suppress(Exception):
            await self.scheduler.stop()
        await self.providers.aclose_app()
        self.logger.flush()

    async def _run_startup(self) -> None:
        """Lifespan enter, then startup hooks (registration order).
        A failing lifespan enter runs no hooks; a failing hook exits
        the lifespan with that error and aborts startup."""
        await self._enter_lifespan()
        try:
            for hook in self._startup:
                value = hook()
                if inspect.isawaitable(value):
                    await value
        except BaseException as exc:
            try:
                await self._exit_lifespan(exc)
            except Exception as exit_exc:  # noqa: BLE001 - unwind boundary
                self.logger.error(
                    "lifespan_exit_failed",
                    error=f"{type(exit_exc).__name__}: {exit_exc}")
            raise

    async def _enter_lifespan(self) -> None:
        if self._lifespan is None or self._lifespan_cm is not None:
            return
        # FastAPI-style lifespan(app); a zero-arg callable also works.
        try:
            params = [p for p in inspect.signature(
                self._lifespan).parameters.values()
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                              inspect.Parameter.POSITIONAL_OR_KEYWORD)]
            takes_app = len(params) >= 1
        except (TypeError, ValueError):
            takes_app = True
        cm = self._lifespan(self) if takes_app else self._lifespan()
        if hasattr(cm, "__aenter__"):
            value = await cm.__aenter__()
        elif hasattr(cm, "__enter__"):
            value = cm.__enter__()
        else:
            raise TypeError(
                "lifespan must return an async context manager "
                f"(got {type(cm).__name__}); decorate it with "
                "@contextlib.asynccontextmanager")
        self._lifespan_cm = cm
        if isinstance(value, dict):
            self.state.update(value)

    async def _exit_lifespan(self, exc: BaseException | None = None) -> None:
        cm, self._lifespan_cm = self._lifespan_cm, None
        if cm is None:
            return
        exc_type = type(exc) if exc is not None else None
        traceback = exc.__traceback__ if exc is not None else None
        if hasattr(cm, "__aexit__"):
            await cm.__aexit__(exc_type, exc, traceback)
        else:
            cm.__exit__(exc_type, exc, traceback)

    async def _exit_lifespan_logged(self) -> None:
        """Shutdown-path lifespan exit: a failure is logged and never
        blocks scheduler stop / DI teardown."""
        try:
            await self._exit_lifespan()
        except Exception as exc:  # noqa: BLE001 - shutdown boundary
            self.logger.error(
                "lifespan_exit_failed",
                error=f"{type(exc).__name__}: {exc}")

    def run(self, host: str = "127.0.0.1", port: int = 8000,
            workers: int = 1) -> None:
        """Runs the app. Uses the Rust core when the wheel is installed;
        otherwise the pure-Python engine. With workers > 1, each worker
        is its own process binding the same port with SO_REUSEPORT (the
        kernel load-balances accepts); workers share nothing, so
        in-process state (rooms, sessions, DI app-scope) is per-worker.
        Worker processes are forked where fork is available; without it
        workers > 1 falls back to one process with a warning.
        DARTER_GC=freeze|tune|off opts into GC tuning (see
        _apply_gc_tuning); unset leaves the collector untouched."""
        if workers < 1:
            raise ValueError("workers must be >= 1")
        _apply_gc_tuning(self.logger)
        if rust_core is not None:
            self._run_rust_workers(host, port, workers)
            return
        children = []
        if workers > 1:
            import multiprocessing
            for _ in range(workers - 1):
                process = multiprocessing.Process(
                    target=self._run_python_sync, args=(host, port, True))
                process.daemon = True
                process.start()
                children.append(process)
        try:
            self._run_python_sync(host, port, workers > 1)
        finally:
            # SIGTERM each worker: it drains like the parent did.
            for process in children:
                if process.is_alive():
                    process.terminate()
            for process in children:
                process.join(timeout=self.shutdown_delay
                                 + self.shutdown_timeout + 5)
                if process.is_alive():  # pragma: no cover - stuck worker
                    process.kill()
                    process.join(timeout=5)

    def _run_python_sync(self, host: str, port: int,
                         reuse_port: bool = False) -> None:
        _apply_gc_tuning(self.logger)  # spawn workers re-enter here
        asyncio.run(self._serve_python(host, port, reuse_port))

    async def _serve_python(self, host: str, port: int,
                            reuse_port: bool = False) -> None:
        server = await self.serve(host, port, reuse_port=reuse_port)
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        import signal
        installed = []
        signals_seen = 0

        def on_signal() -> None:
            nonlocal signals_seen
            signals_seen += 1
            if signals_seen >= 2:
                os._exit(130)  # second signal: stop waiting (ECS kill)
            stop.set()

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, on_signal)
                installed.append(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass  # non-main thread / platform without signal support
        # Do NOT use server.serve_forever(): on Python 3.13 its
        # cancellation handler calls close_clients(), so closing the
        # listener during shutdown() would drop in-flight connections
        # before they drain (empty reply on SIGTERM). start_server()
        # is already serving; just wait for the signal.
        await server.start_serving()
        try:
            await stop.wait()
            self.logger.info("shutdown_signal",
                             detail="draining in-flight requests")
            await self.shutdown()
        finally:
            for sig in installed:
                loop.remove_signal_handler(sig)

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
                process.join(timeout=self.shutdown_delay
                                 + self.shutdown_timeout + 5)
                if process.is_alive():  # pragma: no cover - stuck worker
                    process.kill()
                    process.join(timeout=5)

    def _run_rust(self, host: str, port: int, reuse_port: bool = False) -> None:
        _apply_gc_tuning(self.logger)  # fork workers inherit; guard no-ops
        assert rust_core is not None
        self._install_framework_routes()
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
        # The core buffers bodies before Python sees the route, so its
        # cap is the largest effective route cap; dispatch then
        # enforces each route's own (possibly smaller) cap with 413.
        rust_max_body = max(
            [self.max_body]
            + [self.effective_max_body(route) for route in self.router.routes
               if not route.websocket])
        core_server.configure(
            max_body=rust_max_body, idle_timeout=self.idle_timeout,
            max_connections=self.max_connections, shed_at=self.shed_at,
            queue_timeout=self.queue_timeout,
            shutdown_timeout=self.shutdown_timeout,
            problem_details=self.problem_details)
        if self.scheduler._jobs:
            # scheduled jobs run on the background thread's loop, since the
            # Rust engine owns the main loop
            self.scheduler.start_on(_bg_loop())
        self.logger.info("listening", host=host, port=port, engine="rust")
        # Handlers run on background asyncio loop(s); the Rust bridge
        # schedules each coroutine onto one (into_future needs a loop).
        # SIGTERM/SIGINT: a wakeup-fd watcher thread flips readiness,
        # closes websockets (1001), then core stop() drains in-flight
        # connections for shutdown_timeout before serve() returns.
        watcher = self._install_signal_watcher(core_server)
        try:
            core_server.serve(host, port,
                              event_loops=_bg_loops(self.handler_loops),
                              reuse_port=reuse_port)
        finally:
            if watcher is not None:
                watcher()
            self._run_shutdown_sync()

    def _install_signal_watcher(self, core_server: Any) -> Any:
        """SIGTERM/SIGINT -> graceful Rust shutdown. The main thread
        blocks inside the core (GIL released), so Python signal
        handlers would not run until serve() returned; the wakeup fd
        is written by the C handler immediately and a watcher thread
        drives the sequence. A second signal force-exits. Returns a
        cleanup callable, or None when signals are unavailable
        (non-main thread / platform)."""
        import os
        import signal
        import threading

        if threading.current_thread() is not threading.main_thread() \
                or not hasattr(signal, "set_wakeup_fd"):
            return None
        try:
            read_fd, write_fd = os.pipe()
            os.set_blocking(read_fd, False)
            os.set_blocking(write_fd, False)  # wakeup fd must be non-blocking
            previous_wakeup = signal.set_wakeup_fd(write_fd)
            previous_handlers = {
                sig: signal.signal(sig, lambda *_args: None)
                for sig in (signal.SIGTERM, signal.SIGINT)
            }
        except (ValueError, OSError, RuntimeError):
            return None

        def watch() -> None:
            import select

            signals_seen = 0
            drain_at: float | None = None
            drained = False
            while True:
                wait = 0.5
                if drain_at is not None and not drained:
                    wait = max(0.0, min(wait, drain_at - time.monotonic()))
                try:
                    readable, _, _ = select.select([read_fd], [], [], wait)
                except (OSError, ValueError):
                    return
                if readable:
                    try:
                        data = os.read(read_fd, 64)
                    except BlockingIOError:
                        data = b""
                    except OSError:
                        return
                    if not data:
                        return  # pipe closed: serve() already returned
                    signals_seen += len(data)
                    if signals_seen >= 2:
                        os._exit(130)  # second signal: stop waiting
                    # Readiness flips first; the core keeps serving
                    # during shutdown_delay so the load balancer can
                    # deregister this target before the drain starts.
                    self._shutting_down = True
                    if self.shutdown_delay > 0:
                        self.logger.info(
                            "shutdown_signal", delay=self.shutdown_delay,
                            detail="readiness is 503; draining after "
                                   "shutdown_delay")
                        drain_at = time.monotonic() + self.shutdown_delay
                    else:
                        drain_at = time.monotonic()
                if drain_at is not None and not drained \
                        and time.monotonic() >= drain_at:
                    drained = True
                    self.logger.info(
                        "shutdown_drain",
                        detail="draining in-flight requests")
                    for facade in list(self._active_ws):
                        with contextlib.suppress(Exception):
                            future = asyncio.run_coroutine_threadsafe(
                                facade.close(1001, "server shutting down"),
                                _bg_loop())
                            future.result(timeout=2)
                    core_server.stop()

        thread = threading.Thread(target=watch, daemon=True,
                                  name="darter-signal-watcher")
        thread.start()

        def cleanup() -> None:
            with contextlib.suppress(Exception):
                signal.set_wakeup_fd(previous_wakeup)
            for sig, handler in previous_handlers.items():
                with contextlib.suppress(Exception):
                    signal.signal(sig, handler)
            with contextlib.suppress(OSError):
                os.close(write_fd)
            thread.join(timeout=2)
            with contextlib.suppress(OSError):
                os.close(read_fd)

        return cleanup

    def _run_startup_sync(self) -> None:
        # Rust engine: lifespan + hooks run on the background handler
        # loop (loop 0), the same loop handlers/scheduler use, so
        # lifespan resources live and close on one loop. A startup
        # failure propagates and run() never binds.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            future = asyncio.run_coroutine_threadsafe(
                self._run_startup(), _bg_loop())
            future.result()
        else:  # pragma: no cover - run() called from async code
            self.logger.warning("startup_hooks_skipped",
                                detail="event loop already running")

    # -- rust bridge ---------------------------------------------------------
    def _rust_entry_sync(self, py_request: Any) -> Any:
        """Rust bridge entry: fast-sync and sync-drive routes return a
        PyResponse directly (no handler-loop wakeup); everything else
        returns the coroutine for the bridge to schedule on a handler
        loop. A sync-drive dispatch that suspends anyway returns a
        resume coroutine for the loop (see _resume_dispatch)."""
        route_id = py_request.route_id
        if route_id is not None and 0 <= route_id < len(self.router.routes):
            route = self.router.routes[route_id]
            if not self._middleware and not self._outer_middleware \
                    and self.access_log is False and self._cors is None \
                    and route.security is None \
                    and self._global_security is None \
                    and route.timeout is None \
                    and self.request_timeout is None:
                if route.fast_sync:
                    request = Request._from_rust(py_request)
                    request.app = self
                    try:
                        response = self._dispatch_http_sync(request, route)
                    except Exception as exc:  # noqa: BLE001 - handler boundary
                        response = self._sync_dispatch_failed(exc)
                    self._schedule_background(response)
                    return _rust_response(response)
                if route.sync_drive \
                        and not self._plan_needs_providers(route):
                    request = Request._from_rust(py_request)
                    request.app = self
                    coro = self._dispatch_http(request, route)
                    ctx = contextvars.copy_context()
                    try:
                        yielded = ctx.run(coro.send, None)
                    except StopIteration as done:
                        self._schedule_background(done.value)
                        return _rust_response(done.value)
                    except Exception as exc:  # noqa: BLE001 - handler boundary
                        return _rust_response(
                            self._sync_dispatch_failed(exc))
                    return self._resume_and_respond(coro, yielded, ctx)
        return self._rust_entry(py_request)

    def _sync_dispatch_failed(self, exc: Exception) -> Response:
        self.logger.error(
            "unhandled_error", error=f"{type(exc).__name__}: {exc}")
        if self.debug:
            raise exc
        return self._problem_500(None)

    def _plan_needs_providers(self, route: Route) -> bool:
        """Providers may be registered after the route; if dispatch
        would consult one, keep the request on the handler loop (an
        async factory may need it in its first segment)."""
        for param in route.call_plan or ():
            annotation = param.annotation
            if inspect.isclass(annotation) \
                    and self.providers.knows(annotation):
                return True
            if isinstance(annotation, str) \
                    and self.providers.type_named(annotation) is not None:
                return True
        return False

    async def _resume_and_respond(
            self, coro: Any, yielded: Any,
            ctx: contextvars.Context) -> Any:
        response = await _resume_dispatch(coro, yielded, ctx)
        return _rust_response(response)

    def _dispatch_http_sync(self, request: Request, route: Route) -> Response:
        assert route.handler is not None
        # Fresh context per request (sync-drive reuses tokio threads,
        # so never inherit a previous request's bound fields).
        from .logs import set_request_context

        set_request_context(self._request_id(request),
                            request.method, request.path)
        try:
            self._check_body_limit(request, route)
            kwargs: dict[str, Any] = {}
            path_params = request.path_params if route.params else {}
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
                    raise ValidationError(
                        f"missing parameter: {param.name}",
                        errors=[{"loc": ["query", param.name],
                                 "msg": "field required",
                                 "type": "missing"}])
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
                return self.translate_error(exc, request)
            raise

    async def _rust_entry(self, py_request: Any) -> Any:
        # Rust already routed: route_id + params come over the bridge.
        # Python does not re-route, re-unquote or re-parse here.
        request = Request._from_rust(py_request)
        request.app = self
        route_id = request.route_id
        if route_id is None or not (0 <= route_id < len(self.router.routes)):
            return _rust_response(error_response(
                404, "Not Found", problem=self.problem_details,
                instance=request.path))
        route = self.router.routes[route_id]
        response = await self._dispatch_http(request, route)
        if response._stream is not None and response.background:
            response._stream = self._stream_with_background(
                response._stream, response)
            response.stream = response._stream  # type: ignore[method-assign]
        else:
            self._schedule_background(response)
        return _rust_response(response)

    async def _stream_with_background(self, stream: Any,
                                      response: Response) -> Any:
        try:
            async for chunk in stream:
                yield chunk
        finally:
            self._schedule_background(response)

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
        request.state["route_path"] = route.path
        try:
            await self._enforce_security(request, route)
        except Exception as exc:  # noqa: BLE001 - ws auth boundary
            # The Rust core already upgraded the connection, so a
            # failed check closes with 4401 (private-use code) rather
            # than an HTTP 401; the Python engine rejects pre-upgrade.
            self.logger.info("ws_security_rejected",
                             error=f"{type(exc).__name__}: {exc}")
            with contextlib.suppress(Exception):
                await py_ws.close(4401, "unauthorized")
            return
        facade = WsFacade(py_ws, self, rust=True)
        self._active_ws.add(facade)
        try:
            result = route.handler(request, facade)
            if inspect.isawaitable(result):
                await result
        except (ConnectionError, asyncio.IncompleteReadError):
            pass  # client disconnected (incl. GateClosed); same as Python
        except Exception as exc:  # noqa: BLE001 - websocket handler boundary
            self.logger.error("ws_handler_failed",
                              error=f"{type(exc).__name__}: {exc}")
        finally:
            facade._cleanup()
            self._active_ws.discard(facade)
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
    """The websocket object handlers see. Same API on both engines.

    Reading is arbitrated by a small demand-driven pump: it runs only
    while a ``receive()`` or ``gate()`` is waiting, routes
    ``gate_response`` frames to the matching gate, buffers other
    messages for ``receive()`` in order, and otherwise leaves the
    socket unread (so ``pause()`` backpressure still reaches the
    client; at most one already-in-flight read completes after the
    last waiter goes away). Sends, rooms and broadcasts never touch
    the pump, so they keep flowing while a gate is pending.
    """

    # Normal messages buffered while a gate (but no receive()) is
    # waiting. At the cap the pump stops reading — backpressure —
    # until receive() drains the buffer; a gate response queued
    # behind that flood then waits for the drain (or the timeout).
    _INBOX_MAX = 1024

    def __init__(self, impl: Any, app: App, *, rust: bool = False) -> None:
        self._impl = impl
        self._rust = rust
        self._app = app
        self._rooms: set[str] = set()
        self._inbox: deque[tuple[Any, ...]] = deque()
        self._recv_waiters: deque[asyncio.Future[tuple[Any, ...]]] = deque()
        self._gate_waiters: dict[int, tuple[str, asyncio.Future[Any]]] = {}
        self._gate_seq = 0
        self._pump_task: asyncio.Task[None] | None = None
        self._terminal_close: tuple[Any, ...] | None = None
        self._terminal_exc: BaseException | None = None
        self._close_delivered = False
        self._facade_closed = False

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
        """Next message: ("text", str) | ("binary", bytes) |
        ("pong", bytes) | ("close", code, reason) (3-tuple, once;
        later calls raise ConnectionError). ``gate_response`` frames
        are protocol, never delivered here. Safe to call from another
        task while a gate is pending: the pump routes each frame to
        exactly one of them, in wire order."""
        if self._inbox:
            message = self._inbox.popleft()
            self._ensure_pump()  # a waiting gate may be readable again
            return message
        if self._terminal_close is not None:
            if not self._close_delivered:
                self._close_delivered = True
                return self._terminal_close
            raise ConnectionError("websocket is not open")
        if self._terminal_exc is not None:
            raise self._terminal_exc
        waiter: asyncio.Future[tuple[Any, ...]] = \
            asyncio.get_running_loop().create_future()
        self._recv_waiters.append(waiter)
        self._ensure_pump()
        try:
            return await waiter
        finally:
            with contextlib.suppress(ValueError):
                self._recv_waiters.remove(waiter)

    async def gate(self, name: str, timeout: float | None = None,
                   *, data: Any = None) -> Any:
        """Pause the handler exactly here until the client answers.

        Sends one text frame (JSON)::

            {"type": "gate", "name": <name>, "id": <int>}
            # plus "data": <data>       when data is not None
            # plus "timeout": <seconds> when timeout is not None

        and blocks until the client sends a text frame::

            {"type": "gate_response", "name": <name>, "id": <id>,
             "value": <anything JSON>}

        whose ``value`` is returned here (``"action"`` is accepted as
        an alias when ``value`` is absent; neither present returns
        None). ``id`` is a per-connection sequence number: clients
        should echo it, which makes sequential gates reusing ``name``
        unambiguous and late responses to a timed-out gate harmless.
        A response without ``id`` matches the oldest pending gate of
        that name. Unknown, mismatched or late ``gate_response``
        frames are dropped, never delivered to ``receive()`` — the
        ``gate``/``gate_response`` types are reserved.

        Semantics:

        - ``timeout`` (seconds, > 0) expires -> raises
          ``darter.GateTimeout`` (a ``TimeoutError``); the waiter is
          deregistered first, so nothing leaks and a later response
          is ignored.
        - Client disconnects / connection closes while waiting (or
          gate is called after close) -> raises ``darter.GateClosed``
          (a ``ConnectionError``) carrying the close code/reason.
        - Cancelling the handler task propagates ``CancelledError``
          and deregisters the waiter the same way.
        - Sequential gates (including reusing ``name``) are the
          intended use; concurrent gates from several tasks also
          work, each routed by ``id``/``name``.
        - Normal messages arriving while gated are buffered in order
          for the next ``receive()`` (bounded; see ``_INBOX_MAX``),
          and ``receive()`` in another task keeps working.
        - While ``pause()``d the socket is not read, so a response
          cannot arrive until ``unpause()``; the timeout still fires.
          Sends and room broadcasts keep flowing either way.
        """
        if not isinstance(name, str) or not name:
            raise ValueError("gate name must be a non-empty string")
        if timeout is not None and (
                isinstance(timeout, bool)
                or not isinstance(timeout, (int, float)) or timeout <= 0):
            raise ValueError("gate timeout must be None or a positive number")
        if self._terminal_close is not None or self._terminal_exc is not None \
                or self._facade_closed:
            raise self._gate_closed_error(name)
        self._gate_seq += 1
        gate_id = self._gate_seq
        frame: dict[str, Any] = {"type": "gate", "name": name, "id": gate_id}
        if data is not None:
            frame["data"] = data
        if timeout is not None:
            frame["timeout"] = timeout
        payload = _json_dumps(frame).decode()  # TypeError here = bad data
        waiter: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        # Register before sending so a fast response can never race us.
        self._gate_waiters[gate_id] = (name, waiter)
        self._ensure_pump()
        try:
            try:
                await self.send(payload)
            except Exception as exc:  # noqa: BLE001 - send on a dead socket
                raise self._gate_closed_error(name) from exc
            if timeout is None:
                return await waiter
            try:
                return await asyncio.wait_for(asyncio.shield(waiter), timeout)
            except (TimeoutError, asyncio.TimeoutError):
                raise GateTimeout(name, float(timeout)) from None
        finally:
            self._gate_waiters.pop(gate_id, None)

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
        if not self._facade_closed:
            self._facade_closed = True
            # Wake gated/receiving tasks now; the impl close below may
            # not unblock a reader already parked in the socket.
            self._terminate(close=("close", code, reason))
        await self._impl.close(code, reason)

    # -- reader pump -------------------------------------------------------
    async def _raw_receive(self) -> tuple[Any, ...]:
        if self._rust:
            # The Rust bridge exposes recv(), not receive().
            return _rust_message(await self._impl.recv())
        return await self._impl.receive()

    def _has_demand(self) -> bool:
        while self._recv_waiters and self._recv_waiters[0].done():
            self._recv_waiters.popleft()
        if self._recv_waiters:
            return True
        return any(not waiter.done()
                   for _name, waiter in self._gate_waiters.values())

    def _ensure_pump(self) -> None:
        if self._terminal_close is not None or self._terminal_exc is not None:
            return
        if self._pump_task is None or self._pump_task.done():
            if self._has_demand():
                self._pump_task = asyncio.ensure_future(self._pump())

    async def _pump(self) -> None:
        try:
            while self._has_demand():
                if len(self._inbox) >= self._INBOX_MAX and not self._recv_waiters:
                    return  # backpressure; receive() restarts the pump
                try:
                    message = await self._raw_receive()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - reader boundary
                    self._terminate(exc=exc)
                    return
                if message[0] == "close":
                    self._terminate(close=message)
                    return
                if self._route_gate_response(message):
                    continue
                while self._recv_waiters and self._recv_waiters[0].done():
                    self._recv_waiters.popleft()
                if self._recv_waiters:
                    self._recv_waiters.popleft().set_result(message)
                else:
                    self._inbox.append(message)
        finally:
            if self._pump_task is asyncio.current_task():
                self._pump_task = None

    def _route_gate_response(self, message: tuple[Any, ...]) -> bool:
        """True if the frame was a gate_response (consumed, even when
        unknown/late); False for ordinary application messages."""
        if message[0] != "text":
            return False
        try:
            parsed = _json_loads(message[1])
        except (ValueError, TypeError):
            return False
        if not isinstance(parsed, dict) or parsed.get("type") != "gate_response":
            return False
        gate_id = parsed.get("id")
        name = parsed.get("name")
        target: int | None = None
        if isinstance(gate_id, int) and not isinstance(gate_id, bool):
            pending = self._gate_waiters.get(gate_id)
            if pending is not None and (name is None or name == pending[0]):
                target = gate_id
        elif gate_id is None:
            for pending_id, (pending_name, _waiter) in self._gate_waiters.items():
                if pending_name == name:
                    target = pending_id
                    break
        if target is not None:
            _name, waiter = self._gate_waiters.pop(target)
            if not waiter.done():
                waiter.set_result(parsed["value"] if "value" in parsed
                                  else parsed.get("action"))
        return True

    def _gate_closed_error(self, name: str) -> GateClosed:
        if self._terminal_close is not None:
            return GateClosed(name, int(self._terminal_close[1]),
                              str(self._terminal_close[2]))
        return GateClosed(name, 1006, "connection closed")

    def _terminate(self, *, close: tuple[Any, ...] | None = None,
                   exc: BaseException | None = None) -> None:
        """Connection is over: fail every gate, settle every receiver.
        Idempotent; the first terminal state wins for later calls."""
        if self._terminal_close is None and self._terminal_exc is None:
            if close is not None:
                self._terminal_close = close
            elif exc is not None:
                self._terminal_exc = exc
        for gate_name, waiter in list(self._gate_waiters.values()):
            if not waiter.done():
                waiter.set_exception(self._gate_closed_error(gate_name))
        self._gate_waiters.clear()
        while self._recv_waiters:
            waiter = self._recv_waiters.popleft()
            if waiter.done():
                continue
            if self._terminal_close is not None and not self._close_delivered:
                self._close_delivered = True
                waiter.set_result(self._terminal_close)
            elif self._terminal_exc is not None:
                waiter.set_exception(self._terminal_exc)
            else:
                waiter.set_exception(ConnectionError("websocket is not open"))

    def _cleanup(self) -> None:
        """Handler is done (either engine): no waiter or pump outlives it."""
        self._terminate(close=("close", 1000, ""))
        pump = self._pump_task
        self._pump_task = None
        if pump is not None and not pump.done() \
                and pump is not asyncio.current_task():
            pump.cancel()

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
