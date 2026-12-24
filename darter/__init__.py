"""Darter: a small, fast, dead-easy async web framework.

- HTTP core: all methods + custom, path params, query, headers, cookies,
  exception mapping, structured logging, background jobs, retry, threading
- Websockets first-class: flow control (pause/unpause), rooms, resume via
  the event-sourced session log
- SSE first-class: typed events, ids, retry hints, last-event-id resume
- Uploads/downloads first-class: declarative size + type limits, streaming,
  ranges, content-disposition
- DI: type-hint driven, param-level, scoped, test-overridable
- Config: YAML / TOML / JSON, env overrides, typed access (cfg.db.url)
- OpenAPI 3.1 + Swagger UI/ReDoc generated from routes (/docs, on by default)
- Body-model validation: annotate a dataclass/TypedDict/Struct parameter

The HTTP/routing/websocket/SSE/multipart hot path lives in Rust
(`darter._core`, built with maturin); when the wheel is not installed, Darter
falls back to its pure-Python engine so everything still runs.
"""

from .app import DI, App, Depends
from .config import ConfigError, apply_env_overrides, load_config, validate
from .di import ProviderError
from .errors import (
    BadRequest,
    Forbidden,
    HTTPError,
    MethodNotAllowed,
    NotFound,
    PayloadTooLarge,
    ServiceUnavailable,
    Unauthorized,
    UnsupportedMediaType,
    ValidationError,
)
from .files import parse_size, send_file, validate_type
from .http import Request, Response
from .sse import SSEEvent, sse_response

__version__ = "0.1.0"

__all__ = [
    "DI",
    "App",
    "BadRequest",
    "ConfigError",
    "Depends",
    "Forbidden",
    "HTTPError",
    "MethodNotAllowed",
    "NotFound",
    "PayloadTooLarge",
    "ProviderError",
    "Request",
    "Response",
    "SSEEvent",
    "ServiceUnavailable",
    "Unauthorized",
    "UnsupportedMediaType",
    "ValidationError",
    "apply_env_overrides",
    "load_config",
    "parse_size",
    "send_file",
    "sse_response",
    "validate",
    "validate_type",
]
