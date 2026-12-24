# Darter API surface (verified against repo, 0.1.x)

Source of truth order: installed package → `darter/__init__.py` exports
→ `docs/tutorial/*.md` → module source. This file is a map, not a
substitute: grep the export list before importing anything.

## App

```python
import darter
app = darter.App(title="API", version="1.0.0")   # docs on by default
@app.get("/users/{user_id}")
async def get_user(user_id: int, limit: int = 10):
    return {"id": user_id, "limit": limit}
# run: darter run app:app --workers 4   |   app.run("0.0.0.0", 8000, workers=4)
```

`App(...)` key options: `config=, config_schema=, env=, max_body=,
log_level=, log_format=, access_log=, debug=, handler_loops=, title=,
version=, description=, docs=, openapi_path=, docs_path=, redoc_path=,
max_connections=, shed_at=, queue_timeout=, cors=, problem_details=,
request_timeout=, shutdown_timeout=, shutdown_delay=, lifespan=,
templates=, proxy_headers=, health_routes=, idle_timeout=, security=,
oauth=, prefix= (alias root_path=)`.

Methods: `get/post/put/patch/delete/head/options/route`,
`static_route/static/health_route/ready_route/static_files`,
`websocket`, `middleware/add_middleware/add_cors/add_request_id/
add_gzip/add_rate_limit`, `error`, `provide/override`,
`on_startup/on_shutdown/on_start`, `add_security_scheme`,
`mount_admin`, `add_readiness_check`, `set_templates/render`,
`schedule/spawn/background`, `broadcast`, `has_rust_core()`,
`run(host, port, workers=)`, `serve(host, port)` (Python engine).

Route opts include `security=`, `timeout=`, upload `max_size=/types=`,
`stream_body=True` — confirm exact names in `docs/tutorial/` for the
feature you use.

## Imports

Top-level (`import darter`): `App, Depends, DI, Request, Response,
Header, Cookie, Query, CORSConfig`, errors (`HTTPError, BadRequest,
Unauthorized, Forbidden, NotFound, MethodNotAllowed, Conflict,
ValidationError, PayloadTooLarge, UnsupportedMediaType,
TooManyRequests, GatewayTimeout, ServiceUnavailable`), security
(`bearer, api_key, oauth2, bearer_dependency, api_key_dependency,
SecurityScheme`), auth (`OAuth2Config, JWTVerifier, JWKSClient, User,
require_scopes, ApiKeyStore, ApiKeyRecord, generate_api_key,
hash_api_key, HeaderToken, MultiHeaderAuth, Session, SessionAuth,
sign_hs256, pkce_pair, precheck_jwt`), kernel (`TokenBucketMiddleware,
TokenBucketRateLimiter, KernelRateLimitMiddleware,
IdempotencyMiddleware, IdempotencyStore, cache, ip_key, header_key,
api_key_key, tenant_key, user_key, composite_key, kernel_backend`),
pagination (`page, paginate_list, sqlite_page, Page, CursorCodec,
InvalidCursor, clamp_limit`), jobs (`Job, JobQueue, JobStore,
JobWorker`), webhooks (`WebhookDispatcher, Delivery`), storage
(`LocalStorage, S3Storage, Storage, ObjectInfo` + errors), tenancy
(`Tenant, TenantMiddleware, current_tenant, current_tenant_id,
require_tenant, tenant_config, tenant_context`), audit (`AuditLog,
AuditMiddleware, AuditEvent, MemorySink, JsonlSink, CallbackSink,
query_events, redact`), flags (`Flag, Flags`), admin (`mount_admin,
make_admin_handler, collect_admin_snapshot`), config (`load_config,
validate, apply_env_overrides, ConfigError`), files (`send_file,
parse_size, validate_type`), SSE (`SSEEvent, sse_response`),
background (`BackgroundTask, BackgroundTasks`), middleware
(`GZipMiddleware, RateLimitMiddleware, RequestIdMiddleware`),
websocket errors (`GateTimeout, GateClosed`).

Submodules for the rest: `darter.testing.TestClient`,
`darter.runtime` (retry, CircuitBreaker, Upstream, run_blocking),
`darter.sessions.SessionStore`, `darter.logs.Logger`,
`darter.files.MultipartParser/UploadGuard`, `darter.http.Headers`.

## CLI

```
darter run app:app --host 0.0.0.0 --port 8000 --workers 4
darter run app:create_app --factory
darter run app:app --reload        # development only
python -m darter run app:app
```

## Docs in repo

`docs/tutorial/`: routes, dependency-injection, depends-validation,
config, openapi, logging, middleware-errors, battle-ready, auth,
rate-limit-idempotency-cache, pagination-jobs-webhooks-storage,
tenancy-audit-flags-admin, modern-apps, testing, uploads-downloads,
websockets, sse, background-jobs, static-fast-path, workers-scaling.
Plus `docs/faq.md` (pitfalls), `docs/status.md` (honest shipped/
partial), `docs/docker.md`, `docs/ecs.md`, `docs/benchmarks.md`,
`llms.txt` / `docs/llms-full.txt` for agent consumption.
Live: https://pratyush581.github.io/darter/
