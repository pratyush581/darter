---
name: darter
description: Build, extend, debug, and migrate Python web apps to darter (Rust-core async framework, FastAPI/Litestar ergonomics). Use when the app uses darter, when creating a darter service, or when migrating FastAPI, Litestar, Flask, or Starlette to darter without losing features. Covers routes, DI, OpenAPI/Swagger, OAuth2/JWT, websockets, SSE, uploads, jobs, webhooks, storage, tenancy, and end-to-end migration verification.
---

# Darter expert

**Ledger first.** Darter is young (0.1.x, alpha): your training data does
not know it. Every darter API claim sits in *assumed* until checked
against the installed package or the repo this session. Check, in order:
`python -c "import darter; print(darter.__version__)"`, the repo
`darter/__init__.py` export list, `docs/faq.md` (pitfalls),
`docs/tutorial/*.md`, then source. Quote what the tool showed, not what
you remember. A **checkpoint** is one step ending in an observable
result (a test run, a curl, a diff). Work checkpoint to checkpoint;
never declare done on confidence.

Install: `uv add darter` (or `poetry add darter` / `pip install darter`),
pin `darter>=0.1,<0.2`. Extras: `darter[yaml]`, `darter[auth]`
(RS256/ES256), `darter[templates]`. Python ≥ 3.10. One abi3 wheel per
platform carries the Rust core; without it (Alpine/musl, exotic arch)
the pure-Python engine runs the same API, slower. Verify which engine:
`app.has_rust_core()`. `app.run()` uses Rust when importable;
`await app.serve()` is always the Python engine (tests use it).

## The kernel pattern

**Rust owns the connection and the decision; Python owns the meaning.**
Routing, parsing, static responses, rate-limit buckets, idempotency
replay, and JWT pre-checks happen in Rust before Python wakes; handlers,
validation meaning, and business logic stay Python. Design with it:
trivial/cached responses go on the static fast path, rejects happen at
the edge, Python runs only for real work. Honest limits: no
Python-handler-per-request design does 1M req/s/box; per-worker stores
(rate limit, idempotency, cache, rooms, sessions) multiply by
`workers=N`; jobs are single-host SQLite, at-least-once.

## Build a new app — checkpoints

1. **Skeleton.** `app = darter.App(title=..., version=...)`; routes via
   `@app.get/post/put/patch/delete/head/options(path, **opts)` or
   `@app.route(path, methods=(...))`. Path params by annotation
   (`user_id: int`), query by default (`limit: int = 10`), headers and
   cookies via `Annotated[str, darter.Header()]` / `darter.Cookie()`,
   body by model parameter (dataclass / TypedDict / pydantic / msgspec
   Struct → validated, 422 on bad input). Return dict/list (JSON),
   `(status, body)` tuple, or `darter.Response`.
   Done when: `TestClient` (below) returns the expected body.
2. **DI.** `app.provide(Type, factory, scope="app"|"request")`, inject by
   type annotation or `darter.Depends(factory)`; generator factories get
   teardown; nesting works. Tests: `app.override(Type, factory)`, restore
   with `app.providers.reset_overrides()` (no `app.reset_overrides()`).
3. **Docs/auth.** OpenAPI 3.1 at `/openapi.json`, Swagger `/docs`, ReDoc
   `/redoc` on by default (`App(docs=False)` disables; `prefix="/custom"`
   mounts everything incl. docs/health under the prefix).
   `app.add_security_scheme(name, darter.bearer()/api_key()/oauth2(...))`
   + per-route `security=` documents; enforcement is separate (below).
4. **Run.** `darter run app:app --host 0.0.0.0 --port 8000 --workers 4`
   (also `python -m darter`, `--factory`, `--reload` dev only) or
   `app.run(host, port, workers=N)` — SO_REUSEPORT processes, both
   engines. Lifespan: `App(lifespan=asynccontextmanager)`,
   `@app.on_startup` / `@app.on_shutdown`; SIGTERM drains in-flight.
5. **Verify by tool.** `from darter.testing import TestClient`;
   `with TestClient(app) as c: c.get("/users/42")` — sync, real sockets,
   ephemeral port. Then one live curl against `/healthz` and
   `/openapi.json`. Done when both outputs are in the conversation.

Full API surface: [references/api.md](references/api.md). Read it before
using any feature beyond basic routes.

## Feature map (all verified in repo)

- **Static fast path:** `app.health_route()` (`/healthz`), `app.ready_route()`
  (`/readyz`, flips 503 on shutdown), `app.static_route(path, value)`,
  `@app.static(path)` — served by Rust, no Python, **no middleware/CORS**.
- **Errors:** raise `darter.NotFound/Unauthorized/Forbidden/Conflict/
  ValidationError/PayloadTooLarge/TooManyRequests/...`; RFC 7807
  problem+json by default (`App(problem_details=False)` for legacy).
  Custom: `@app.error(ExcType)`.
- **Middleware:** `@app.middleware` / `app.add_middleware(fn)`;
  `app.add_cors(origins)`, `add_request_id()`, `add_gzip()`,
  `add_rate_limit(limit, window)`. Runs only for dispatched HTTP routes —
  not websockets, static routes, or 404/405.
- **Auth:** `darter.auth` — `OAuth2Config` (authorization-code+PKCE and
  client-credentials; Swagger Authorize completes the redirect via
  served oauth2-redirect page), `JWTVerifier` + `JWKSClient` (rotation,
  stale-on-error; HS256 stdlib, RS/ES need `darter[auth]`),
  `require_scopes(...)` → 403, `ApiKeyStore` (hashed, rotation),
  `MultiHeaderAuth`/`HeaderToken` (multiple required header tokens),
  `SessionAuth` (signed cookie + CSRF), `AuthMiddleware`.
  Schemes document, helpers enforce — wire both.
- **Kernel blocks:** `TokenBucketMiddleware` (per ip/api-key/tenant/user
  via `ip_key()` etc., 429 + Retry-After/RateLimit headers),
  `IdempotencyMiddleware` (Idempotency-Key fingerprint, replay,
  in-flight 409, mismatch 422), `@darter.cache(ttl=, swr=)` single-flight.
- **Data:** cursor pagination `darter.page/paginate_list/sqlite_page`
  (HMAC-signed cursors); durable jobs `JobQueue/JobWorker` (SQLite WAL,
  leases, backoff+jitter, DLQ, idempotency keys); signed webhooks
  `WebhookDispatcher` (HMAC, replay window, retry, DLQ); storage
  `LocalStorage`/`S3Storage` same async API, presigned URLs, traversal
  protection; tenancy `TenantMiddleware` (header/subdomain/path/JWT);
  audit `AuditMiddleware` (redaction, bounded sinks); flags
  `Flags` (env/config, per-tenant/user, % rollout, kill switch); admin
  `app.mount_admin()` deny-by-default 404 without token.
- **Realtime:** `@app.websocket(path)`; `ws.receive()` returns
  `("text", str)` / `("binary", bytes)` / `("pong", bytes)` /
  `("close", code, reason)` — **3-tuple on close, unpack defensively**.
  `ws.pause()/unpause()` flow control, `ws.gate(name, timeout=)` pauses
  the handler exactly there until the client answers, rooms via
  `ws.join(room)` + `await app.broadcast(room, msg)` (includes sender).
  SSE: `darter.sse_response(...)` / `SSEEvent`, ids, retry, Last-Event-ID
  resume. Sessions resume within one worker only.
- **Files:** buffered upload limits on the route (`max_size="10MB"`,
  `types=[...]` → 413/415 before handler), `request.parts()` /
  `request.multipart()`; large files: `stream_body=True` + wire
  `darter.files.MultipartParser`/`UploadGuard` yourself (limits not
  auto-enforced). Download: `return await darter.send_file(...)` — the
  `await` is required. `app.static_files(path, directory)`.
- **Config:** `App(env="prod", config="config/{env}.toml")`; precedence
  `env=` > `DARTER_ENV` > `APP_ENV`; base+env deep merge, `DARTER_*`
  overrides win; missing env file raises `ConfigError` at startup.
  Typed access `app.config.db.url`. Secrets only via env overrides.
- **Logging:** structured JSON via `app.logger`, request-context bound;
  access log **off by default** (`App(access_log=True)` or `0.1` sampling).
- **Background:** `app.background(fn, ...)`, `@app.schedule(seconds)`
  (runs once **per worker**), `app.spawn(coro)`; retry/circuit-breaker in
  `darter.runtime` (not top-level).
- **Production:** `App(prefix=, proxy_headers=True, shutdown_delay=,
  idle_timeout=, request_timeout=, max_body=)`; load shedding admission
  tiers; Docker/ECS guides in repo `docs/docker.md`, `docs/ecs.md`.

## Pitfalls (each cost someone a debugging session)

- `await app.serve()` ≠ production engine; benchmark/test claims must
  name the engine. Check `app.has_rust_core()` before perf claims.
- Static routes bypass middleware/CORS/auth — never put protected data there.
- Per-worker state: rooms, sessions, DI app-scope, scheduled jobs, rate
  limits. `workers=4` = 4× the effective rate limit.
- Un-awaited `send_file` returns 200 with the coroutine repr as body.
- `request.json()` on invalid JSON raises; catch and raise `BadRequest`
  for a 400 instead of 500. No `request.files` dict exists.
- Ambient `APP_ENV` with no env file raises `ConfigError` — by design.
- `proxy_headers=True` only behind a proxy that sets the headers;
  direct clients can spoof. `X-Forwarded-Prefix` is never trusted;
  use `prefix=`.
- Import map: `retry/CircuitBreaker/Upstream` → `darter.runtime`;
  `SessionStore` → `darter.sessions`; `Logger` → `darter.logs`;
  `TestClient` → `darter.testing`. Top-level exports are in
  `darter/__init__.py` — grep it before inventing an import.

## Migrate an existing app

Full playbook: [references/migration.md](references/migration.md).
Non-negotiables, in order:

1. **Inventory ledger before touching code.** Every route (method, path,
   params, body model, response model, status codes), DI provider,
   middleware, auth scheme + scopes, websocket/SSE endpoint, upload/
   download, background job, scheduled task, config key, env var, test.
   Each row: known (tool showed it) / assumed / unknown. Done when the
   count of routes in the ledger equals the count the old framework
   reports (`app.routes` / OpenAPI paths) — quote both numbers.
2. **Characterize first.** Run the existing test suite green; snapshot
   `/openapi.json`; record golden responses for routes without tests.
   No characterization, no migration — you cannot prove "no feature loss"
   against nothing.
3. **Strangler, not big-bang.** New darter app beside the old one, same
   paths; migrate route-group by route-group behind a proxy/path split;
   old app stays deployable until the ledger is fully checked off.
4. **Map, don't transliterate.** Use the mapping tables in the migration
   reference (FastAPI/Litestar/Flask/Starlette → darter). Where darter
   has no equivalent, the ledger row says so explicitly with the chosen
   workaround — silent drops are the failure mode.
5. **Verify end to end per group:** old tests adapted and green,
   OpenAPI diff (paths/methods/params/status codes), contract tests
   against golden responses, auth negative tests (401/403), websocket/
   SSE/upload smoke, load smoke. [references/verification.md](references/verification.md).
6. **Rollback stays one step:** proxy flip back to the old app; database
   changes additive-only until cutover is proven. Done when rollback has
   been rehearsed or the exact flip command is written in the ledger.

## Stop rules

- Three failed attempts at one checkpoint: stop, report known/failed
  with exact output, name the one fact that unblocks.
- An API you cannot find in `__init__.py`, docs, or source does not
  exist. Say so; do not invent it and do not silently substitute.
- A migration row you cannot verify stays *unverified* in the report —
  never rounded up to done.
- Finish with: what changed, how it was verified (tool output), what
  remains unverified. Every ledger row accounted for, by name.
