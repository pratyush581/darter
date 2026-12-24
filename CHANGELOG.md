# Changelog

All notable changes to Darter are documented here, in
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) format.
Darter follows [Semantic Versioning](https://semver.org); while `0.x`,
minor releases may break APIs — breaking changes are marked
**Breaking** below with migration notes.

## [0.1.1] — 2026-12-24

Logo/README polish (absolute image URLs for PyPI), real screenshots,
CI fixes for Python 3.10/3.13, macOS release runner fix. Includes
Phase 5 production building blocks below.

### Added

### Added

- **Auth** (`darter.auth`): OAuth2/JWT verification with JWKS
  (RS256/ES256 via the new `darter[auth]` cryptography extra; HS256
  stdlib), API keys, multi-header tokens, signed session cookies +
  CSRF, scope enforcement (401/403/503). Swagger Authorize runs the
  authorization-code + PKCE redirect (`<docs>/oauth2-redirect` served
  by darter; `App(oauth=...)` or `OAuth2Config.security_scheme()`).
- **Kernel** (`darter.kernel`, Rust stores + Python fallback):
  token-bucket rate limiting, idempotency keys, single-flight cache.
  Stores are per worker process.
- **Data**: signed cursor pagination (`darter.pagination`), durable
  single-host SQLite jobs (`darter.jobs`), signed webhooks with
  retries/DLQ (`darter.webhooks`), local + S3 storage with presigned
  URLs (`darter.storage`; S3 put single-part buffered).
- **Platform**: tenancy (`darter.tenancy`), audit log with redaction
  (`darter.audit`), feature flags with %-rollout/kill switch
  (`darter.flags`), deny-by-default admin page (`darter.admin`,
  `app.mount_admin(...)`). `request.state["route_path"]` carries the
  route pattern to outer middleware. Main Phase 5 names are exported
  from `darter` top-level.
- Security enforcement: route scopes reach verifiers that accept
  them; an `HTTPError` raised by a verifier (403/503) is no longer
  flattened to 401.

## [Unreleased] — Phase 4: battle-ready, docs & trust

### Added

- **CORS**: `app.add_cors(allow_origins=[...], allow_methods=...,
  allow_headers=..., allow_credentials=..., max_age=...)` with
  framework-answered preflight.
- **OpenAPI security schemes**: api-key / bearer (http) / oauth2 schemes
  registered on the app and attached per route with `security=`
  (+ scopes); Swagger UI Authorize support. Schemes document auth;
  enforcement stays application code.
- **DI teardown & nesting**: `Depends(factory)` factories may be
  (async) generators — code after `yield` runs as teardown after the
  response, even on handler error — and may themselves declare
  `Depends(...)` parameters, resolved depth-first and cached per
  request.
- **Header/cookie injection**: `darter.Header()` / `darter.Cookie()`
  handler parameters with annotation conversion, `alias=`, defaults,
  and OpenAPI `in: header` / `in: cookie` parameters.
- **Problem details**: RFC 7807 `application/problem+json` error bodies
  by default; `App(problem_details=False)` restores the legacy
  `{"error": message}` shape.
- **Graceful shutdown/drain**: on SIGTERM/SIGINT readiness flips,
  new connections stop, in-flight requests drain to a deadline.
- **Readiness**: `/readyz` distinct from `/healthz`, with
  `app.add_readiness_check(name, fn)` (sync or async; raise = fail).
- **Request timeouts**: app-wide default with per-route override;
  expiry answers `504` problem details.
- **Body limits** hardened across both engines (app `max_body`,
  per-route `max_size`/`types`).
- **Prefix mounting**: `App(prefix="/custom")` (`root_path=` alias)
  mounts all routes, docs, OpenAPI and health/readiness under the
  prefix; `X-Forwarded-Prefix` is ignored by design.
- **Environment-wise config**: `App(env="prod",
  config="config/{env}.toml")`, `DARTER_ENV` selection, fail-fast on a
  missing env file; `DARTER_*` overrides unchanged.
- **Docs**: Material polish (hero landing, logo/favicon, search, code
  copy, tabs); new tutorials — logging, OpenAPI, testing,
  Depends & validation, battle-ready; config page covers env-wise
  files; README rewritten (badges, benchmark table up front, comparison
  table, support/versioning policy).
- **Trust/community**: `SECURITY.md`, root `CONTRIBUTING.md`,
  `CODE_OF_CONDUCT.md` (Contributor Covenant), issue/PR templates,
  this changelog; `llms.txt` / `docs/llms-full.txt` updated for the
  Phase-4 APIs.

### Changed

- **Breaking (error shape)**: default error bodies are now RFC 7807
  problem details instead of `{"error": message}`. Clients parsing the
  old shape should switch to `status`/`detail`, or opt out with
  `App(problem_details=False)` during migration.
- Docs no longer claim "no CORS / no header-cookie injection / no DI
  teardown" — those absences ended in this phase; `docs/status.md`
  remains the shipped/partial/planned ledger.

## [0.1.0] — 2026-12-23

First alpha. Not yet published to PyPI; install from a checkout
(`pip install -e .`, optional maturin-built Rust wheel).

### Added

- **Core framework**: async Python handlers with type-hint path/query
  parameters, all HTTP methods + custom methods, middleware,
  `@app.error` exception mapping, structured JSON logging with
  request-id context, config files (TOML/JSON/YAML) with `DARTER_*`
  env overrides and typed dataclass validation.
- **Rust core** (`darter._core`, PyO3/maturin abi3 wheel): HTTP/1.1
  parsing, hash+trie routing with route-id dispatch (no double
  routing), static/health fast path served with zero Python crossing,
  SO_REUSEPORT workers (`app.run(workers=N)`), tiered load shedding.
  Pure-Python asyncio engine as reference implementation and fallback —
  same API either way.
- **Websockets**: `pause()`/`unpause()` flow control, rooms +
  broadcast, resume-after-drop pattern via the session event log.
- **SSE**: typed events, ids, `retry:` hints, keep-alive,
  `Last-Event-ID` resume.
- **Uploads/downloads**: declarative `max_size`/`types` limits,
  streaming multipart parser, `send_file` with Range/206.
- **DI**: type-hint providers with `app`/`request`/`transient` scopes,
  lazy injection, test overrides; `Depends(factory)` shorthand.
- **OpenAPI 3.1** generated from routes (`/openapi.json`, Swagger UI
  `/docs`, ReDoc `/redoc`, on by default) and **body-model validation**
  (dataclass/TypedDict/pydantic/msgspec, `422` on bad input).
- **DX**: `darter.testing.TestClient` (sync, real sockets), Docker
  guide + example image, MkDocs Material site, `llms.txt` for coding
  agents, honest status ledger (`docs/status.md`).
- **Performance (Phase 3)**: msgspec JSON hot path, sync-drive for
  no-await handlers, one tokio thread per worker. Measured 2026-12-23
  (4-core VM, Python 3.12, 50 keep-alive conns, same-box client):
  hello 22,191 req/s vs Litestar 14,792; param route 23,064 vs 12,512;
  JSON echo 11,703 vs 9,966; static `/healthz` 49,104. Method and
  caveats in `docs/benchmarks.md`.

### Merged pull requests

- #1 — compile/CI green: buffered parsing, cached dispatch, opt-in
  access log, first benchmarks.
- #2 — route-id dispatch, SO_REUSEPORT workers, Rust static fast path,
  trie router, honest status + measured benchmarks.
- #3 — MkDocs Material site, README rewrite, `llms.txt`, Pages workflow.
- #4 — Phase 3: beat Litestar handler path, OpenAPI/Swagger, DX
  (Depends/TestClient), logging context, Docker, SSE/multipart in Rust,
  load-shed proof, CI fixes.
- #5 — Phase-3 benchmark numbers refreshed everywhere; stale
  "no OpenAPI" claims removed.

[Unreleased]: https://github.com/pratyush581/darter/compare/main...HEAD
[0.1.0]: https://github.com/pratyush581/darter/releases/tag/v0.1.0
