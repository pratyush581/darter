# API reference

Hand-written reference for darter 0.1.0 (Python ≥ 3.10). Signatures below are
exact, including defaults. Anything not listed here does not exist — in
particular OpenAPI 3.1 + Swagger/ReDoc and request-body model validation
(dataclass/TypedDict/pydantic/msgspec params, 422 on failure) ARE built in;
CORS (`app.add_cors`), security schemes, RFC 7807 problem details,
header/cookie injection, DI nesting/teardown and websocket `ws.gate`
approval pauses, the `darter run` CLI, lifespan +
`on_startup`/`on_shutdown`, background tasks, `app.static_files`
(`{name:path}` catch-all routes), request-id/gzip/rate-limit
middleware, templates, cookie set/delete and api-key/bearer auth
helpers ARE built in (Phase 4); there is **no `app.url_for`** (it is
`app.router.url_for`) and no APIRouter-style grouping. Phase-4
signatures are summarised in
[Battle-ready](tutorial/battle-ready.md),
[Depends & validation](tutorial/depends-validation.md) and
[CLI, lifespan & modern apps](tutorial/modern-apps.md); deployment
wiring is in [ECS Fargate](ecs.md). New here? Start
with the tutorial pages — each opens with a "How do I…?" table — and use
this page for exact signatures. See
[Absences](#absences) for the full list, and [Status](status.md) for what is
shipped vs partial per engine.

## Imports

Top-level exports (`darter.__all__`, plus `__version__ = "0.1.0"`;
websocket gate errors `GateTimeout`/`GateClosed` are among them):

```python
import darter
from darter import (
    App, DI, Depends, Header, Cookie, Query, Request, Response, SSEEvent,
    sse_response, send_file, parse_size, validate_type, load_config,
    apply_env_overrides, validate, BackgroundTask, BackgroundTasks,
    CORSConfig, SecurityScheme, api_key, bearer, oauth2,
    api_key_dependency, bearer_dependency,
    RequestIdMiddleware, GZipMiddleware, RateLimitMiddleware,
    GateTimeout, GateClosed,
    # Phase 5 main names (full surface in the submodules):
    OAuth2Config, JWTVerifier, JWKSClient, ApiKeyStore, SessionAuth,
    AuthMiddleware, MultiHeaderAuth, User, require_scopes,
    TokenBucketRateLimiter, TokenBucketMiddleware, IdempotencyStore,
    IdempotencyMiddleware, cache, kernel_backend,
    Page, CursorCodec, page, paginate_list, sqlite_page,
    Job, JobQueue, JobStore, JobWorker, WebhookDispatcher,
    Storage, LocalStorage, S3Storage,
    Tenant, TenantMiddleware, current_tenant, require_tenant,
    AuditLog, AuditMiddleware, Flags, Flag,
    mount_admin, make_admin_handler,
    ConfigError, ProviderError, HTTPError, BadRequest, Unauthorized,
    Forbidden, NotFound, MethodNotAllowed, PayloadTooLarge,
    UnsupportedMediaType, ServiceUnavailable, TooManyRequests,
    GatewayTimeout, Conflict, ValidationError,
)
```

Everything else must be imported from its submodule:

| Module | Names (not top-level) |
|---|---|
| `darter.runtime` | `retry`, `CircuitBreaker`, `Upstream`, `run_blocking`, `Scheduler`, `Shedder` |
| `darter.sessions` | `SessionStore`, `SessionEvent` |
| `darter.logs` | `Logger`, `LEVELS`, `Level`, `AccessLogSetting`, `normalize_access_log`, `access_log_from_env`, `level_from_env` |
| `darter.http` | `Headers`, `HTTPServer`, `parse_cookies`, `MAX_LINE`, `MAX_HEADERS`, `DEFAULT_MAX_BODY`, `REASONS` |
| `darter.router` | `Router`, `Route`, `convert_param` |
| `darter.files` | `MultipartParser`, `UploadGuard`, `guess_type` |
| `darter.di` | `Providers`, `param_is_injected` |
| `darter.config` | `Node` |
| `darter.websocket` | `WebSocket`, `Rooms`, `websocket_accept_key`, `Message`, `GateTimeout`, `GateClosed`, opcode/close-code constants |
| `darter.errors` | `HTTPException`, `RequestTimeout`, `error_response`, `default_error_handler`, `ErrorHandlerRegistry` |
| `darter.app` | `WsFacade` (the object websocket handlers actually receive) |
| `darter.sse` | `SSEValue` |
| `darter.auth` | `ApiKeyRecord`, `HeaderToken`, `Session`, `AuthConfigError`, `precheck_jwt`, `sign_hs256`, `pkce_pair`, `generate_api_key`, `hash_api_key` (also top-level) |
| `darter.kernel` | `Decision`, `KernelRateLimitMiddleware`, `ip_key`, `header_key`, `api_key_key`, `tenant_key`, `user_key`, `composite_key` (also top-level) |
| `darter.pagination` | `InvalidCursor`, `clamp_limit`, `openapi_params` |
| `darter.jobs` | `backoff_delay` |
| `darter.webhooks` | `Delivery` (also top-level), `sign`, `verify` |
| `darter.storage` | `ObjectInfo`, `StorageError`, `InvalidKey`, `ObjectNotFound`, `ObjectTooLarge`, `UnsupportedContentType`, `validate_key` (also top-level) |
| `darter.tenancy` | `current_tenant_id`, `tenant_config`, `tenant_context` (also top-level) |
| `darter.audit` | `AuditEvent`, `MemorySink`, `JsonlSink`, `CallbackSink`, `query_events`, `redact` (also top-level) |
| `darter.admin` | `collect_admin_snapshot` (also top-level) |

Runtime dependencies: `msgspec` (stdlib JSON fallback), `tomli` on
3.10; YAML config needs the `yaml` extra (PyYAML): `uv add
'darter[yaml]'`; RS256/ES256 JWT verification needs the `auth` extra
(cryptography): `uv add 'darter[auth]'` — HS256, sessions and API keys
are stdlib-only.

## App

```python
class App:
    def __init__(self, config: str | os.PathLike[str] | dict | None = None,
                 config_schema: Any = None, *, env: str | None = None,
                 max_body: int = DEFAULT_MAX_BODY,   # 1 * 1024 * 1024
                 log_level: str | None = None, log_format: str | None = None,
                 access_log: bool | float | str | None = None,
                 log_sink: Callable[[dict[str, Any]], None] | None = None,
                 debug: bool = False, handler_loops: int = 1,
                 title: str = "Darter", version: str = "0.1.0",
                 description: str | None = None, docs: bool = True,
                 openapi_path: str = "/openapi.json",
                 docs_path: str = "/docs", redoc_path: str | None = "/redoc",
                 max_connections: int = 100000, shed_at: float = 0.95,
                 queue_timeout: float = 2.0, cors: Any = None,
                 problem_details: bool = True,
                 request_timeout: float | None = None,
                 shutdown_timeout: float = 10.0, shutdown_delay: float = 0.0,
                 lifespan: Callable[..., Any] | None = None,
                 templates: Any = None, proxy_headers: bool | int = False,
                 health_routes: bool = True, idle_timeout: float = 65.0,
                 security: Any = None, prefix: str = "",
                 root_path: str | None = None) -> None
    def run(self, host: str = "127.0.0.1", port: int = 8000,
            workers: int = 1) -> None
    async def serve(self, host: str = "127.0.0.1", port: int = 8000, *,
                    reuse_port: bool = False) -> Any   # asyncio.Server
    def has_rust_core(self) -> bool
    def on_start(self, handler: Callable[..., Any]) -> Callable[..., Any]
    def on_startup(self, handler) -> handler   # alias of on_start
    def on_shutdown(self, handler) -> handler
    def static_files(self, path: str, directory, *, index="index.html",
                     cache_control="public, max-age=3600",
                     follow_symlinks=False) -> Route
    def add_middleware(self, middleware) -> middleware  # outermost-first
    def add_request_id(self, **kwargs)   # header/trust_incoming/generator
    def add_gzip(self, minimum_size: int = 500, **kwargs)
    def add_rate_limit(self, limit: int, window: float = 60.0, **kwargs)
    def render(self, name: str, context=None, *, request=None,
               status: int = 200, headers=None, background=None) -> Response
    def background(self, task, *args, **kwargs)  # schedule immediately
    async def dispatch(self, request: Request, route: Route,
                       reader: Any = None, writer: Any = None) -> Response | None
    def translate_error(self, exc: BaseException) -> Response
    async def translate_error_async(self, exc: BaseException) -> Response
```

| Parameter / method | Semantics |
|---|---|
| `config` | Path string (`.yaml`/`.yml`/`.toml`/`.json`) or dict; env overrides applied either way (see [Config](#config)). Bad type → `TypeError`. Result on `app.config`; `None` when no config given. |
| `config_schema` | Dataclass tree for typed config validation (see [Config](#config)). |
| `max_body` | Buffered-body cap in bytes (default 1 MiB); a route's `max_size` can raise it. |
| `log_level` | `"debug" \| "info" \| "warning" \| "error"` (unknown → info). Quirk: `DARTER_LOG_LEVEL` env beats this argument; a config `log_level` key is applied afterwards only when the argument is `None`, overwriting the env value. |
| `access_log` | Off by default; see [Logging](#logging). |
| `log_sink` | Replaces the stdout JSON-lines sink; called with one dict per record. |
| `debug` | `True`: unhandled handler exceptions re-raise instead of becoming a 500. Also settable via config `debug: true`. |
| `run(host, port, workers=1)` | Blocking. Rust engine if `darter._core` is importable, else the pure-Python engine. `workers` is not keyword-only; `workers < 1` → `ValueError`; `workers > 1` forks SO_REUSEPORT worker processes (see [Runtime](#runtime)). |
| `serve(host, port, *, reuse_port=False)` | **Always the Python engine**, even with the Rust wheel installed. Runs `on_start` hooks, starts the scheduler, returns the `asyncio.Server`; the caller owns shutdown (`server.close()`, `await server.wait_closed()`). Tests use `await app.serve("127.0.0.1", 0)`. |
| `has_rust_core()` | Whether the `darter._core` wheel is importable. |
| `on_start` / `on_startup` / `on_shutdown` | Decorators; handlers sync or async, zero-arg. Order per worker: lifespan enter → startup hooks → serve → drain → shutdown hooks → lifespan exit → app-scope DI teardown. See [Modern apps](tutorial/modern-apps.md#lifespan-startup-shutdown). |
| `lifespan=` / `templates=` / `proxy_headers=` / `shutdown_delay=` / `idle_timeout=` / `health_routes=` | Phase-4C kwargs — lifespan context manager (yielded dict → `app.state`), template dir/engine, trusted `X-Forwarded-*` hops, ALB deregistration delay, keep-alive idle seconds, auto `/healthz`+`/readyz`. See [Modern apps](tutorial/modern-apps.md) and [ECS](ecs.md). |
| `add_cors(...)` / `add_security_scheme(...)` / `add_readiness_check(name, fn)` | Phase-4 battle-ready surface — see [Battle-ready](tutorial/battle-ready.md). |
| `Header(...)` / `Cookie(...)` | Parameter injection markers (top-level) — see [Depends & validation](tutorial/depends-validation.md). |
| `dispatch(request, route, reader=None, writer=None)` | Mostly an internal/test seam: static route → prebuilt `Response`; websocket → `None` after the handler finishes; else the HTTP `Response`. |
| `translate_error(exc)` / `translate_error_async(exc)` | Map an exception through `@app.error` handlers / the default mapping. The sync form cannot run async custom handlers (default mapping is used). Both re-raise `exc` itself when no handler matches and it is not an `HTTPError`. |

Public attributes: `router: Router`, `providers: Providers`,
`error_handlers: ErrorHandlerRegistry`, `logger: Logger`,
`shedder: Shedder`, `sessions: SessionStore`, `scheduler: Scheduler`,
`max_body: int`, `debug: bool`, `config`, `access_log: bool | float`, and
`rooms` (`Rooms` after Python `serve()`; `None` before serving and always
`None` on the Rust engine).

```python
import darter

app = darter.App(config={"title": "x"}, max_body=2 * 1024 * 1024)

@app.on_start
async def started():            # sync def also OK
    app.logger.info("ready")

if __name__ == "__main__":
    app.run("127.0.0.1", 8000)  # or: server = await app.serve("127.0.0.1", 0)
```

## Routing

```python
def route(self, path: str, methods: Sequence[str] = ("GET",),
          **opts: Any) -> Callable[..., Any]     # decorator, returns handler
def get(self, path: str, **opts: Any) -> Callable[..., Any]
def post(self, path: str, **opts: Any) -> Callable[..., Any]
def put(self, path: str, **opts: Any) -> Callable[..., Any]
def patch(self, path: str, **opts: Any) -> Callable[..., Any]
def delete(self, path: str, **opts: Any) -> Callable[..., Any]
def head(self, path: str, **opts: Any) -> Callable[..., Any]
def options(self, path: str, **opts: Any) -> Callable[..., Any]
def websocket(self, path: str, **opts: Any) -> Callable[..., Any]
def sse(self, path: str, **opts: Any) -> Callable[..., Any]
```

- Decorators return the original handler unchanged (stackable/reusable).
  Handlers may be `async def` or plain `def`.
- `methods` is a sequence of strings, upper-cased; each must be a valid HTTP
  token or `Router.add` raises `ValueError`. Custom methods work:
  `@app.route("/sync", methods=("PURGE",))`. A bare string `methods="GET"`
  would iterate characters — don't.
- Path must start with `/` (else `ValueError`). Segments are literals or a
  whole-segment `{name}` capture (`[a-zA-Z_][a-zA-Z0-9_]*`), or a final
  `{name:path}` catch-all (matches the rest of the path, possibly empty;
  literal and param routes beat it). **No** other converters
  (`{id:int}`), optional segments, or regex.
  A param does not match an empty segment. A literal route beats a param
  route; the trie backtracks (`/a/b/c` + `/a/{x}/d` both resolve correctly).
- Route `**opts` — the only accepted keys (unknown opt → `TypeError`):

  | Option | Default | Meaning |
  |---|---|---|
  | `stream_body: bool` | `False` | Stream the request body via `request.body_stream()` instead of buffering (see [Files](#files-uploads-and-downloads)). |
  | `max_size: str \| int \| None` | `None` | Per-route body/upload cap, parsed via `parse_size` (e.g. `"10MB"`). |
  | `types: list[str] \| None` | `None` | Allowed upload types (renamed `allowed_types` internally; `allowed_types=` also works, undocumented). |
  | `name: str \| None` | `None` | Route name for `app.router.url_for`. |

  `@app.sse` additionally accepts `retry`/`keepalive` (see [SSE](#sse));
  `@app.websocket` forwards opts to `Router.add` unconverted (see
  [Websockets](#websockets-wsfacade)).
- HEAD falls back to the GET handler (body suppressed by the server); an
  explicit `@app.head` wins. Unregistered OPTIONS on a known path → auto
  `200` + `Allow`; a registered `@app.options` wins. Unknown path → 404;
  known path, wrong method → 405 + `Allow`. 404/405/auto-OPTIONS are
  produced by the server **before** dispatch: `@app.error` handlers for
  `NotFound`/`MethodNotAllowed` apply to the error mapping on the Python
  engine, but middleware does not run. (Engine differences for 404/405 are
  tracked in [Status](status.md).)
- Named routes: `@app.get("/users/{id}", name="user")`, reversed with
  `app.router.url_for(name, **params)` (plain `{k}` substitution, `KeyError`
  if unknown). There is **no `app.url_for`**.

### Handler parameters

Resolution order per parameter (cached call plan): path capture →
`Request` injection → `DI(...)` marker → provider-by-type → query value →
Python default → else `BadRequest` (400, `"missing parameter: x"`).
`*args`/`**kwargs` receive nothing.

- **Path**: parameter name must match `{name}`. Converted by annotation:
  `int`/`float`/`bool`/`str` (string annotations under
  `from __future__ import annotations` work, and `Optional[X]`/`X | None`
  → `X`). Bool accepts `true/1/yes/on/false/0/no/off` (case-insensitive).
  Bad conversion → 400. Any other annotation → raw string.
- **Query**: same conversion; type from the annotation, else
  `type(default)`, else `str`. `request.query` is `dict[str, str]`, last
  value wins, blank values kept — **no multi-value/list query params**.
- **Request injection**: a parameter annotated `Request` (or `"Request"`,
  or a subclass) under any name, or an unannotated parameter literally
  named `request`.
- **Header/cookie injection**: `x_token: str = darter.Header()`,
  `session: str | None = darter.Cookie(default=None)` — name mapping,
  `alias=`, annotation conversion (see
  [Depends & validation](tutorial/depends-validation.md)).
- **Body-model validation**: a dataclass/TypedDict/pydantic/msgspec
  parameter is validated from the JSON body, `422` on failure. No form
  parameter injection.

```python
@app.get("/users/{user_id}/items")
async def items(request, user_id: int, limit: int = 10, q: str = ""):
    return {"user_id": user_id, "limit": limit, "q": q,
            "auth": request.header("authorization"),
            "session": request.cookies.get("session")}
# GET /users/42/items?limit=3&q=hi ; /users/abc/items -> 400
```

### Return-value coercion

Applies to HTTP handlers, middleware, and error handlers alike:

| Return | Response |
|---|---|
| `Response` | as-is |
| `dict` / `list` | JSON, 200 |
| `str` | `text/plain`, 200 |
| `bytes` / `bytearray` | `application/octet-stream`, 200 |
| `None` | 204, empty |
| `(status, payload)` 2-tuple | payload coerced as above, status overridden |
| async generator / async iterable | streamed, `content-type: text/event-stream` |
| anything else | `text/plain` of `str(value)` — e.g. an un-awaited coroutine! |

### Router internals (`darter.router`)

```python
class Router:
    def add(self, path: str, method: str, handler: Callable[..., Any] | None, *,
            websocket: bool = False, stream_body: bool = False,
            max_size: int | None = None, allowed_types: list[str] | None = None,
            name: str | None = None,
            static: tuple[int, list[tuple[str, str]], bytes] | None = None) -> Route
    def url_for(self, name: str, **params: Any) -> str
    def resolve(self, method: str, path: str) -> tuple[Route | None, dict[str, str] | None, list[str]]

@dataclass
class Route:
    path: str
    method: str
    handler: Callable[..., Any] | None
    id: int = -1
    static: tuple[int, list[tuple[str, str]], bytes] | None = None
    websocket: bool = False
    stream_body: bool = False
    max_size: int | None = None
    allowed_types: list[str] | None = None
    name: str | None = None
    params: list[str] = field(default_factory=list)
    segments: list[Any] = field(default_factory=list)
    call_plan: Any = field(default=None, repr=False, compare=False)
    def matches(self, path: str, parts: list[str] | None = None) -> dict[str, str] | None

def convert_param(value: str, annotation: Any) -> Any
```

`resolve` returns `(route, params, allowed_methods)`. `convert_param` is the
path/query conversion described above. On the Rust engine the router assigns
each route an id and dispatch is by route id — Python never re-routes.

### Static fast-path routes

```python
def static_route(self, path: str, value: Any, *, method: str = "GET",
                 status: int = 200, headers: dict[str, str] | None = None,
                 content_type: str | None = None) -> Route
def static(self, path: str, *, method: str = "GET",
           status: int = 200) -> Callable[..., Any]     # decorator
def health_route(self, path: str = "/healthz") -> Route
```

- `value` is coerced once at registration (dict/list → JSON, str → text,
  bytes → octet-stream); stream values are rejected (`ValueError`). The
  response is prebuilt bytes: handler, middleware, DI, and access log never
  run. On the Rust engine these are served **without crossing into Python**;
  on the Python engine they bypass dispatch the same way. The path may
  contain `{param}` segments (matched, values ignored).
- `@app.static`: the function runs **once at registration** and must be sync
  (async → `TypeError`); no `headers`/`content_type` options (use
  `static_route` for those). The decorator returns the function.
- `health_route()` is `static_route(path, {"status": "ok"})`; only `path`
  is configurable. HEAD on a static GET route works (body suppressed).

```python
app.health_route()                                   # GET /healthz
app.static_route("/plain", "hello", headers={"x-test": "1"})

@app.static("/version")
def version():
    return {"version": "1.2.3"}
```

### Middleware

```python
def middleware(self, handler: Callable[..., Any]) -> Callable[..., Any]
# handler signature: mw(request, next_call) -> response-ish (sync or async)
# next_call: Callable[[], Awaitable[Any]]  -- zero-arg
```

- `@app.middleware` is a bare decorator (no parentheses/args form). First
  registered = outermost. The return value is coerced like a handler
  return; middleware may short-circuit by not calling `next_call()`.
- Runs only for dispatched HTTP routes: **not** websockets, static routes,
  or 404/405/auto-OPTIONS. Exceptions inside middleware go through the same
  error mapping as handler exceptions.
- CORS is built in (`app.add_cors(...)`, preflight included — see
  [Battle-ready](tutorial/battle-ready.md#cors)), as are
  `app.add_request_id(header="x-request-id", trust_incoming=True,
  generator=None)`, `app.add_gzip(minimum_size=500, compresslevel=6,
  content_types=None)` and `app.add_rate_limit(limit, window=60.0,
  burst=None, key=None, trust_forwarded_for=False, max_keys=10000,
  exclude_paths=("/healthz", "/readyz"))` — see
  [Modern apps](tutorial/modern-apps.md#built-in-middleware-request-id-gzip-rate-limit).
  `app.add_middleware(mw)` registers outer middleware (wraps whole
  dispatch incl. error mapping, outermost-first); `@app.middleware`
  is the inner form. Auth enforcement helpers:
  `darter.api_key_dependency(verify=None, *, keys=None,
  name="X-API-Key", in_="header")` and
  `darter.bearer_dependency(verify=None, *, tokens=None)`, used as
  `Depends(...)` factories (401 problem details). Custom middleware:

```python
@app.middleware
async def add_header(request, next_call):
    response = await next_call()
    if not isinstance(response, darter.Response):
        response = darter.Response.json(response)
    response.headers.append(("x-frame-options", "DENY"))
    return response
```

## Request

```python
class Request:   # darter.http, exported top-level
    def __init__(self, method: str, target: str, version: str,
                 headers: Headers, *, body: bytes = b"",
                 body_reader: _BodyReader | None = None,
                 client_addr: tuple[str, int] | None = None) -> None
    def header(self, name: str, default: str | None = None) -> str | None
    def last_event_id(self) -> str | None        # Last-Event-ID header
    async def body_stream(self) -> AsyncIterator[bytes]
    async def text(self, encoding: str = "utf-8") -> str
    async def json(self) -> Any                 # json.loads(await text())
    async def form(self) -> dict[str, str]      # urlencoded only
```

Attributes:

| Attribute | Meaning |
|---|---|
| `method: str` | Upper-cased HTTP method. |
| `path: str` | Percent-decoded path, `"/"` if empty. |
| `version: str` | e.g. `"HTTP/1.1"`. |
| `raw_query: str` | Unparsed query string. |
| `path_params: dict[str, Any]` | Raw string captures (conversion is per handler parameter). |
| `route_id: int \| None` | Matched route's id. |
| `route_kwargs: dict[str, Any]` | Present but unused by the framework. |
| `state: dict[str, Any]` | Free-form per-request dict. |
| `client_addr: tuple[str, int] \| None` | Peer address (both engines). `request.client_ip`/`scheme`/`host`/`url` honour trusted `X-Forwarded-*` when `App(proxy_headers=...)` is set. |
| `app` | The `App`, set at dispatch. |
| `start_time: float` | `time.monotonic()` at request creation. |

Lazy properties (parsed/copied on first access, then cached; the first four
are settable):

| Property | Type | Notes |
|---|---|---|
| `headers` | `Headers` | Case-insensitive multi-value (see [Headers](#headers)). |
| `query` | `dict[str, str]` | Last value wins; no multi-value params. |
| `cookies` | `dict[str, str]` | Parsed from the `Cookie` header. |
| `body` | `bytes` | Sync property, **not awaitable**. Buffered body (empty for `stream_body=True` routes until read via `body_stream()`). |
| `host` | `str \| None` | `Host` header. |
| `content_type` | `str \| None` | Raw header incl. parameters, e.g. the multipart boundary. |

- `body_stream()`: streaming chunks if the route has `stream_body=True`,
  else yields the buffered body as one chunk (nothing if empty).
- `json()` on an invalid/empty body raises `json.JSONDecodeError` → 500
  (not mapped to 400 — catch it yourself if you want a 400). `form()` with a
  non-urlencoded content type raises `ValueError` → 500. `text()` decode
  errors likewise.
- `parse_cookies(header: str) -> dict[str, str]` (`darter.http`):
  `;`-split, percent-decoded values.

## Response

```python
class Response:   # darter.http, exported top-level
    def __init__(self, body: bytes | str = b"", status: int = 200,
                 headers: dict[str, str] | None = None,
                 content_type: str | None = None,
                 background: Any = None) -> None  # BackgroundTask(s)
    @classmethod
    def json(cls, data: Any, status: int = 200,
             headers: dict[str, str] | None = None) -> Response
    @classmethod
    def text(cls, value: str, status: int = 200,
             headers: dict[str, str] | None = None) -> Response
    @classmethod
    def html(cls, value: str, status: int = 200,
             headers: dict[str, str] | None = None) -> Response
    @classmethod
    def redirect(cls, location: str, status: int = 302) -> Response
    @classmethod
    def stream(cls, source: AsyncIterator[bytes | str]
               | Callable[[], AsyncIterator[bytes | str]],
               status: int = 200, headers: dict[str, str] | None = None,
               content_type: str | None = None) -> Response
    @classmethod
    def empty(cls, status: int = 204,
              headers: dict[str, str] | None = None) -> Response
    def set_cookie(self, name: str, value: str, *, path: str = "/",
                   max_age: int | None = None, expires: Any = None,
                   domain: str | None = None, http_only: bool = True,
                   secure: bool = False,
                   same_site: str | None = None) -> Response  # chainable
    def delete_cookie(self, name: str, *, path: str = "/",
                      domain: str | None = None, http_only: bool = True,
                      secure: bool = False,
                      same_site: str | None = None) -> Response
    def header(self, name: str) -> str | None   # first match, case-insensitive
    # attributes: status: int, headers: list[tuple[str, str]],
    #             body: bytes | None, stream (instance attr, see below)
```

- `Response(body)` defaults: `str` → `text/plain; charset=utf-8`; non-empty
  `bytes` → `application/octet-stream`; empty → no content-type.
  `Response.html` → `text/html; charset=utf-8`. All constructors
  accept `background=` (`BackgroundTask`/`BackgroundTasks`, run after
  the response; see [Modern apps](tutorial/modern-apps.md#background-tasks-after-the-response)).
- **Trap:** the instance attribute `resp.stream` shadows the classmethod —
  `resp.stream(...)` fails; only `Response.stream(...)` on the class works.
  On a streaming response `resp.stream` is the async iterator itself.
- `set_cookie` percent-quotes the value and validates the name;
  `expires` is a datetime or RFC 7231 string; `same_site="none"`
  requires `secure=True`. `delete_cookie` expires the cookie now
  (path/domain must match the original).

```python
@app.post("/echo")
async def echo(request):
    data = await request.json()
    resp = darter.Response.json({"got": data}, status=201)
    resp.set_cookie("session", "abc123", max_age=60, same_site="Lax")
    return resp
```

### HTTP server (Python engine)

```python
class HTTPServer:   # darter.http
    def __init__(self, app, *, idle_timeout: float = 65.0,
                 header_timeout: float = 10.0) -> None
    async def start(self, host: str = "127.0.0.1", port: int = 8000, *,
                    reuse_port: bool = False) -> asyncio.AbstractServer
    def close_connections(self) -> None
```

Constants (`darter.http`): `MAX_LINE = 16384`, `MAX_HEADERS = 128`,
`DEFAULT_MAX_BODY = 1048576`, `REASONS: dict[int, str]`. `App` exposes no
timeout knobs; `serve()` always uses the defaults.

## Headers

```python
class Headers:   # darter.http; case-insensitive multi-value
    def __init__(self, items: Iterable[tuple[str, str]] = ()) -> None
    def add(self, key: str, value: str) -> None
    def get(self, key: str, default: str | None = None) -> str | None  # first value
    def get_all(self, key: str) -> list[str]
    def __contains__(self, key: object) -> bool
    def items(self) -> Iterator[tuple[str, str]]   # keys lower-cased
    def __iter__(self) -> Iterator[str]            # lower-cased keys
    def __len__(self) -> int                       # total values
```

## Dependency injection

```python
def DI(type_: type, *, lazy: bool = False) -> Depends          # darter.DI

@dataclass(frozen=True)
class Depends:                                                  # darter.Depends
    type_: type
    lazy: bool = False

# on App:
def provide(self, type_: type, factory: Callable[..., Any],
            scope: str = "app") -> None
def override(self, type_: type, factory: Callable[..., Any],
             scope: str | None = None) -> None
```

- Two injection styles: annotation only (`db: Database`, resolved if a
  provider/override for `Database` exists; string annotations are matched by
  class `__name__` as a fallback) or an explicit marker default
  (`db: Database = DI(Database)`, `db = DI(Database, lazy=True)`).
  `Annotated[Database, DI(...)]` is **not** supported.
- Provider `factory` is called with **zero arguments**; sync or async.
  Nesting and teardown live in `Depends(factory)`: factory parameters
  may declare their own `Depends(...)`, and (async) generator factories
  `yield` the value with teardown after it (see
  [Depends & validation](tutorial/depends-validation.md)).
- Scopes: `"app"` — one instance per app (cached; re-`provide`/`override`
  evicts); `"request"` — one per request (shared across params of one
  handler call); `"transient"` — new on every resolution. Unknown scope →
  `ProviderError`. `scope` is positional-or-keyword on
  `provide`/`override`.
- `override` is the test seam. `scope=None` inherits the registered
  provider's scope; with no provider it defaults to `"request"`. There is
  no `app.reset_overrides()` — use `app.providers.reset_overrides()`.
- `lazy=True`: the handler receives an awaitable proxy, **not** the
  instance; you must `db = await db` (resolves once, then cached in the
  proxy). Lazy is only available via the marker, not via annotation.
- Marker used but nothing registered → `ProviderError` at request time → 500.

```python
class Database: ...
app.provide(Database, Database, scope="app")          # or a lambda / async factory
app.provide(Service, lambda: Service(Database()), scope="request")

@app.get("/users/{user_id}")
async def get_user(user_id: int, limit: int = 10, db: Database = darter.DI(Database)):
    return {"user_id": user_id, "limit": limit}

@app.get("/lazy")
async def lazy(db = darter.DI(Database, lazy=True)):
    db = await db
    return {"ok": True}

app.override(Database, lambda: FakeDatabase())        # tests
app.providers.reset_overrides()
```

### Providers registry (`darter.di`, `app.providers`)

```python
class Providers:
    def register(self, type_: type, factory: Callable[..., Any],
                 scope: str = "app") -> None
    def override(self, type_: type, factory: Callable[..., Any],
                 scope: str | None = None) -> None
    def reset_overrides(self) -> None
    def knows(self, type_: Any) -> bool
    def type_named(self, name: str) -> type | None
    async def resolve(self, type_: type, request_cache: dict[type, Any]) -> Any
    def lazy(self, type_: type, request_cache: dict[type, Any]) -> _Lazy  # awaitable
    # attribute: overrides: dict

class ProviderError(Exception): ...   # top-level

def param_is_injected(param: inspect.Parameter,
                      annotation: Any) -> tuple[bool, Depends | None]
```

`param_is_injected` is public-but-internal.

## Config

```python
# App(config="settings.yaml") | App(config={...}) |
# App(config=..., config_schema=AppConfig)  ->  app.config

def load_config(path: str) -> dict[str, Any]                     # top-level
def apply_env_overrides(raw: dict[str, Any],
                        prefix: str = "DARTER") -> dict[str, Any]  # top-level
def validate(raw: dict[str, Any], schema: Any = None) -> Any    # top-level
class ConfigError(Exception): ...                               # top-level

class Node:                                                     # darter.config only
    def __init__(self, data: Any) -> None
    def get(self, key: str, default: Any = None) -> Any
    # __getattr__ / __getitem__ / __contains__; read-only (__setattr__ raises)
```

- Formats by extension: `.json`, `.toml` (stdlib `tomllib` ≥ 3.11, `tomli`
  on 3.10), `.yaml`/`.yml` (**requires PyYAML**: `uv add 'darter[yaml]'`,
  else `ConfigError`). Other extension → `ConfigError`.
- Env overrides: `DARTER_DB__URL=x` → `raw["db"]["url"]`; `__` nests, keys
  are lower-cased, intermediate dicts are created, the original dict is not
  mutated. Scalar parsing: `true`/`false` → bool, `null`/`none`/`""` →
  `None`, then int, then float, else string (`"yes"` stays `"yes"`). In
  `App` the prefix is fixed to `DARTER` (the `prefix` parameter is only for
  direct `apply_env_overrides` calls). `DARTER_ACCESS_LOG` and
  `DARTER_LOG_LEVEL` are also read separately (see [Logging](#logging)), and
  `DARTER_ACCESS_LOG` additionally lands in config as `access_log`.
- Without a schema: `validate(raw)` → `Node`; `cfg.db.url`, `cfg["db"]`,
  `cfg.get("db")`, `"db" in cfg`; nested dicts wrap in `Node`,
  lists/scalars are returned raw; a missing attribute → `AttributeError`.
- With a schema: a dataclass tree. Field types: `str`/`int`/`float`/`bool`/
  `None`, `Optional[X]`/unions, `list[X]`/`tuple`/`set`/`frozenset`,
  `dict[K, V]`, nested dataclasses, `Any` passthrough. Missing required
  field → `ConfigError`; wrong scalar type → `ConfigError` (bool is
  rejected for int/float, int is accepted for float); defaults and
  `default_factory` are honoured; **extra keys are silently ignored**;
  unknown annotation types pass through unvalidated. **No coercion**
  (`"5"` for an `int` field fails — but env overrides pre-parse scalars, so
  env-sourced values usually pass).
- Config keys the framework itself reads: `log_level`, `access_log`,
  `debug`.
- **Env-wise files (Phase 4, final API):**
  `App(env="prod", config="config/{env}.toml")` — `{env}` is replaced by
  the selected environment; explicit `env=` wins over the `DARTER_ENV`
  variable; `{env}` with neither set, or a missing file for the selected
  env, fails startup with `ConfigError` (no silent dev fallback).
  `DARTER_*` overrides then **deep-merge** over the file: nested tables
  merge key by key, scalars/lists replace, siblings survive. Guide:
  [Config](tutorial/config.md#environment-wise-config-files).

```python
from dataclasses import dataclass, field

@dataclass
class DbConfig:
    url: str
    pool: int = 1

@dataclass
class AppConfig:
    db: DbConfig
    features: list[str] = field(default_factory=list)

app = darter.App(config="settings.toml", config_schema=AppConfig)
# DARTER_DB__URL=postgres://override wins over the file
print(app.config.db.url)
# schema-less: app = darter.App(config={"db": {"url": "x"}}); app.config.db.url
```

## Files: uploads and downloads

### Uploads

Route options: `max_size="10MB"` (or int bytes), `types=["image/*", ".pdf"]`,
plus `stream_body=True` for true streaming.

```python
def parse_size(value: str | int) -> int                 # top-level
def validate_type(content_type: str | None, filename: str | None,
                  rules: Sequence[str]) -> bool         # top-level
def guess_type(path: str) -> str                        # darter.files only

class MultipartParser:                                  # darter.files
    def __init__(self, boundary: str, on_part: Callable[..., Any],
                 on_data: Callable[[bytes], Any],
                 on_end: Callable[[], Any]) -> None
    def feed(self, chunk: bytes) -> None
    def finish(self) -> None      # BadRequest if unterminated/malformed
    # callbacks: on_part(name, filename, content_type), on_data(bytes)
    # for that part, on_end() at part end. Attributes: delimiter, on_*.

class UploadGuard:                                      # darter.files
    def __init__(self, max_size: int | None,
                 rules: Sequence[str] | None) -> None
    def check_part_start(self, name: str, filename: str | None,
                         content_type: str | None) -> None  # 415 on mismatch
    def check_bytes(self, count: int) -> None               # 413 over max_size
    # attrs: max_size, rules, total
```

- `parse_size`: binary units — `"10MB" == 10485760`, `"512KiB"`, `"1GB"`;
  a bare number is bytes, an int passes through, floats are allowed
  (`"1.5MB"`), invalid → `ValueError`.
- `validate_type`: a rule starting with `.` matches the filename extension,
  otherwise it is an `fnmatch` on the content type; case-insensitive; any
  rule may match.
- **Buffered route (default):** the body is read up to
  `max(app.max_body, route.max_size)` (over → 413 before the handler);
  then the framework re-checks `len(body) > max_size` → 413, and if `types`
  is set: requires `multipart/form-data` (else 415), a boundary (else 400),
  and every part **with a filename** must pass `validate_type` (else 415).
  Non-file fields are not type-checked here.
- **`stream_body=True` route:** the declarative `max_size`/`types` are
  **not enforced by the framework**; the handler must wire `UploadGuard`
  into `MultipartParser` itself (below). A streaming route's connection is
  closed after the response (no keep-alive reuse); an unread body is the
  handler's problem.
- Buffered handlers read parsed parts with `request.parts()` (list of
  `Part(name, filename, content_type, data)`, `filename=None` for plain
  fields) or `async for name, filename, content_type, data in
  request.multipart()`. Both operate on the buffered body; neither makes
  a large upload streaming. There is no `request.files` dict or
  `request.save_files()`. Guard only parts with `filename is not None`
  if you also accept plain form fields, or text fields will 415.
- Type checks trust the client's claimed content type/filename — no
  content sniffing. No built-in upload-progress callback: count bytes in
  a streaming handler and publish on a separate channel (see
  [Uploads tutorial](tutorial/uploads-downloads.md#upload-progress)).

```python
from darter.files import MultipartParser, UploadGuard

@app.post("/upload", stream_body=True, max_size="10MB",
          types=["image/*", ".pdf", ".txt"])
async def upload(request):
    boundary = (request.content_type or "").split("boundary=")[-1].strip().strip('"')
    guard = UploadGuard(darter.parse_size("10MB"), ["image/*", ".pdf", ".txt"])
    files: list[str] = []
    def on_part(name, filename, content_type):
        if filename is not None:
            guard.check_part_start(name, filename, content_type)
            files.append(filename)
    parser = MultipartParser(boundary, on_part,
                             lambda data: guard.check_bytes(len(data)),
                             lambda: None)
    async for chunk in request.body_stream():
        parser.feed(chunk)
    parser.finish()
    return {"stored": files}
# Buffered variant: drop stream_body=True and the guard; the framework
# enforces max_size/types and the handler reads request.parts().
```

### Downloads

```python
async def send_file(request: Request, path: str, *,
                    filename: str | None = None,
                    media_type: str | None = None,
                    download: bool = False,
                    chunk_size: int = 256 * 1024) -> Response   # top-level, ASYNC
```

- **Must be awaited**: `return await darter.send_file(...)`. Returning the
  coroutine un-awaited is coerced to a 200 text response containing
  `"<coroutine object send_file at 0x...>"`.
- Streams the file in `chunk_size` chunks via `asyncio.to_thread`.
  `media_type` defaults to `guess_type(path)` (mimetypes, fallback
  `application/octet-stream`). Always sends `accept-ranges: bytes`.
  `content-disposition: attachment; filename="..."` only when
  `download=True` (`filename` defaults to the basename; with
  `download=False`, `filename` is ignored and no disposition is sent). No
  `content-length`, `etag`, or `last-modified` headers (chunked stream);
  the filename is not escaped beyond the surrounding quotes.
- Range: a single `Range: bytes=a-b | a- | -n` is honoured → `206` +
  `content-range: bytes a-b/size`, end clamped to size. Multi-range: only
  the first spec is used. Unsatisfiable/malformed/non-`bytes=` → `416` +
  `content-range: bytes */size`, empty body. No `If-Range`. Empty file →
  200/206 with an empty body. Missing file → `FileNotFoundError` propagates
  → 500 (no 404 mapping).

```python
@app.get("/files/{name}")
async def download(request, name: str):
    return await darter.send_file(request, f"/data/{name}",
                                  filename=name, download=True)
# Range: bytes=5-9  -> 206, body bytes 5..9, content-range: bytes 5-9/<size>
```

## Websockets (WsFacade)

```python
def websocket(self, path: str, **opts: Any) -> Callable[..., Any]  # decorator
# handler signature: handler(request, ws)  -- positional only, sync or async
# NO path/query/DI injection: use request.path_params / request.query
def broadcast(self, room: str, message: str | bytes, *,
              skip_slow: bool = False) -> Any    # awaitable (coroutine or Future)
```

`**opts` go straight to `Router.add` (`name`, `stream_body`, `max_size`,
`allowed_types` are accepted but meaningless for websockets; `types=` /
`max_size="10MB"` are **not** converted here, unlike HTTP routes). The route
is registered as GET.

The `ws` object is `WsFacade` (`darter.app`; same API on both engines):

```python
class WsFacade:
    def __init__(self, impl: Any, app: App, *, rust: bool = False) -> None
    async def accept(self, *args: Any, **kwargs: Any) -> WsFacade
    async def send(self, data: str | bytes) -> None        # text / binary frame
    async def send_json(self, value: Any) -> None          # json.dumps -> text
    async def receive(self) -> tuple[Any, ...]             # see tuples below
    async def gate(self, name: str, timeout: float | None = None,
                   *, data: Any = None) -> Any            # see gate below
    def pause(self) -> None                                # sync
    def unpause(self) -> None                              # sync
    continue_flow = unpause                                # alias
    async def gate(self, name: str, data: Any = None, *,
                   timeout: float) -> Any   # Phase 4, both engines
    async def close(self, code: int = 1000, reason: str = "") -> None
    def join(self, room: str) -> None                      # sync
    def leave(self, room: str) -> None                     # sync
    def leave_all_rooms(self) -> None                      # sync
```

- The framework **accepts the handshake before calling the handler**, so
  `await ws.accept()` in a handler is a no-op returning `ws`. Consequently
  subprotocol selection (`ws.accept("chat")`) and reject-before-accept are
  **not available** through the facade; the facade also has no `ping()`,
  `reject()`, or `state`.
- `receive()` returns `("text", str)`, `("binary", bytes)`,
  `("pong", bytes)`, or **`("close", code, reason)` — a 3-tuple**.
  `kind, data = await ws.receive()` therefore raises `ValueError` on close;
  unpack defensively (below). Pings are auto-ponged and never returned.
  Abrupt disconnect → `("close", 1006, "connection closed")`. Fragmented
  messages are merged; max message 16 MiB (close 1009 beyond); invalid
  UTF-8 text → close 1002.
- `pause()` stops reading the socket (`receive()` blocks; TCP backpressure
  on the client) while `send*` keep flowing. `unpause()`/`continue_flow()`
  resumes; the backlog arrives in order. On the Rust engine both are
  fire-and-forget (the async impl is scheduled, not awaited by the caller).
  Pause is flow control; it does not suspend handler code.
- `gate(name, timeout=None, *, data=None)` pauses the handler exactly
  there until the client answers. Server sends text JSON
  `{"type": "gate", "name": name, "id": <per-connection seq>}` (plus
  `"data"` when given, `"timeout"` seconds when given); client replies
  `{"type": "gate_response", "name": name, "id": id, "value": v}` and
  `v` is returned (`"action"` alias when `value` absent; neither ->
  `None`; a reply without `id` matches the oldest pending gate of that
  name — echoing `id` is recommended so same-name reuse is unambiguous
  and late replies are harmless). Timeout -> `darter.GateTimeout`
  (`TimeoutError` subclass, `.name`/`.timeout`); disconnect/close while
  gated (or gate after close) -> `darter.GateClosed` (`ConnectionError`
  subclass, `.close_code`/`.close_reason`); cancelling the handler
  deregisters the waiter. Unknown/late `gate_response` frames are
  dropped and never reach `receive()` (the two `type` values are
  reserved); ordinary messages arriving while gated are buffered in
  order for `receive()` (bounded 1024, then reading pauses), a
  concurrent `receive()` task and room broadcasts keep working, and
  while `pause()`d the reply is not read until `unpause()` (timeout
  still fires). Same wire protocol on both engines (Python layer in
  `WsFacade`). `name` must be non-empty, `timeout` positive or `None`
  (`ValueError` otherwise).
- Rooms: `ws.join`/`ws.leave` are sync; membership is auto-removed when the
  handler exits. `await app.broadcast(room, msg, skip_slow=False)` sends to
  all members **including the sender** (no `exclude` on `App.broadcast`).
  Python engine: returns a coroutine; `skip_slow=True` writes without
  awaiting drain. Rust engine: returns a `Future`; `skip_slow` is ignored
  (no congestion signal) and failed sends drop the member. Before serving,
  `broadcast` raises `RuntimeError("app is not serving...")`. Known trap:
  engine choice for broadcast is by whether the Rust wheel is installed,
  not by which engine is serving — with the wheel installed but serving via
  `app.serve()` (Python), broadcast reaches nobody.
- Handler exceptions: the Python engine catches
  `ConnectionError`/`IncompleteReadError` silently; others propagate to the
  server guard (logged, connection closed); the Rust engine logs
  `ws_handler_failed`. Either way the socket is closed when the handler
  returns.

```python
@app.websocket("/ws/{session_id}")
async def socket(request, ws):
    await ws.accept()                       # no-op; framework already accepted
    room = f"chat:{request.path_params['session_id']}"
    ws.join(room)
    while True:
        msg = await ws.receive()
        if msg[0] == "close":               # ("close", code, reason)
            break
        kind, data = msg
        if kind == "text" and data == "/pause":
            ws.pause()
            app.spawn(_unpause_later(ws))   # sends still flow while paused
        elif kind == "text":
            await ws.send_json({"echo": data})
            await app.broadcast(room, f"chat: {data}")
```

### Sessions and resume

```python
@dataclass
class SessionEvent:                     # darter.sessions
    seq: int
    type: str
    data: Any
    ts: float = field(default_factory=time.time)
    def as_dict(self) -> dict[str, Any]     # {"seq", "type", "data", "ts"}

class SessionStore:                     # darter.sessions; app.sessions
    def __init__(self, persist: Any | None = None) -> None
    def append(self, session_id: str, type_: str, data: Any) -> SessionEvent
    def events(self, session_id: str, after_seq: int = 0) -> list[SessionEvent]
    def last_seq(self, session_id: str) -> int
    def trim_before(self, session_id: str, seq: int) -> int  # # removed (<= seq)
    # attribute: persist
```

- `app.sessions` is a ready `SessionStore()`; `seq` starts at 1 per session.
- **In-memory only, per process/worker.** `persist` is a sync callable
  `persist(session_id, event)` invoked on append — a write hook only; there
  is no load/replay-from-backend, so sessions do **not** survive worker
  death/deploys or span `workers > 1` unless you build that yourself. No
  expiry/TTL; unbounded growth until `trim_before`.
- Resume is a pattern, not a framework feature: the client reconnects with
  `?after=N` (websocket) or `Last-Event-ID` (SSE) and the handler replays
  `app.sessions.events(sid, after_seq=N)`.

```python
event = app.sessions.append(session_id, "token", token)
for e in app.sessions.events(session_id, after_seq=int(request.query.get("after", "0"))):
    await ws.send_json(e.as_dict())
```

### Low-level websocket (`darter.websocket`)

Not needed by handlers; this is the Python engine's framing layer.

```python
def websocket_accept_key(client_key: str) -> str
Message = tuple[str, Any] | tuple[str, int, str]
# constants: GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11",
# OP_CONT=0, OP_TEXT=1, OP_BINARY=2, OP_CLOSE=8, OP_PING=9, OP_PONG=10,
# NORMAL_CLOSE=1000, GOING_AWAY=1001, PROTOCOL_ERROR=1002,
# UNSUPPORTED_DATA=1003, MESSAGE_TOO_BIG=1009

class WebSocket:
    def __init__(self, reader: asyncio.StreamReader,
                 writer: asyncio.StreamWriter, request: Any) -> None
    async def accept(self, subprotocol: str | None = None) -> WebSocket
    async def reject(self, status: int = 400,
                     message: str = "bad handshake") -> None
    def pause(self) -> None
    def unpause(self) -> None        # continue_flow alias
    async def send(self, data: str | bytes) -> None
    async def send_json(self, data: Any) -> None
    async def ping(self, data: bytes = b"") -> None
    async def receive(self) -> Message
    async def close(self, code: int = NORMAL_CLOSE, reason: str = "") -> None
    # attrs: request, state ("connecting"|"open"|"closing"|"closed"),
    #        close_code: int | None, close_reason: str, max_message: int

class Rooms:
    def __init__(self) -> None
    def join(self, room: str, ws: WebSocket) -> None
    def leave(self, room: str, ws: WebSocket) -> None
    def leave_all(self, ws: WebSocket) -> None
    def members(self, room: str) -> list[WebSocket]
    async def broadcast(self, room: str, message: str | bytes, *,
                        exclude: WebSocket | None = None,
                        skip_slow: bool = False) -> None
```

## SSE

```python
def sse(self, path: str, **opts: Any) -> Callable[..., Any]   # decorator, GET only
# opts: retry: int | None = None (ms), keepalive: float | None = None (seconds)
#       stream_body also forwarded; any other opt silently dropped

@dataclass
class SSEEvent:                                  # top-level
    data: Any = ""
    event: str | None = None
    id: str | int | None = None
    retry: int | None = None
    def format(self) -> str

def sse_response(request: Request | None, source: AsyncIterator[Any], *,
                 retry: int | None = None,
                 keepalive: float | None = None) -> Response   # top-level

SSEValue = SSEEvent | str | dict                 # darter.sse only
```

- The handler gets normal HTTP injection (request/path/query/DI) and may
  be: an async generator function (yield `SSEEvent | str | dict` directly),
  a sync/async function returning an async iterator, or one returning a
  callable that produces an async iterator. All three work.
- Yielded items: `SSEEvent` as-is; `str` → `data: <str>`; `dict` → JSON
  `data:` (no event/id possible); anything else → `TypeError` mid-stream.
  Non-str `SSEEvent.data` is `json.dumps`-ed; multi-line data is split into
  multiple `data:` lines; wire field order is `retry`, `event`, `id`,
  `data`.
- Response: `text/event-stream`, `cache-control: no-cache`,
  `x-accel-buffering: no`; echoes the request's `Last-Event-ID` as the
  `x-last-event-id-seen` response header. For resume the handler reads
  `request.last_event_id()`.
- `retry=` on `@app.sse`/`sse_response` sends an initial `retry: N` line
  **plus an empty `data:` event** (`SSEEvent(retry=3000).format()` is
  `"retry: 3000\ndata: \n\n"`) — clients see one empty message. A per-event
  `SSEEvent(retry=N)` has the same shape attached to that event.
- `keepalive=S`: a `: keep-alive` comment every S idle seconds.
- Alternatives: return `darter.sse_response(request, source(), retry=3000,
  keepalive=15)` from any normal route, or return a bare async generator
  from a normal route (coerced to an SSE stream, but without
  retry/keepalive/the headers above).

```python
@app.sse("/chat/{session_id}/events", retry=3000, keepalive=15)
async def events(request, session_id: str):
    cursor = int(request.last_event_id() or 0)
    for e in app.sessions.events(session_id, after_seq=cursor):
        yield darter.SSEEvent(data=e.data, event=e.type, id=str(e.seq))
```

## Runtime

```python
# on App:
def spawn(self, coro: Any) -> Any
def schedule(self, seconds: float) -> Callable[..., Any]   # decorator

# darter.runtime only (NOT top-level, NOT App methods):
async def retry(func: Callable[..., Any], *args: Any, *,
                retries: int = 3, backoff: float = 0.1,
                max_backoff: float = 10.0, jitter: bool = True,
                exceptions: tuple[type[BaseException], ...] = (Exception,),
                **kwargs: Any) -> Any
class CircuitBreaker:
    def __init__(self, failure_threshold: int = 5,
                 reset_timeout: float = 10.0) -> None
    async def call(self, func: Callable[..., Any], *args: Any,
                   **kwargs: Any) -> Any
    # attrs: failure_threshold, reset_timeout,
    #        state ("closed" | "open" | "half-open")
async def run_blocking(func: Callable[..., Any], *args: Any,
                       **kwargs: Any) -> Any
class Scheduler:
    def __init__(self, logger: Any) -> None
    def every(self, seconds: float, job: Callable[[], Any]) -> None
    def start(self) -> None
    def start_on(self, loop: asyncio.AbstractEventLoop) -> None
    async def stop(self) -> None
```

- `app.spawn(coro)`: fire-and-forget; pass a **coroutine object**. Returns
  an `asyncio.Task` when a loop is running, else a
  `concurrent.futures.Future` (background loop thread, Rust engine).
  Exceptions are logged (`background_task_failed`), never raised to the
  caller. No cancellation/shutdown management.
- `@app.schedule(seconds)`: the job is zero-arg, sync or async; the
  **first run is after `seconds`** (sleep-then-run loop), then every
  `seconds` + job duration (drift, no alignment). Errors are logged
  (`scheduled_job_failed`) and the schedule continues. Started by
  `serve()`/`run()`; jobs registered after start begin immediately if a
  loop is running. The decorator returns the job. `app.scheduler` is the
  `Scheduler`; `await app.scheduler.stop()` halts it.
- `retry(func, *args, **kwargs)`: `func` is a callable (sync or async),
  **not** a coroutine object. `retries=3` means up to **4 attempts** total.
  The delay doubles from `backoff`, is capped at `max_backoff`, and jitter
  multiplies it by `0.5 + random()` when enabled. Only `exceptions` are
  retried; the last error is re-raised.
- `CircuitBreaker.call(func, ...)`: consecutive failures ≥
  `failure_threshold` → `state="open"`; calls then raise
  `ServiceUnavailable("circuit breaker open")` (503) until
  `reset_timeout`, then `"half-open"`: the next success closes and resets
  the count, the next failure re-opens. **Half-open admits every concurrent
  call**, not a single probe. Any `Exception` counts as a failure; a
  success resets the counter.
- `run_blocking(func, *args, **kwargs)`: runs `func` in the default
  thread-pool executor.

```python
from darter.runtime import CircuitBreaker, retry, run_blocking

app.spawn(send_email(user_id))                 # coroutine object

@app.schedule(60)
async def cleanup(): ...

result = await retry(fetch, url, retries=5, backoff=0.001)
breaker = CircuitBreaker(failure_threshold=2, reset_timeout=60.0)
value = await breaker.call(fetch, url)         # ServiceUnavailable when open
data = await run_blocking(cpu_heavy, payload)
```

### Upstream pooled client (`darter.runtime`)

```python
class Upstream:
    def __init__(self, base_url: str, *, pool_size: int = 16,
                 connect_timeout: float = 10.0,
                 breaker: CircuitBreaker | None = None,
                 retry_options: dict[str, Any] | None = None) -> None
    async def request(self, method: str, path: str, *,
                      body: bytes | None = None,
                      headers: dict[str, str] | None = None,
                      timeout: float = 120.0
                      ) -> tuple[int, dict[str, str], bytes]
    async def request_stream(self, method: str, path: str, *,
                             body: bytes | None = None,
                             headers: dict[str, str] | None = None
                             ) -> tuple[int, dict[str, str], _UpstreamBodyReader]
    # attrs: base_url, pool_size, connect_timeout, breaker, retry_options
    # reader: async read(size: int = 65536) -> bytes (b"" at end),
    #         async close() -> None (drain + return conn to pool),
    #         abort() -> None
```

- `base_url` must start with `http://`/`https://` (validated lazily on the
  first request, not in `__init__`); a path in it prefixes every request
  path. IPv6 literals are supported. Defaults: its own `CircuitBreaker()`
  and `retry_options={"retries": 2, "backoff": 0.2}` (passed to `retry`).
  **Retries apply to every method, including POST**, and wrap
  breaker+connect; `request()`'s `timeout` bounds the whole call including
  retries and body read; `request_stream()` has **no timeout parameter**.
- Response headers are a `dict` with lower-cased keys, duplicates collapsed
  (last wins). The request `body` is `bytes` only (no json/form helpers);
  `content-length` is auto-set only when the body is non-empty.
- The `request_stream` reader must be read to `b""` and
  `await reader.close()`-d to reuse the connection; `abort()` closes
  without pooling.

```python
from darter.runtime import Upstream

upstream = Upstream("https://api.example.com/v1", pool_size=2)
status, headers, body = await upstream.request("GET", "/hello")
status, headers, reader = await upstream.request_stream(
    "POST", "/chat", body=b'{"prompt": "hi"}',
    headers={"content-type": "application/json"})
while chunk := await reader.read():
    ...                       # stream tokens through
await reader.close()
```

### Workers and load shedding

- `app.run(host, port, workers=N)`: N processes on one port via
  SO_REUSEPORT, shared-nothing (rooms, sessions, app-scope DI, and the
  scheduler are per-worker). Rust engine: fork is required; without fork it
  warns (`workers_no_fork`) and runs 1 worker. Python engine:
  `multiprocessing` default context; children are daemons with no
  graceful-shutdown handling (and on spawn platforms the `App` must be
  picklable). `serve()` has no workers parameter (`reuse_port=True` lets
  you run several `serve()` listeners yourself).
- Load shedding (`darter.runtime.Shedder`, `app.shedder`):

```python
class Shedder:
    def __init__(self, soft_limit: int = 50_000,
                 hard_limit: int = 100_000) -> None
    def admit(self) -> bool     # False at hard limit
    def release(self) -> None
    # attrs: soft_limit, hard_limit, level (0 full | 1 degraded | 2 minimal)
```

  Python engine: per-connection `admit()`; at the hard limit the connection
  gets a bare `503` + close. `level` is advisory for handlers
  (`app.shedder.level`). There are **no `App(...)` parameters** for the
  limits — mutate `app.shedder.soft_limit`/`hard_limit` before serving, or
  replace `app.shedder`. The shedder is not passed to the Rust core from
  Python, so shedding does not apply there from Python's side. Level quirk:
  rising, level 1 at the soft limit and 2 at 90% of hard; falling, level
  stays 2 until busy drops below the soft limit, then jumps straight to 0
  (never 1).

```python
app.shedder.soft_limit = 10_000
app.shedder.hard_limit = 20_000
app.run("0.0.0.0", 8000, workers=4)
# in a handler: if app.shedder.level >= 1: degrade
```

## Errors

```python
def error(self, exc_type: type[BaseException]) -> Callable[..., Any]  # decorator
# handler signature: handler(exc) -> response-ish (sync or async); NO request arg
```

- `exc_type` must be an exception class, else `TypeError`. The most
  specific class in the exception's MRO wins. The return value is coerced
  like a handler return (including `(418, {...})`). Returning `None` falls
  through: `HTTPError` → default mapping; other exceptions → 500 (with
  `debug=True`: re-raise). A handler that itself raises → logged 500
  (debug: re-raise).
- An unhandled non-HTTP exception → `500 {"error": "Internal Server Error"}`
  (logged as `unhandled_error`), or re-raised with `debug=True`.

```python
class DomainError(Exception): ...

@app.error(DomainError)
async def handle_domain(exc: DomainError):     # sync def also OK
    return 418, {"domain": str(exc)}

@app.get("/gone")
async def gone():
    raise darter.HTTPError("gone", status=410)
```

Exception types (`darter.errors`; starred = also top-level):

```python
class HTTPError(Exception):                    # *
    status = 500
    default_message = "Internal Server Error"
    def __init__(self, message: str | None = None, *,
                 status: int | None = None,
                 headers: dict[str, str] | None = None) -> None
    # attrs: message: str, status: int, headers: dict[str, str]
class HTTPException(HTTPError): ...            # alias, NOT top-level
class BadRequest(HTTPError):          status = 400   # *
class Unauthorized(HTTPError):        status = 401   # *
class Forbidden(HTTPError):           status = 403   # *
class NotFound(HTTPError):            status = 404   # *
class MethodNotAllowed(HTTPError):    status = 405   # *
class RequestTimeout(HTTPError):      status = 408   # NOT top-level
class PayloadTooLarge(HTTPError):     status = 413   # *
class UnsupportedMediaType(HTTPError):status = 415   # *
class ServiceUnavailable(HTTPError):  status = 503   # *

def error_response(status: int, message: str,
                   headers: dict[str, str] | None = None) -> Response
def default_error_handler(exc: HTTPError) -> Response

class ErrorHandlerRegistry:
    def register(self, exc_type: type[BaseException],
                 handler: Callable[[Any], Any]) -> None
    def handler_for(self, exc: BaseException) -> Callable[[Any], Any] | None
```

The default error body is `{"error": message}` JSON with the exception's
status and headers. Other top-level exceptions: `ConfigError` (config) and
`ProviderError` (DI).

## Logging

```python
# App(access_log=..., log_level=..., log_sink=...)  -- see App above

class Logger:                                    # darter.logs, app.logger
    def __init__(self, name: str = "darter", level: Level = 20,
                 sink: Callable[[dict[str, Any]], None] | None = None,
                 fields: dict[str, Any] | None = None) -> None
    def bind(self, **fields: Any) -> Logger
    def set_level(self, level: str | Level) -> None
    def enabled_for(self, level: Level) -> bool
    def log(self, level: str, event: str, **fields: Any) -> None
    def debug(self, event: str, **fields: Any) -> None
    def info(self, event: str, **fields: Any) -> None
    def warning(self, event: str, **fields: Any) -> None
    def error(self, event: str, **fields: Any) -> None
    # attrs: name, level, fields

Level = int
LEVELS = {"debug": 10, "info": 20, "warning": 30, "error": 40}
AccessLogSetting = bool | float
def normalize_access_log(value: Any) -> AccessLogSetting
def access_log_from_env() -> AccessLogSetting | None
def level_from_env(default: str = "info") -> Level
```

- Records are JSON lines — `{"ts", "level", "logger", "event", ...fields}`
  — written to stdout synchronously by default; sink exceptions are
  suppressed. `app.logger.info("event", key=value)` works anywhere;
  `bind(**fields)` returns a logger with those fields on every record.
- Lifecycle/error events: `listening`, `unhandled_error`,
  `error_handler_failed`, `background_task_failed`, `scheduled_job`
  (debug), `scheduled_job_failed`, `ws_handler_failed` (Rust),
  `dispatch_failed`, `workers_no_fork`, `startup_hooks_skipped`.
- **The access log is OFF by default.** Opt in with
  `App(access_log=True)` (every request), `App(access_log=0.1)`
  (deterministic 1-in-10 sampling), `"1"`/`"true"`/`"yes"`/`"on"`,
  `"0.1"`, a config `access_log` key, or the `DARTER_ACCESS_LOG` env var.
  Precedence: argument > env > config > off. Normalization: `<= 0` →
  `False`, `>= 1` → `True`, a float in between is the sample rate; an
  invalid string → `ValueError`, other types → `TypeError`.
- An access record has event `"request"` with a bound `request_id` (12 hex
  chars), `method`, `path`, plus `status` and `duration_ms`. Static routes
  and 404/405 produce no access line; websocket connections produce none
  either.

```python
records: list[dict] = []
app = darter.App(access_log=0.1, log_sink=records.append, log_level="debug")
app.logger.info("example_ready", hint="try /ws/demo")
```

## Phase 5 building blocks

Main names are top-level exports; tutorials carry the worked examples
(`tutorial/auth.md`, `tutorial/rate-limit-idempotency-cache.md`,
`tutorial/pagination-jobs-webhooks-storage.md`,
`tutorial/tenancy-audit-flags-admin.md`). Honest limits first:
kernel stores, the API-key store, flags and audit state are
**per worker process**; durable jobs are **single-host SQLite**;
S3 `put` is **single-part, buffered in memory**; RS256/ES256 JWT
needs the **`auth` extra** (cryptography); the admin page is
**deny-by-default** (404 without a token).

```python
# darter.auth — verify tokens your IdP issues; darter does not run
# the OAuth dance for your app (Swagger Authorize does, see below).
oauth = OAuth2Config(issuer, audience=None, authorization_url=None,
                     token_url=None, jwks_url=None, refresh_url=None,
                     scopes={}, flows=("authorization_code",
                                        "client_credentials"),
                     client_id=None)  # client_id: Swagger prefill only
verifier = JWTVerifier(config=None, *, issuer=None, audience=None,
                       jwks=None, jwks_fetcher=None, hs256_secret=None,
                       algorithms=None, leeway=60.0, required_scopes=(),
                       require_sub=True, clock=time.time)
await verifier.verify(token, scopes=()) -> User  # 401/403/503 problem
verifier.dependency(*required_scopes)            # Depends factory
verifier.middleware(exclude_paths=(), required_scopes=())
app.add_security_scheme("oauth2", oauth.security_scheme(verifier))
@app.get("/items", security=[{"oauth2": ["read:items"]}])  # route
# scopes reach the verifier; missing scope -> 403, bad token -> 401,
# JWKS down with no usable cache -> 503.
# Swagger: /docs gets initOAuth (PKCE S256) + oauth2RedirectUrl and
# darter serves <docs>/oauth2-redirect whenever an oauth2 scheme is
# registered (App(oauth=oauth) also works). Register
# <origin><docs>/oauth2-redirect as a redirect URI with the IdP.
ApiKeyStore(*, max_keys=..., clock=...)  # .add/.generate/.revoke/
# .verify(raw_key, scopes=()) -> User|None (403 if scope missing)
# .dependency(*scopes, header="X-API-Key"), .security_scheme(header=)
SessionAuth(secrets, *, cookie_name=..., csrf_cookie_name=...,
            csrf_header=..., max_age=..., secure=True,
            same_site=..., path="/", domain=None, clock=...)
# .issue(response, user) / .require(request) / .verify_csrf(request,
# session) / .dependency(*scopes, csrf=False) / .middleware(...)
MultiHeaderAuth([HeaderToken(header, verify=..., scopes=...), ...])
require_scopes(*required, state_key="auth")  # Depends guard, 401/403
sign_hs256(claims, secret, *, kid=None, headers=None)  # tests/internal
pkce_pair() -> (verifier, challenge)

# darter.kernel — Rust stores when the wheel is present, identical
# Python fallback otherwise; kernel_backend() -> "rust"|"python".
TokenBucketRateLimiter(limit, window=60.0, *, burst=None,
                       refill_per_sec=None, max_keys=..., shards=...,
                       backend="auto", clock=None)
limiter.try_acquire(key, cost=1) -> Decision(allowed, remaining,
# retry_after, reset_after, limit, capacity)
app.add_middleware(TokenBucketMiddleware(limit, window=60.0, *, key=None,
                                        cost=..., exclude_paths=(),
                                        backend="auto", ...))
app.add_middleware(IdempotencyMiddleware(ttl=..., *, header=
                   "idempotency-key", required=False, backend="auto",
                   ...))  # replay stored response for same key+body
@cache(ttl=60.0, *, swr=0.0, max_entries=1024, vary=(), key=None,
       statuses=(200,), backend="auto")   # single-flight
# key extractors: ip_key(), header_key(name), api_key_key(),
# tenant_key(), user_key(), composite_key(*extractors)

# darter.pagination — signed keyset cursors (not offset).
page(items, *, cursor=None, limit=None, key=None, codec=None,
     secret=None, default_limit=20, max_limit=100) -> Page
sqlite_page(conn, *, table, order_by, columns=("*",), cursor=None,
            limit=None, where=None, params=(), codec=None, ...) -> Page
Page.items / .limit / .next_cursor / .prev_cursor / .has_next /
# .has_prev / .to_dict()
CursorCodec(secret, *, max_age=None, clock=...)  # sign/verify cursors

# darter.jobs — durable, single-host SQLite, at-least-once.
queue = JobQueue(path, *, lease_seconds=..., backoff_base=...,
                 backoff_max=..., jitter=True, clock=..., rand=...)
queue.enqueue(name, payload=None, *, delay=0.0, run_at=None,
              priority=0, max_attempts=3, idempotency_key=None) -> str
# (the job id; queue.get(id) -> Job)
worker = JobWorker(queue, handlers=None, *, concurrency=...,
                   poll_interval=..., worker_id=None, heartbeat=...)
@worker.handler("send_email")
async def send_email(job): ...
await worker.run_forever()  # or run_once() in tests
queue.dead_letters() / .requeue_dead(id) / .metrics() / .close()

# darter.webhooks — HMAC-signed deliveries with retries + DLQ.
dispatcher = WebhookDispatcher(sender=None, *, retry_schedule=...,
                               max_attempts=..., timeout=..., ...)
await dispatcher.deliver(url, *, event, payload, secret) -> Delivery
from darter.webhooks import sign, verify  # receiver-side check on
# the raw body bytes; stale timestamps rejected (tolerance=300s)

# darter.storage — one interface, local disk or S3 (SigV4, stdlib).
LocalStorage(root, *, max_size=..., allowed_content_types=None,
             secret=None, base_url=None)
S3Storage(bucket, *, region=..., access_key=..., secret_key=...,
          session_token=None, endpoint=None, max_size=..., ...)
await storage.put(key, data, content_type=None) / .get(key) /
# .stream(key) / .delete(key) / .exists(key) / .info(key) /
# .list(prefix) / .presign_get(key, expires_in=3600) /
# .presign_put(key, expires_in=3600, content_type=None)

# darter.tenancy / audit / flags / admin
app.add_middleware(TenantMiddleware(tenants, *, strategies=("header",),
                   header="x-tenant-id", base_domain=None,
                   path_prefix=None, jwt_claim=None, jwt_verifier=None,
                   base_config=None, default_tenant=None,
                   on_unknown="reject", on_missing=..., ...))
current_tenant() / current_tenant_id() / tenant_config() /
require_tenant(allowed=None)   # contextvar-backed, per request
audit = AuditLog(sinks, *, fail_closed=False)
app.add_middleware(AuditMiddleware(audit, *, methods=..., ...))
audit.record(*, actor, action, resource, outcome='success', ...)
audit.query(actor=..., tenant_id=..., outcome=..., limit=100)
# sinks: MemorySink(maxlen=...), JsonlSink(path, max_bytes=...),
# CallbackSink(fn); redact(value) masks secrets (used by admin too)
flags = Flags(definitions, *, env_prefix="DARTER_FLAG_", environ=None,
              source=None, unknown_default=False, max_flags=...)
flags.is_enabled(name, tenant=None, user=None) / .guard(name) /
# .kill()/.unkill()/.reload()/.snapshot()/.metrics()
app.mount_admin(path="/admin", *, token=None, providers=None, ...)
# deny-by-default: no/wrong token -> 404; token via Authorization:
# Bearer or X-Admin-Token only. request.state["route_path"] holds
# the route pattern (set before outer middleware, HTTP + websockets).
```

## Absences

Deliberate or not-yet-built — do not code against these:

- OpenAPI has no DTO layer or Scalar UI (schema + Swagger/ReDoc +
  security schemes only).
- Body validation covers model params only; untyped handlers still do
  `await request.json()` + their own checks.
- No user database or password hashing, and darter does not run the
  OAuth login flow for your app: `darter.auth` verifies JWTs/API keys/
  sessions your IdP or app issued (Swagger Authorize does run the
  PKCE redirect for docs). Session cookies are stateless signed
  cookies, not a server-side session store.
- No `app.url_for` (use `app.router.url_for`), no `APIRouter`-style route
  grouping/includes.
- No `{id:int}` converters (only final-segment `{name:path}` catch-all),
  optional segments, or regex routes.
- No form parameter injection; no multi-value query params.
- Rate limiting/idempotency/cache are per-worker in-memory (no
  shared-store/global limit unless you pass a shared `store=`);
  `app.spawn`/`BackgroundTasks` are in-process — durable work is
  `darter.jobs` (single-host SQLite, not cross-host); templates render
  synchronously (no async rendering or template reload).
- No websocket subprotocol selection, reject-before-accept, or `ping()` on
  the handler facade (`WsFacade`); no config value coercion; no
  durable/cross-worker session backend; no TLS/HTTP2 (proxy in front).
