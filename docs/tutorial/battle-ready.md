# Battle-ready: CORS, security, health & limits

The production surface: cross-origin access, documented authentication,
standard error bodies, health vs readiness, timeouts, body limits,
graceful shutdown, mounting behind a proxy prefix, and per-environment
config. Each piece is one call or one argument — if it needs a paragraph
of setup, it's wrong.

!!! tip "What this means"
    These are the things every real deployment needs on day one and
    every framework makes you assemble from middleware recipes. In
    Darter they are built in, behave the same on both engines, and show
    up in your OpenAPI schema where applicable.

## How do I…? (the short answers)

| Question | Answer |
|---|---|
| Let my browser frontend on another origin call the API? | `app.add_cors(origins=["https://app.example.com"])` — [CORS](#cors) |
| Protect a route (require a token)? | Document it with a security scheme + `security=`, enforce it with a `Depends` factory that raises `Unauthorized` — [worked example](#protecting-a-route-end-to-end) |
| Give load balancers / Kubernetes the right health checks? | Liveness → `/healthz`, readiness → `/readyz` + `add_readiness_check` — [health vs readiness](#health-vs-readiness) |
| Deploy without dropping in-flight requests? | Built in: SIGTERM flips readiness, stops new connections, drains — [graceful shutdown](#graceful-shutdown-drain) |
| Stop one slow handler holding a connection forever? | `App(request_timeout=30)`, per-route `timeout=` override |
| Serve the whole app under `/api` behind a proxy? | `App(prefix="/api")` (alias `root_path="/api"`) — [prefix mounting](#prefix-mounting-behind-a-proxy-root_path) |
| Different config per environment? | `App(env="prod", config="config/{env}.toml")` / `DARTER_ENV` — [config](config.md#environment-wise-config-files) |

## CORS

CORS (Cross-Origin Resource Sharing) is the browser rule that a page on
`https://app.example.com` may not call `https://api.example.com` unless the
API says that origin is allowed. Before a non-trivial cross-origin request
the browser sends a *preflight* (`OPTIONS` asking permission); Darter
answers it for you once you declare the allowed origins. Non-browser
clients (curl, mobile apps, server-to-server) don't do CORS at all — it is
purely a browser protection, not authentication.

```python
app = darter.App()
app.add_cors(
    origins=["https://app.example.com"],
    methods=["GET", "POST"],
    headers=["authorization", "content-type"],
    credentials=True,
    max_age=600,
)
```

- Preflight (`OPTIONS` with `Origin` + `Access-Control-Request-Method`)
  is answered by the framework; actual responses carry
  `Access-Control-Allow-Origin` (echoing the matched origin, with
  `Vary: Origin`) and `Access-Control-Expose-Headers` when configured.
- `origins=["*"]` is available for public APIs — but **never combine
  `*` with `credentials=True`**: Darter reflects the request origin, so
  that is effectively "any origin, credentialed". List your real origins.
- No CORS until you call `add_cors` (or pass `App(cors=...)`:
  `cors=True` any origin, a list of origins, a kwargs dict, or a
  `CORSConfig`). But `add_cors()` with no arguments is permissive:
  `origins=["*"]`, `headers=["*"]`, standard methods, `max_age=600`,
  `credentials=False`. Also supported: `expose_headers=[...]`,
  `origin_regex=r"https://.*\.example\.com"`, a bare string origin.
- CORS applies to dispatched HTTP routes including their error
  responses, so a browser can read your problem-details body. Router
  404s, static/health routes and denied preflights do not carry CORS
  headers.

## Security schemes

Declare how clients authenticate; Darter documents it in OpenAPI and
attaches it per route. Three scheme kinds:

```python
app = darter.App(title="Billing API")

app.add_security_scheme("api_key",
                        darter.api_key(name="X-API-Key", in_="header"))
app.add_security_scheme("bearer",
                        darter.bearer(bearer_format="JWT"))
app.add_security_scheme("oauth2", darter.oauth2(
    authorization_url="https://auth.example.com/authorize",
    token_url="https://auth.example.com/token",
    scopes={"read": "Read access", "write": "Write access"}))

@app.get("/me", security="bearer")
async def me(request):
    ...

@app.get("/admin", security=[{"oauth2": ["write"]}])
async def admin(request):
    ...
```

- Schemes land in `components.securitySchemes`; routes reference them
  by name via `security=` (one name, a list, or
  `[{"oauth2": ["write"]}]` for scopes — there is no
  `security_scopes=` option). **List semantics differ:** OpenAPI
  renders a list as alternatives (OR), but enforcement requires
  **every** listed scheme (AND). Global default:
  `App(security="bearer")`, per-route opt-out `security=[]`.
  Swagger UI shows the **Authorize**
  button and sends the credential on try-it-out requests.
- `darter.api_key(name=..., in_="header"|"query"|"cookie")`,
  `darter.bearer(bearer_format="JWT")`, and
  `darter.oauth2(authorization_url=..., token_url=..., scopes={...})`
  (or a raw OpenAPI `flows=` dict) build the scheme objects.
- **Honest scope:** a scheme without a `verify=` callable *documents*
  authentication and wires the docs UI only. Pass `verify=` (sync or
  async, credential → identity or `None`) and the same scheme also
  *enforces*: missing/bad credentials get 401 problem details and the
  identity lands in `request.state["auth"]`. The
  `api_key_dependency`/`bearer_dependency` helpers
  ([Modern apps](modern-apps.md#auth-helpers-enforcement-not-just-docs))
  are the `Depends`-shaped version. How tokens validate is still your
  code — Darter cannot know.

### Protecting a route, end to end

The two halves together — scheme for documentation, `Depends` for
enforcement. This is the complete "how do I protect a route?" answer:

```python
import darter

app = darter.App(title="Billing API")
app.add_security_scheme("bearer", darter.bearer(bearer_format="JWT"))

async def get_current_user(request):
    header = request.header("authorization") or ""
    if not header.startswith("Bearer "):
        raise darter.Unauthorized("missing bearer token")     # 401
    user = await lookup_user(header.removeprefix("Bearer "))
    if user is None:
        raise darter.Unauthorized("invalid token")            # 401
    return user

@app.get("/me", security="bearer")
async def me(user=darter.Depends(get_current_user)):
    return {"id": user.id}
# no/invalid token -> 401 problem details, handler never runs
# Swagger UI shows Authorize and sends the token on try-it-out
```

Use `darter.Forbidden` (403) instead when the user is authenticated but not
allowed to do this specific thing ("logged in, but not an admin") — 401
means "who are you?", 403 means "I know who you are, and no".

## Problem details (RFC 7807)

Error responses are **RFC 7807 problem details** by default:
`Content-Type: application/problem+json`, machine-readable fields,
human-readable detail.

```bash
curl -i localhost:8000/users/999
```

```http
HTTP/1.1 404 Not Found
content-type: application/problem+json

{"type": "about:blank", "title": "Not Found", "status": 404,
 "detail": "no such user", "instance": "/users/999"}
```

- Applies to framework errors (404/405/413/…), raised
  `darter.HTTPError` subclasses, body-validation `422`s, timeouts and
  unhandled `500`s (whose `detail` stays generic — internals are
  logged, never leaked).
- `type` is `about:blank` unless you give the error a problem type;
  `title` is the standard reason phrase; `detail` is your message;
  `instance` is the request path. Extension members may be added for
  validation errors.
- Custom `@app.error(...)` handlers still win — return whatever shape
  you like from them.
- Opt out to the legacy shape with `App(problem_details=False)`, which
  restores `{"error": message}` JSON. Prefer problem details for new
  APIs; clients can branch on `status`/`type` instead of parsing prose.

## Health vs readiness

Two different questions, two endpoints:

| Endpoint | Question | Fails when |
|---|---|---|
| `GET /healthz` | "Is the process alive?" | Never, while it can answer — static fast path, zero Python |
| `GET /readyz` | "Should traffic come here?" | Any readiness check fails, or the app is draining |

```python
app = darter.App()   # /healthz + /readyz auto-installed at serve time
                     # (opt out: App(health_routes=False))

async def check_db() -> bool:
    return await pool.ping()            # bool, or raise to fail

app.add_readiness_check("db", check_db)
app.add_readiness_check("cache", lambda: cache.connected)
# GET /readyz → 200 {"status": "ready", "checks": {"db": "ok", ...}}
#            or 503 {"status": "not_ready", "checks": {"db": "not ready"}}
```

- Checks may be sync or async. Only returning exactly `False`,
  raising, or exceeding `timeout=` (default 2s per check) fails;
  returning `None`/`0`/`""` is ready. A raise is reported by name with
  its message in the response — never put secrets in check exceptions.
  Custom paths: `app.health_route("/health")`, `app.ready_route("/ready")`
  (auto routes still install unless `health_routes=False`).
- Keep checks cheap and dependency-local (ping the pool, don't run a
  query plan). They run per `/readyz` request; your load balancer sets
  the cadence.
- Point container liveness probes at `/healthz` and readiness probes /
  load-balancer health checks at `/readyz`. Conflating them causes
  restart loops during dependency outages: not-ready should shed
  traffic, not kill the process.

## Graceful shutdown & drain

On `SIGTERM`/`SIGINT` (the signal your platform sends before killing
the container) Darter:

1. Flips `/readyz` to failing immediately, so load balancers stop
   sending new traffic.
2. Stops accepting new connections.
3. Lets in-flight requests finish, up to a drain deadline.
4. Closes remaining connections and exits.

Design for it: keep handlers bounded (see timeouts below), make
background work restartable, and give the drain deadline room inside
your platform's kill grace period. Workers are shared-nothing
processes; each drains independently. Abrupt death is still possible
(`SIGKILL`, node loss) — graceful drain reduces dropped requests, it
does not make state durable. Sessions remain in-memory per worker.

## Request timeouts

A handler that never returns must not hold a connection forever:

```python
app = darter.App(request_timeout=30)        # seconds, app-wide default

@app.post("/reports", timeout=120)          # per-route override
async def make_report(request):
    ...
```

A request exceeding its timeout is cancelled and answered with a
`504` problem-details response; the timeout is logged with the
`request_id` (see [Logging](logging.md)). Set the app default from your
load balancer's timeout minus a margin, and override per route only
where the work genuinely takes longer. Streaming responses (SSE,
downloads) are long-lived by design — timeouts bound time-to-response
for ordinary handlers, not the lifetime of a stream you opened
deliberately.

## Body limits

Two layers, both enforced before your handler sees the body:

```python
app = darter.App(max_body=1_048_576)        # app-wide cap (default 1 MiB)

@app.post("/upload", max_size="10MB", types=["image/*", ".pdf"])
async def upload(request):
    ...
```

- `max_body` caps any request body; exceeding it is `413 Payload Too
  Large` (problem details), on both engines.
- Per-route `max_size`/`types` are the declarative upload limits —
  see [Uploads & downloads](uploads-downloads.md). On
  `stream_body=True` routes the declarative limits are **not**
  enforced; you wire `MultipartParser` + `UploadGuard` yourself over
  `request.body_stream()`.
- Raise limits deliberately, per route where possible. A generous
  global cap is a memory-exhaustion invitation; bodies are buffered
  unless you stream them.

## Prefix mounting behind a proxy (`root_path`)

The situation: a reverse proxy (nginx, a cloud load balancer) owns the
public address and forwards one path subtree to your app — everything under
`/api` goes to Darter, `/` goes to the marketing site, say. Your app must
then answer under `/api/...`, including its docs and health endpoints.
That is prefix mounting:

```python
app = darter.App(prefix="/api")
# GET /api/users/42, /api/docs, /api/openapi.json,
#     /api/healthz, /api/readyz   (websockets/SSE too)
# GET /users/42                  -> 404, the app does not also answer at root
```

`root_path="/api"` is accepted as an alias — it is the ASGI/FastAPI name for
the same idea, so migrating code can keep its spelling. Set one or the
other, not both.

```mermaid
flowchart LR
    C[Client] -->|"GET /api/users/42"| P[Reverse proxy]
    P -->|"forwards /api/users/42<br/>prefix NOT stripped"| A["Darter App(prefix='/api')"]
    A --> H[handler /users/42]
```

The one decision to get right is **strip or forward**:

- **Proxy forwards the full path** (`/api/users/42` arrives as-is): set
  `App(prefix="/api")` so Darter expects it. This is the setup above.
- **Proxy strips the prefix** (`/api/users/42` arrives as `/users/42`):
  set no prefix — Darter never sees `/api`. But then anything Darter
  generates (docs links, redirects) lacks `/api` and breaks in the
  browser, which is why forwarding + `prefix=` is the recommended shape.

- The prefix is **configuration, not request data**:
  `X-Forwarded-Prefix` and friends are ignored, so a client cannot
  move your routes or poison generated URLs by sending a header. Set
  the same prefix in your proxy and in `App(...)`, and strip/forward
  consistently.
- Point health/readiness probes at the prefixed paths (`/api/healthz`,
  `/api/readyz`) — the unprefixed ones 404.

## Environment-wise config

> **Phase 4.** `env=` / `{env}` placeholder / `DARTER_ENV` is the final
> Phase-4 API (snippets syntax-checked, marked Phase 4). Full guide,
> including deep-merge precedence:
> [Config & environments](config.md#environment-wise-config-files).

```python
# config/dev.toml, config/prod.toml, ...
app = darter.App(env="prod", config="config/{env}.toml")
```

```bash
DARTER_ENV=prod python app.py     # env from the environment instead
DARTER_DB__URL=postgres://prod/db DARTER_ENV=prod python app.py
```

- `{env}` in the config path is replaced with the selected
  environment: explicit `env=` argument first, else `DARTER_ENV`.
  `DARTER_*` overrides then deep-merge over the file, key by key.
- Keep per-environment *files* for shape (log format, pool sizes,
  feature flags) and `DARTER_*` env overrides for secrets and
  deployment-specific values — secrets never go in committed TOML.
- A missing file for the selected env fails fast at startup with a
  `ConfigError`; silently falling back to dev settings in production
  is how incidents happen.

## Checklist

- [ ] `add_cors` with explicit origins (no `*` + credentials)
- [ ] Security schemes declared; enforcement in a `Depends`/middleware
- [ ] Problem details on (default); clients branch on `status`
- [ ] Liveness → `/healthz`, readiness → `/readyz` with real checks
- [ ] Drain deadline < platform kill grace; handlers bounded
- [ ] `request_timeout` set; per-route overrides justified
- [ ] `max_body` tight; upload routes declare `max_size`/`types`
- [ ] `prefix=` matches the proxy; forwarded-prefix headers ignored
- [ ] Env config per environment; secrets via env overrides only
- [ ] `/docs` disabled, moved, or gated if the surface is sensitive
