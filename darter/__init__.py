"""Darter: a small, fast, dead-easy async web framework.

- HTTP core: all methods + custom, path params, query, headers, cookies,
  exception mapping, structured logging, background jobs, retry, threading
- Websockets first-class: flow control (pause/unpause), gate() to pause a
  handler until the client answers, rooms, resume via the session log
- SSE first-class: typed events, ids, retry hints, last-event-id resume
- Uploads/downloads first-class: declarative size + type limits, streaming,
  ranges, content-disposition
- DI: type-hint driven, param-level, scoped, test-overridable
- Config: YAML / TOML / JSON, env overrides, typed access (cfg.db.url)
- OpenAPI 3.1 + Swagger UI/ReDoc generated from routes (/docs, on by default)
- Body-model validation: annotate a dataclass/TypedDict/Struct parameter
- Battle-ready defaults: CORS, OpenAPI security schemes, header/cookie
  injection, RFC 7807 problem details, DI teardown/nesting, /healthz +
  /readyz, request timeouts + body limits, graceful shutdown drain

The HTTP/routing/websocket/SSE/multipart hot path lives in Rust
(`darter._core`, built with maturin); when the wheel is not installed, Darter
falls back to its pure-Python engine so everything still runs.
"""

from .app import DI, App, Depends
from .background import BackgroundTask, BackgroundTasks
from .config import ConfigError, apply_env_overrides, load_config, validate
from .cors import CORSConfig
from .di import ProviderError
from .errors import (
    BadRequest,
    Conflict,
    Forbidden,
    GatewayTimeout,
    HTTPError,
    MethodNotAllowed,
    NotFound,
    PayloadTooLarge,
    ServiceUnavailable,
    TooManyRequests,
    Unauthorized,
    UnsupportedMediaType,
    ValidationError,
)
from .files import parse_size, send_file, validate_type
from .http import Request, Response
from .middleware import GZipMiddleware, RateLimitMiddleware, RequestIdMiddleware
from .params import Cookie, Header, Query
from .security import (
    SecurityScheme,
    api_key,
    api_key_dependency,
    bearer,
    bearer_dependency,
    oauth2,
)
from .sse import SSEEvent, sse_response
from .websocket import GateClosed, GateTimeout

__version__ = "0.1.0"

__all__ = [
    "DI",
    "App",
    "BackgroundTask",
    "BackgroundTasks",
    "BadRequest",
    "CORSConfig",
    "ConfigError",
    "Conflict",
    "Cookie",
    "Depends",
    "Forbidden",
    "GZipMiddleware",
    "GateClosed",
    "GateTimeout",
    "GatewayTimeout",
    "HTTPError",
    "Header",
    "MethodNotAllowed",
    "NotFound",
    "PayloadTooLarge",
    "ProviderError",
    "Query",
    "RateLimitMiddleware",
    "Request",
    "RequestIdMiddleware",
    "Response",
    "SSEEvent",
    "SecurityScheme",
    "ServiceUnavailable",
    "TooManyRequests",
    "Unauthorized",
    "UnsupportedMediaType",
    "ValidationError",
    "api_key",
    "api_key_dependency",
    "apply_env_overrides",
    "bearer",
    "bearer_dependency",
    "load_config",
    "oauth2",
    "parse_size",
    "send_file",
    "sse_response",
    "validate",
    "validate_type",
]
