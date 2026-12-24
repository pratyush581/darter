# Migrating to darter without losing features

Leading word: **ledger**. The migration is done when every ledger row is
checked off by tool output — not when the new app "looks complete".

## 1. Inventory ledger

Create `MIGRATION-LEDGER.md` in the target repo before writing code.
Harvest mechanically, not from memory:

- Routes: old framework's route table + `GET /openapi.json` paths.
  FastAPI/Starlette: `[(r.path, r.methods) for r in app.routes]`.
  Litestar: `app.routes`. Flask: `app.url_map`.
- Per route: params (path/query/header/cookie), body model, response
  model + status codes, auth + scopes, tags, deprecation.
- DI providers, middleware (order matters — record it), exception
  handlers, lifespan/startup/shutdown hooks, background/scheduled jobs,
  websocket/SSE endpoints, uploads/downloads, static mounts, templates,
  config keys + env vars, external calls (DB, queues, webhooks sent).
- Tests: count and names. Golden responses for untested routes.

Columns: `item | old location | darter equivalent | status | evidence`.
Status starts `assumed`; only tool output moves it to `verified`.
Done when: ledger route count == framework route count, quoted.

## 2. Characterize

Run old suite green and save output. Snapshot old `/openapi.json` to
`openapi-before.json`. Capture golden request/response pairs (status,
headers that matter, body) for every route without a test, including
error cases (401/403/404/422) — error shapes are features too.
Note deliberate behaviour changes separately (e.g. RFC 7807 bodies);
each needs an explicit decision row, never a silent diff.

## 3. Strangler setup

Darter app in the same repo (or beside it), same paths, own port.
Proxy (nginx/ALB/path rules) sends migrated prefixes to darter, rest to
the old app. Shared database, additive-only schema changes. Old app
remains the rollback target until cutover. Migrate in route groups
(one resource / one blueprint / one router at a time), lowest-risk first,
auth last-but-one, websockets/uploads last (most behavioural surface).

## 4. Mapping tables

### Routes & params

| Old | Darter |
|---|---|
| FastAPI `@app.get("/x/{id}")`, `APIRouter(prefix=)` | `@app.get("/x/{id}")`; prefix via `App(prefix=)` or repeat path prefix per group |
| Litestar `@get("/x/{id:int}")`, `Router` | `@app.get("/x/{id}")` + `id: int` annotation converts |
| Flask `@app.route("/x/<int:id>")` | `@app.get("/x/{id}")` + `id: int` |
| Starlette `Route("/x/{id}", handler)` | decorator form above |
| Query `limit: int = 10` / `Query(...)` | `limit: int = 10`; `Annotated[int, darter.Query()]` |
| `Header(...)` / `Cookie(...)` | `Annotated[str, darter.Header()]` / `darter.Cookie()` |
| Path catch-all `{p:path}` | same syntax, final segment |
| `response_model=` | return the model/dict; declare in OpenAPI via route opts — verify schema in diff step |
| Status code decorator | return `(201, body)` tuple |
| `HTTPException(404, detail)` | `raise darter.NotFound(detail)` (etc.) |
| Exception handler | `@app.error(ExcType)` |

### Body validation

| Old | Darter |
|---|---|
| Pydantic `BaseModel` body param | keep the model; annotate the parameter — validated, 422 |
| Litestar dataclass DTO | dataclass/TypedDict/msgspec Struct parameter |
| Flask `request.get_json()` + manual checks | model parameter, or `await request.json()` + checks (catch decode error → `BadRequest`) |
| Form fields | `await request.form()` / parts (check repo docs) |

### DI

| Old | Darter |
|---|---|
| FastAPI `Depends(fn)` | `darter.Depends(fn)` |
| Litestar `dependencies={"x": Provide(fn)}` | `app.provide(Type, fn, scope=...)`, inject by type |
| Flask app-context globals / extensions | `app.provide(...)` app-scope; `app.state` for simple values |
| Test overrides `dependency_overrides` | `app.override(Type, factory)`; restore `app.providers.reset_overrides()` |
| Yield-dependency teardown | generator factory — teardown runs |

### Middleware & cross-cutting

| Old | Darter |
|---|---|
| Starlette `BaseHTTPMiddleware` / pure ASGI | `@app.middleware` / `app.add_middleware(fn)` — HTTP dispatched routes only |
| `CORSMiddleware` | `app.add_cors(origins, ...)` / `App(cors=...)` |
| GZip / request-id | `app.add_gzip()` / `app.add_request_id()` |
| Rate limit (slowapi etc.) | `TokenBucketMiddleware` (kernel) — note per-worker multiplication |
| Lifespan / startup events | `App(lifespan=...)`, `@app.on_startup/@app.on_shutdown` |
| BackgroundTasks | `app.background(fn, ...)` |
| Celery/RQ scheduled | `@app.schedule(seconds)` for in-process; durable: `JobQueue/JobWorker` (SQLite, single-host, at-least-once) — multi-host queues stay external, ledger row says so |
| Templates Jinja2 | `app.set_templates(engine)`, `app.render(name, ctx)` (`darter[templates]`) |
| StaticFiles | `app.static_files(path, directory)` |

### Auth

| Old | Darter |
|---|---|
| OAuth2PasswordBearer / OIDC | `darter.auth.OAuth2Config` + `JWTVerifier`/`JWKSClient`; Swagger Authorize via PKCE redirect |
| API key header | `ApiKeyStore` (hashed) + `darter.api_key()` scheme |
| Multiple header tokens | `MultiHeaderAuth` / `HeaderToken` |
| Session cookie + CSRF | `SessionAuth` |
| Scopes `Security(..., scopes=[...])` | `require_scopes(...)` → 403 |
| `get_current_user` dependency | `Depends` factory raising `Unauthorized`; user on request state |

Document **and** enforce: scheme + `security=` for Swagger, helper/
middleware for the actual check. Negative tests (no token → 401,
wrong scope → 403) are ledger rows.

### Realtime & files

| Old | Darter |
|---|---|
| FastAPI `@app.websocket` | `@app.websocket(path)`; receive tuples, close is 3-tuple |
| Socket.IO rooms | `ws.join(room)` + `app.broadcast(room, msg)` (includes sender — check old semantics) |
| SSE (sse-starlette) | `darter.sse_response` / `SSEEvent`, Last-Event-ID resume |
| UploadFile | route `max_size=/types=` + `request.parts()`; large: `stream_body=True` + `MultipartParser/UploadGuard` |
| FileResponse | `return await darter.send_file(...)` |
| StreamingResponse | async generator response / SSE — verify chunking in smoke test |

### Config

| Old | Darter |
|---|---|
| pydantic-settings / env vars | `App(env=, config="config/{env}.toml")`, `DARTER_*` overrides, `app.config.db.url` |
| Flask config classes | one file per env + overrides; secrets env-only |

## 5. Gaps — say them out loud

Known non-equivalences to ledger explicitly: no ASGI app mounting
(strangler at proxy level instead), per-worker stores vs shared Redis
(rate limit/idempotency/cache/rooms/sessions), jobs single-host SQLite
vs distributed queue, websocket accept-before-handler (no
reject-before-accept/subprotocol selection on the facade), middleware
not running on static/WS/404. Each gap row: chosen workaround or
accepted loss with owner sign-off. An unlisted gap found later is a
migration bug; a listed one is a decision.

## 6. Cutover & rollback

Cutover checkpoint: ledger 100% verified, verification suite green
(see verification.md), load smoke at expected peak, dashboards/alerts
pointed at darter `/healthz` + `/readyz`. Flip proxy 100%. Rollback =
flip back; rehearse it once before cutover or write the exact command
in the ledger. Keep the old app deployable for one release cycle;
remove it in a separate, later change.
