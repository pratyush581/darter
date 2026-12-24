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
- Production building blocks (Phase 5): OAuth2/JWT+JWKS, API keys,
  sessions+CSRF (darter.auth); Rust-kernel token-bucket rate limit,
  idempotency, cache (darter.kernel); cursor pagination, durable
  SQLite jobs, signed webhooks, local/S3 storage; tenancy, audit log,
  feature flags, deny-by-default admin page. Main names are exported
  here; the submodules carry the full surface.

The HTTP/routing/websocket/SSE/multipart hot path lives in Rust
(`darter._core`, built with maturin); when the wheel is not installed, Darter
falls back to its pure-Python engine so everything still runs.
"""

from .admin import collect_admin_snapshot, make_admin_handler, mount_admin
from .app import DI, App, Depends
from .audit import (
    AuditEvent,
    AuditLog,
    AuditMiddleware,
    CallbackSink,
    JsonlSink,
    MemorySink,
    query_events,
    redact,
)
from .auth import (
    ApiKeyRecord,
    ApiKeyStore,
    AuthConfigError,
    AuthMiddleware,
    HeaderToken,
    JWKSClient,
    JWTVerifier,
    MultiHeaderAuth,
    OAuth2Config,
    Session,
    SessionAuth,
    User,
    generate_api_key,
    hash_api_key,
    pkce_pair,
    precheck_jwt,
    require_scopes,
    sign_hs256,
)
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
from .flags import Flag, Flags
from .http import Request, Response
from .jobs import Job, JobQueue, JobStore, JobWorker
from .kernel import (
    Decision,
    IdempotencyMiddleware,
    IdempotencyStore,
    KernelRateLimitMiddleware,
    TokenBucketMiddleware,
    TokenBucketRateLimiter,
    api_key_key,
    cache,
    composite_key,
    header_key,
    ip_key,
    kernel_backend,
    tenant_key,
    user_key,
)
from .middleware import GZipMiddleware, RateLimitMiddleware, RequestIdMiddleware
from .pagination import (
    CursorCodec,
    InvalidCursor,
    Page,
    clamp_limit,
    page,
    paginate_list,
    sqlite_page,
)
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
from .storage import (
    InvalidKey,
    LocalStorage,
    ObjectInfo,
    ObjectNotFound,
    ObjectTooLarge,
    S3Storage,
    Storage,
    StorageError,
    UnsupportedContentType,
    validate_key,
)
from .tenancy import (
    Tenant,
    TenantMiddleware,
    current_tenant,
    current_tenant_id,
    require_tenant,
    tenant_config,
    tenant_context,
)
from .webhooks import Delivery, WebhookDispatcher
from .websocket import GateClosed, GateTimeout

__version__ = "0.1.0"

__all__ = [
    "DI",
    "ApiKeyRecord",
    "ApiKeyStore",
    "App",
    "AuditEvent",
    "AuditLog",
    "AuditMiddleware",
    "AuthConfigError",
    "AuthMiddleware",
    "BackgroundTask",
    "BackgroundTasks",
    "BadRequest",
    "CORSConfig",
    "CallbackSink",
    "ConfigError",
    "Conflict",
    "Cookie",
    "CursorCodec",
    "Decision",
    "Delivery",
    "Depends",
    "Flag",
    "Flags",
    "Forbidden",
    "GZipMiddleware",
    "GateClosed",
    "GateTimeout",
    "GatewayTimeout",
    "HTTPError",
    "Header",
    "HeaderToken",
    "IdempotencyMiddleware",
    "IdempotencyStore",
    "InvalidCursor",
    "InvalidKey",
    "JWKSClient",
    "JWTVerifier",
    "Job",
    "JobQueue",
    "JobStore",
    "JobWorker",
    "JsonlSink",
    "KernelRateLimitMiddleware",
    "LocalStorage",
    "MemorySink",
    "MethodNotAllowed",
    "MultiHeaderAuth",
    "NotFound",
    "OAuth2Config",
    "ObjectInfo",
    "ObjectNotFound",
    "ObjectTooLarge",
    "Page",
    "PayloadTooLarge",
    "ProviderError",
    "Query",
    "RateLimitMiddleware",
    "Request",
    "RequestIdMiddleware",
    "Response",
    "S3Storage",
    "SSEEvent",
    "SecurityScheme",
    "ServiceUnavailable",
    "Session",
    "SessionAuth",
    "Storage",
    "StorageError",
    "Tenant",
    "TenantMiddleware",
    "TokenBucketMiddleware",
    "TokenBucketRateLimiter",
    "TooManyRequests",
    "Unauthorized",
    "UnsupportedContentType",
    "UnsupportedMediaType",
    "User",
    "ValidationError",
    "WebhookDispatcher",
    "api_key",
    "api_key_dependency",
    "api_key_key",
    "apply_env_overrides",
    "bearer",
    "bearer_dependency",
    "cache",
    "clamp_limit",
    "collect_admin_snapshot",
    "composite_key",
    "current_tenant",
    "current_tenant_id",
    "generate_api_key",
    "hash_api_key",
    "header_key",
    "ip_key",
    "kernel_backend",
    "load_config",
    "make_admin_handler",
    "mount_admin",
    "oauth2",
    "page",
    "paginate_list",
    "parse_size",
    "pkce_pair",
    "precheck_jwt",
    "query_events",
    "redact",
    "require_scopes",
    "require_tenant",
    "send_file",
    "sign_hs256",
    "sqlite_page",
    "sse_response",
    "tenant_config",
    "tenant_context",
    "tenant_key",
    "user_key",
    "validate",
    "validate_key",
    "validate_type",
]
