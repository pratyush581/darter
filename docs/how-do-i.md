# How do I…? (feature map)

Every supported feature, in the words you'd search for, with the exact
API and the page that explains it. If it isn't on this page, Darter
probably doesn't do it yet — check [Honest status](status.md).

## Requests & responses

| How do I…? | API | Page |
|---|---|---|
| Add an endpoint | `@app.get("/path")` (post/put/patch/delete/head/options, `@app.route(path, methods=(...))` for custom methods) | [Routes](tutorial/routes.md) |
| Get a path / query value | `{user_id}` + `user_id: int`; query = parameter with a default | [Routes](tutorial/routes.md) |
| Catch the rest of a path | Final segment `{file_path:path}` (slashes included, may be empty) | [Routes](tutorial/routes.md#methods-and-route-options) |
| Rename a query/header/cookie param | `limit: int = darter.Query(10, alias="n")`, `darter.Header(...)`, `darter.Cookie(...)` | [Depends & validation](tutorial/depends-validation.md) |
| Accept a typed JSON payload | Annotate a parameter with a dataclass / TypedDict / pydantic / msgspec model — validated, 422 on bad input | [Depends & validation](tutorial/depends-validation.md#body-model-validation) |
| Return a typed response | Annotate `-> UserOut` and return `UserOut(...)` — serialized to JSON and documented as the OpenAPI response schema (dict/tuple returns also work, e.g. `return 201, {...}`) | [Routes](tutorial/routes.md#basic-example-typed-payload-and-response-classes) |
| Set status / headers / cookies | Return `(201, {...})`, or `darter.Response.json(data, status=201, headers={...})` + `resp.set_cookie(...)` / `resp.delete_cookie(...)` | [Routes](tutorial/routes.md#what-you-can-return) |
| Redirect / HTML / plain text / empty | `Response.redirect(url)`, `Response.html(...)`, `Response.text(...)`, `Response.empty()` (204) | [Routes](tutorial/routes.md#what-you-can-return) |
| Stream a response | `Response.stream(async_gen)` or return an async generator (SSE) | [SSE](tutorial/sse.md) |
| Read a form post | `await request.form()` (urlencoded); files are multipart — see uploads | [Routes](tutorial/routes.md#advanced-the-raw-request) |
| Raise an error | `raise darter.NotFound("...")` (BadRequest/Unauthorized/Forbidden/Conflict/TooManyRequests/…); custom: `@app.error(MyError)` | [Middleware & errors](tutorial/middleware-errors.md) |
| Build a URL for a route | `app.router.url_for("user", user_id=42)` with `name="user"` on the route (no `app.url_for`) | [Routes](tutorial/routes.md) |
| Group routes / mount under a prefix | Helper functions taking `app`, or `App(prefix="/api")` (no APIRouter yet) | [Battle-ready](tutorial/battle-ready.md) |
| Serve static files | `app.static_files("/static", "static/")` (ETag/304/Range/HEAD) | [Modern apps](tutorial/modern-apps.md#static-files) |
| Serve a fixed response at Rust speed | `app.static_route(...)`, `@app.static(...)`, `app.health_route()` | [Static fast path](tutorial/static-fast-path.md) |
| Render a template | `App(templates="templates/")` or `app.set_templates(engine)`, then `return app.render("index.html", {...}, request=request)` | [Modern apps](tutorial/modern-apps.md#templates) |

## Docs, config, logging

| How do I…? | API | Page |
|---|---|---|
| See Swagger / ReDoc / schema | `/docs`, `/redoc`, `/openapi.json` (on by default); `app.openapi_schema()` in code | [OpenAPI](tutorial/openapi.md) |
| Tag / summarise / set documented status | `tags=[...]`, `summary="..."`, `status_code=201` on the route (wire status still comes from your return) | [OpenAPI](tutorial/openapi.md) |
| Turn docs off / move them | `App(docs=False)`, `docs_path=` / `openapi_path=` / `redoc_path=None` | [OpenAPI](tutorial/openapi.md#configuration) |
| Load config, dev vs prod | `App(config="config/{env}.toml", env="prod")`, `DARTER_ENV`, `DARTER_DB__URL` overrides, `app.config.db.url` | [Config](tutorial/config.md) |
| Validate config shape | `App(config=..., config_schema=MyDataclass)` | [Config](tutorial/config.md) |
| Log with request context | `app.logger`, `bind_context(...)`, JSON or pretty, per-module levels | [Logging](tutorial/logging.md) |
| Turn on the access log | `App(access_log=True)` / `DARTER_ACCESS_LOG=1` (off by default, sampled) | [Logging](tutorial/logging.md) |

## Dependencies & middleware

| How do I…? | API | Page |
|---|---|---|
| Inject a service by type | `app.provide(Database, factory, scope="app"\|"request"\|"transient")` + `db: Database` parameter | [DI](tutorial/dependency-injection.md) |
| Inject with a factory + teardown | `Depends(factory)`; generator factories tear down after the response; nesting works | [Depends & validation](tutorial/depends-validation.md) |
| Override a dependency in tests | `app.override(Database, fake_factory)` | [Testing](tutorial/testing.md) |
| Add middleware | `@app.middleware` (inner, wraps handler) / `app.add_middleware(...)` (outer, wraps error mapping too) | [Middleware & errors](tutorial/middleware-errors.md) |
| CORS / request-id / gzip | `app.add_cors(...)`, `app.add_request_id()`, `app.add_gzip()` | [Battle-ready](tutorial/battle-ready.md), [Modern apps](tutorial/modern-apps.md) |
| Rate-limit (simple / kernel) | `app.add_rate_limit(...)`; production: `TokenBucketMiddleware` (alias `KernelRateLimitMiddleware`) keyed by ip/api-key/tenant/user | [Rate limiting](tutorial/rate-limit-idempotency-cache.md) |

## Auth & production safety

| How do I…? | API | Page |
|---|---|---|
| Protect a route with a token | Security scheme for docs + `Depends` enforcement; `api_key_dependency` / `bearer_dependency` | [Battle-ready](tutorial/battle-ready.md), [Modern apps](tutorial/modern-apps.md) |
| OAuth2 / JWT login, Swagger Authorize | `darter.auth` OAuth2Config + JWTVerifier (JWKS, PKCE redirect at `/docs/oauth2-redirect`) | [Auth](tutorial/auth.md) |
| API keys / multiple header tokens | `ApiKeyStore` (hashed, rotation), `MultiHeaderAuth` | [Auth](tutorial/auth.md) |
| Session cookie + CSRF | `SessionAuth` (signed cookie) | [Auth](tutorial/auth.md) |
| Require scopes | `require_scopes("read", ...)` dependency; route `security=` documents it | [Auth](tutorial/auth.md) |
| Health vs readiness | Auto-installed: `GET /healthz` + `/readyz` (opt out `App(health_routes=False)`); add checks with `app.add_readiness_check("db", check)` | [Battle-ready](tutorial/battle-ready.md) |
| Timeouts / body limits | `App(request_timeout=..., max_body=...)`, per-route `timeout=` / `max_body=` | [Battle-ready](tutorial/battle-ready.md) |
| Graceful shutdown | SIGTERM drain: `shutdown_delay` + `shutdown_timeout` | [Battle-ready](tutorial/battle-ready.md), [ECS](ecs.md) |
| Problem-details errors | On by default (RFC 7807); `App(problem_details=False)` for legacy shape | [Battle-ready](tutorial/battle-ready.md) |
| Behind a proxy / ALB | `App(prefix="/api")` or `root_path=`, `proxy_headers=True` | [Battle-ready](tutorial/battle-ready.md), [ECS](ecs.md) |

## Realtime, files, background work

| How do I…? | API | Page |
|---|---|---|
| Websocket chat / rooms / broadcast | `@app.websocket("/ws")`, `ws.send_json`, rooms, `app.broadcast(...)` | [Websockets](tutorial/websockets.md) |
| Pause a websocket / wait for approval | `ws.pause()` / `ws.unpause()` flow control; `await ws.gate("approve", timeout=120)` | [Websockets](tutorial/websockets.md) |
| Resume after a drop | Websocket session log; SSE `Last-Event-ID` | [Websockets](tutorial/websockets.md), [SSE](tutorial/sse.md) |
| Server-Sent Events | `@app.sse("/events")` async generator, typed `SSEEvent`, retry/keepalive | [SSE](tutorial/sse.md) |
| Upload with size/type limits | Route options `max_size="10MB"`, `types=["image/*", ".pdf"]`; streaming for large files | [Uploads & downloads](tutorial/uploads-downloads.md) |
| Download / range / resume | `await darter.send_file(request, path, download=True)` (206 Range) | [Uploads & downloads](tutorial/uploads-downloads.md) |
| Run work after the response | `BackgroundTasks` parameter or `Response(background=...)` | [Modern apps](tutorial/modern-apps.md) |
| Fire-and-forget / periodic | `app.spawn(coro)`, `app.background(fn, *args)`, `@app.schedule(seconds)` | [Background jobs](tutorial/background-jobs.md) |
| Retry / circuit-break / call upstream | `darter.runtime`: `retry`, `CircuitBreaker`, `Upstream`, `run_blocking` (not top-level names) | [Background jobs](tutorial/background-jobs.md) |
| Durable jobs that survive restarts | `darter.jobs` JobQueue + JobWorker (SQLite, leases, dead letters; single-host) | [Pagination, jobs, webhooks, storage](tutorial/pagination-jobs-webhooks-storage.md) |

## Data & platform building blocks

| How do I…? | API | Page |
|---|---|---|
| Paginate a list / SQL table | `paginate_list(...)`, `sqlite_page(...)`, signed cursors, `Page.to_dict()` | [Pagination…](tutorial/pagination-jobs-webhooks-storage.md) |
| Make POST retries safe | `IdempotencyMiddleware` (Idempotency-Key replay / 409 / 422) | [Rate limiting…](tutorial/rate-limit-idempotency-cache.md) |
| Cache a function/response | `@cache(ttl=..., swr=...)` single-flight | [Rate limiting…](tutorial/rate-limit-idempotency-cache.md) |
| Send signed webhooks / verify incoming | `WebhookDispatcher` (HMAC, retries, dead letters) + receiver verify helper | [Pagination…](tutorial/pagination-jobs-webhooks-storage.md) |
| Store files local ⇄ S3 | `LocalStorage` / `S3Storage`: `put/get/stream/delete/exists/info/list`, `presign_get/presign_put` | [Pagination…](tutorial/pagination-jobs-webhooks-storage.md) |
| Multi-tenancy | `TenantMiddleware` (header/subdomain/path/JWT), `current_tenant()`, per-tenant config | [Tenancy…](tutorial/tenancy-audit-flags-admin.md) |
| Audit log | `AuditMiddleware` / `AuditLog` with redaction and bounded sinks | [Tenancy…](tutorial/tenancy-audit-flags-admin.md) |
| Feature flags | `Flags`: env/config, per-tenant/user, %-rollout, kill switch, `flags.guard(...)` | [Tenancy…](tutorial/tenancy-audit-flags-admin.md) |
| Admin page | `app.mount_admin()` — deny-by-default, 404 without token | [Tenancy…](tutorial/tenancy-audit-flags-admin.md) |

## Run, test, scale

| How do I…? | API | Page |
|---|---|---|
| Run without main.py | `darter run app:app --workers 2` (`--factory`, `--reload` dev-only, `$HOST`/`$PORT`) | [Modern apps](tutorial/modern-apps.md) |
| Startup/shutdown hooks | `App(lifespan=...)`, `@app.on_startup`, `@app.on_shutdown` | [Modern apps](tutorial/modern-apps.md) |
| Test without a server process | `from darter.testing import TestClient` — `client.get/post(json=...)`, `body=` for raw/form/multipart (no `data=`) | [Testing](tutorial/testing.md) |
| Scale with workers | `app.run(workers=N)` SO_REUSEPORT; per-worker state caveats | [Workers & scaling](tutorial/workers-scaling.md) |
| Shed load instead of dying | `max_connections`, `shed_at`, `queue_timeout` → 503 + Retry-After | [Workers & scaling](tutorial/workers-scaling.md) |
| Docker / ECS Fargate | uv Dockerfile; ALB drain timers, health checks, Graviton caveat | [Docker](docker.md), [ECS](ecs.md) |
| Check the Rust core is active | `app.has_rust_core()` | [Concepts](concepts.md) |
| Migrate from FastAPI / Litestar | Mapping tables + honest gaps | [FAQ & migration](faq.md) |
| Teach my coding agent Darter | Installable skill + `llms.txt` | [Coding-agent skill](agent-skill.md) |
