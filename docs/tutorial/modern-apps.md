# CLI, lifespan & modern-app pieces

The everyday surface a FastAPI/Starlette user expects, Darter-style:
run the app from the command line, open/close resources with a
lifespan, fire background tasks after the response, serve a static
directory, and switch on request-id / gzip / rate-limit middleware,
templates, cookies and auth dependencies. Every snippet on this page
is executed in the test suite (`tests/test_docs_examples.py`).

## How do I…? (the short answers)

| Question | Answer |
|---|---|
| Run my app without a `main.py`? | `darter run app:app --host 0.0.0.0 --port 8000 --workers 2` (or `python -m darter run ...`) |
| Restart on code change in dev? | `darter run app:app --reload` (polls `*.py`, full subprocess restart) |
| Open a DB pool at startup, close it at shutdown? | `App(lifespan=...)` async context manager; yielded dict → `app.state` |
| Run work after the response is sent? | `background: BackgroundTasks` parameter + `background.add_task(fn, ...)` |
| Serve CSS/JS/images from a directory? | `app.static_files("/static", "static/")` |
| Trace requests across logs? | `app.add_request_id()` — honors/generates `X-Request-ID`, binds log context |
| Compress responses? | `app.add_gzip()` (allowlisted types, minimum size, SSE excluded) |
| Throttle abusive clients? | `app.add_rate_limit(limit=100, window=60)` → 429 problem + `Retry-After` |
| Render HTML templates? | `App(templates="templates/")` + `return app.render("index.html", {...})` (Jinja2 via `darter[templates]`) |
| Set / delete a cookie? | `response.set_cookie(...)` / `response.delete_cookie(...)` (chainable) |
| Require an API key / bearer token? | `Depends(darter.api_key_dependency(keys={...}))` / `bearer_dependency(verify=...)` → 401 problem |

## CLI: `darter run`

No `main.py` and no `app.run()` call in your code required — point
the CLI at the module-level `App`:

```bash
darter run app:app --host 0.0.0.0 --port 8000 --workers 2
darter run app                      # attribute defaults to `app`
darter run app:create_app --factory # attribute is a factory callable
darter run app:app --env prod       # sets DARTER_ENV before import
darter run app:app --app-dir src    # sys.path root for the import
python -m darter run app:app        # same, without the console script
darter --version
```

`--host`/`--port` default from `$HOST`/`$PORT` (else `127.0.0.1` /
`8000`), which is what containers want: the ECS/Docker start command
is `CMD ["darter", "run", "app:app", "--host", "0.0.0.0", "--port",
"8000", "--workers", "2"]` and SIGTERM drives graceful shutdown
([ECS Fargate](../ecs.md)). Import/attribute/type errors are clear
messages with exit code 2, not tracebacks.

`--reload` is a development convenience with honest limits: it polls
`*.py` files under `--app-dir` (stdlib polling, no watcher
dependency, `--reload-interval` seconds) and restarts the whole
server subprocess on change (SIGTERM drain, kill after grace; if the
child dies on a syntax error it waits for your fix). It does not
watch templates/config/static assets, does not preserve connections
or in-flight requests, does not follow symlinked directories, and
refuses `--workers > 1`. Never use it in production.

## Lifespan, startup, shutdown

```python
import contextlib

import darter


@contextlib.asynccontextmanager
async def lifespan(app):
    pool = await open_pool()       # DB / HTTP clients, caches
    yield {"pool": pool}           # merged into app.state
    await pool.close()             # runs after drain, before exit


app = darter.App(lifespan=lifespan)


@app.on_startup                    # alias of @app.on_start
async def warm_cache():
    ...


@app.on_shutdown
async def flush_metrics():
    ...


@app.get("/")
async def index(request):
    return {"pool": str(request.app.state["pool"])}
```

Order, once per worker process: lifespan enter → startup hooks →
serve → SIGTERM drain (`shutdown_delay` then `shutdown_timeout`,
[ECS](../ecs.md#shutdown-the-three-timers-must-agree)) → shutdown
hooks → lifespan exit → app-scope DI teardown. A startup-hook
failure exits the lifespan with the error and binds nothing; a
lifespan-enter failure runs no hooks; shutdown-hook/lifespan-exit
failures are logged and never block teardown. The lifespan callable
may take `app` or no argument; hooks may be sync or async. On the
Rust engine, lifespan and hooks run on the background handler loop,
so resources enter/exit on the loop handlers use.

The [`crud_sqlite` example](https://github.com/pratyush581/darter/tree/main/examples/crud_sqlite)
is a complete lifespan app (sqlite3 open/close, `app.state`).

## Background tasks (after the response)

```python
import darter
from darter import BackgroundTask, BackgroundTasks, Response

app = darter.App()


def send_welcome_email(user_id: int) -> None:
    ...  # sync is fine: runs in a thread


@app.post("/signup", status_code=201)
async def signup(background: BackgroundTasks):
    user_id = 42
    background.add_task(send_welcome_email, user_id)
    return 201, {"id": user_id}    # email runs after this is sent


@app.get("/report")
async def report():
    return Response.json(
        {"ok": True},
        background=BackgroundTask(send_welcome_email, 42))
```

Tasks run sequentially after the response (after stream exhaustion
for streamed responses); sync callables run in a thread; failures are
logged and isolated (later tasks still run); tasks are dropped if
the handler raises. `app.background(fn, *args)` schedules work
immediately instead of after a response. All of this is in-process
per worker and **not durable** — a deploy can drop it. Work that
must survive belongs in a queue; see
[Background jobs](background-jobs.md) for `app.spawn`, scheduling,
retries and circuit breakers, and how the pieces differ.

## Static files

```python
app.static_files("/static", "static/")
# GET /static/css/site.css, /static/ -> static/index.html
```

Nested paths work via `{name:path}` catch-all routes (literal and
param routes still win over a catch-all). Directory requests serve
`index="index.html"` when present (no listing otherwise); traversal
(`..`, encoded or not) and symlink escapes 404 unless
`follow_symlinks=True`. Responses carry `ETag` / `Last-Modified` /
`Cache-Control: public, max-age=3600` (configurable), conditional
requests get 304, single `Range` gets 206, HEAD works. This is a
normal handler route — middleware, auth and gzip apply — streamed
from disk, *not* the prebuilt static fast path
([Static fast path](static-fast-path.md) is for health/version
payloads) and there is no sendfile.

## Built-in middleware: request-id, gzip, rate limit

Registration order is outermost-first; add request-id first so every
log line and error carries it:

```python
app.add_request_id()                 # X-Request-ID honor/generate
app.add_gzip(minimum_size=500)       # compressible types only
app.add_rate_limit(limit=100, window=60)  # per client IP, per worker
```

- **Request-id**: a valid incoming `X-Request-ID` (printable ASCII,
  ≤128 chars) is echoed and bound as the structured-log
  `request_id` for the whole request; anything else is replaced with
  a generated id (`trust_incoming=False` always generates). Also
  available as `request.state["request_id"]`. Header name and
  generator are configurable.
- **Gzip**: only allowlisted content types (text/*, JSON, JS, XML,
  SVG by default), only bodies ≥ `minimum_size`, never SSE, range
  (206), 204/304 or already-encoded responses; sets
  `Content-Encoding: gzip` + `Vary: Accept-Encoding` and respects
  `Accept-Encoding: gzip;q=0`. Streams are buffered up to the
  threshold before deciding.
- **Rate limit**: in-memory token bucket, `limit` per `window`
  seconds per key (client IP by default — the trusted
  `request.client_ip` when `proxy_headers` is on — or `key="x-api-key"`
  header name, or a callable). Over limit: 429 problem details with
  `Retry-After` and `X-RateLimit-*` headers (also on allowed
  responses). `/healthz` and `/readyz` are excluded by default so
  load-balancer checks are never throttled. **Per-worker buckets**:
  with `workers=N` the effective limit multiplies by N (and again
  per host) — for a hard global limit use a shared store or the
  gateway.

Boundary, same as CORS and custom middleware: built-ins apply to
dispatched HTTP routes, not websockets, static fast-path routes, or
router-generated 404/405. Custom middleware and error mapping are in
[Middleware & errors](middleware-errors.md).

## Templates

```python
app = darter.App(templates="templates/")   # Jinja2, darter[templates]
# or later: app.set_templates("templates/")  # same engines accepted


@app.get("/")
async def index(request):
    return app.render("index.html", {"user": "Ada"}, request=request)
```

Install the extra with `uv add 'darter[templates]'` (or
`pip install 'darter[templates]'`); without it, a directory engine
raises a clear error naming the extra. Jinja2 autoescape is on.
`templates=` also accepts any engine object with
`render(name, context) -> str` or a plain callable — no Jinja2
needed. Rendering is synchronous; the request is added to the
context as `request` when passed and not already present. There is
no template reload in `--reload` (it watches `*.py` only).

## Cookies

```python
@app.get("/login")
async def login():
    response = darter.Response.json({"ok": True})
    response.set_cookie("session", "abc123", max_age=3600,
                        same_site="lax", secure=True)  # HttpOnly default
    return response


@app.get("/logout")
async def logout():
    return darter.Response.json({"ok": True}).delete_cookie("session")
```

`set_cookie(name, value, *, path="/", max_age=None, expires=None,
domain=None, http_only=True, secure=False, same_site=None)` —
values are percent-quoted, names validated, `same_site="none"`
requires `secure=True`, and it returns the response for chaining
(multiple cookies = multiple `Set-Cookie` headers).
`delete_cookie(name, *, path="/", domain=None, ...)` expires the
cookie now; path/domain must match the cookie being deleted or the
browser keeps the original. Reading cookies: typed injection with
`darter.Cookie()` ([Depends & validation](depends-validation.md#header-cookie-query-injection))
or `request.cookies`.

## Auth helpers (enforcement, not just docs)

Security *schemes* document auth in OpenAPI; these `Depends`
factories enforce it, returning 401 problem details:

```python
import os

import darter
from darter import Depends

app = darter.App()
app.add_security_scheme("api_key",
                        darter.api_key(name="X-API-Key", in_="header"))


@app.get("/key", security="api_key")
async def by_key(identity=Depends(
        darter.api_key_dependency(keys={os.environ["API_KEY"]}))):
    return {"identity": identity}


async def check_token(token: str):
    return {"user": "ada"} if token == "good" else None


@app.get("/bearer")
async def by_bearer(user=Depends(
        darter.bearer_dependency(verify=check_token))):
    return user
```

`api_key_dependency(verify=None, *, keys=None, name="X-API-Key",
in_="header")`: pass a set of accepted keys (constant-time compare;
the identity is the key itself) or a `verify` callable
(sync/async, credential → identity or `None`/raise). The key can
live in a header, query (`in_="query"`) or cookie.
`bearer_dependency(verify=None, *, tokens=None)` does the same for
`Authorization: Bearer <token>`, with a `WWW-Authenticate: Bearer`
challenge on 401. Pair them with `add_security_scheme(...)` +
per-route `security=` so Swagger UI's Authorize button sends the
same credential ([Battle-ready](battle-ready.md#security-schemes)).
These are enforcement helpers, not a user/session system: password
hashing, JWT verification, OAuth flows and session storage are your
code (the `verify` callable is where they plug in).
