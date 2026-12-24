# FAQ & migration

## FAQ

### What is darter?

A small async Python web framework (Python ≥ 3.10) with FastAPI/Litestar
ergonomics, a Rust core (`darter._core`, built with maturin as one abi3
wheel per platform), and websockets, SSE, and file upload/download as
first-class features. When the wheel is not installed it falls back to a
pure-Python engine — same API, everything still runs. It was built for an
agentic chat app: long-lived sessions, streamed LLM tokens, event-sourced
resume after drops, tiered load shedding. See [Status](status.md) for the
honest shipped/partial/planned accounting.

### How do I install and run it?

From a checkout today (v0.1.0, alpha):

```bash
pip install -e '.[dev]'        # Python engine + dev tools
python examples/chat.py        # the agentic chat example
```

The Rust core is optional: `maturin build -m crates/darter-py/Cargo.toml`
builds the `darter._core` wheel. Check which engine you have with
`app.has_rust_core()`. `app.run(host, port)` uses the Rust engine when the
wheel is importable and the Python engine otherwise; `await app.serve(...)`
is **always** the Python engine (that is what the tests use).

### Does it have dependencies?

Almost none: no runtime dependencies on Python ≥ 3.11, `tomli` on 3.10,
and YAML config needs the `yaml` extra (`pip install 'darter[yaml]'`).
JSON and TOML (≥ 3.11) config are stdlib-only.

### How fast is it, honestly?

Measured 2026-12-23 on a 4-core VM, hello-JSON, keep-alive, access log off,
50 connections, same-box asyncio client (full method and caveats in
`benchmarks/README.md`):

| Case | req/s |
|---|---:|
| darter `/` workers=1 | 22,191 |
| darter `/users/42?limit=10` workers=1 | 23,064 |
| darter `POST /echo` workers=1 | 11,703 |
| darter `/healthz` static workers=1 | 49,104 |
| FastAPI `/` workers=1 | 8,250 |
| Litestar `/` workers=1 | 14,792 |
| Litestar `/users/42` workers=1 | 12,512 |
| Litestar `POST /echo` workers=1 | 9,966 |

Honest read (Phase 3 run): the Python-handler path beats Litestar
same-method (+50% hello, +84% param, +17% echo; Litestar p99 better);
the Rust static fast path (`app.health_route()`, `app.static_route(...)`,
`@app.static(...)`) is client-bound in that run, so 49k is a floor, not
a ceiling. No
Python-handler-per-request design does 1M req/s/box; trivial Rust-served
routes are the only path to that class of number, and it is not yet proven
with a real load tool from another box. The 500K–1M connection numbers are
architecture, not measurement.

### Why is there no access log?

The access log is **off by default** (it costs throughput and most
deployments log at the proxy). Opt in with `App(access_log=True)`,
`App(access_log=0.1)` for deterministic 1-in-10 sampling, a config
`access_log` key, or the `DARTER_ACCESS_LOG` env var. Static routes,
404/405s, and websocket connections never produce an access line. App
logging itself is structured JSON lines via `app.logger` — see the
[API reference](api.md#logging).

### Where are `retry`, `CircuitBreaker`, `Upstream`, `run_blocking`?

In `darter.runtime` — they are **not** top-level `darter.*` names and not
`App` methods. Only `app.spawn(...)` and `@app.schedule(seconds)` live on
`App`. Similarly `SessionStore` is `darter.sessions`, `Logger` is
`darter.logs`, `Headers`/`HTTPServer` are `darter.http`, and
`MultipartParser`/`UploadGuard` are `darter.files`. The full import map is
in the [API reference](api.md#imports).

### How do I validate a JSON body?

Manually. There is no body-model validation (no pydantic/dataclass body
parameters). `data = await request.json()`, then check fields yourself —
and catch `json.JSONDecodeError` if you want a 400 instead of the default
500:

```python
import json

@app.post("/items")
async def create(request):
    try:
        data = await request.json()
    except json.JSONDecodeError:
        raise darter.BadRequest("invalid JSON")
    name = data.get("name")
    if not isinstance(name, str) or not name:
        raise darter.BadRequest("name is required")
    return 201, {"name": name}
```

Path and query parameters *are* converted by annotation
(`user_id: int`, `limit: int = 10`; bad conversion → 400), but headers,
cookies, and bodies are read off `request` — there is no parameter
injection for them.

### How do uploads work — declarative or manual?

Both, depending on the route:

- **Buffered (default):** `max_size="10MB"` and `types=["image/*", ".pdf"]`
  on the route are enforced by the framework (413/415 before your handler
  runs); the handler parses `request.body`.
- **`stream_body=True`:** the declarative limits are **not** enforced; you
  wire `UploadGuard` into `MultipartParser` yourself while consuming
  `request.body_stream()`. That is the only way to stream a large upload.

There is no `request.multipart()`, `request.files`, or
`request.save_files()`. Downloads are `return await darter.send_file(...)`
— note the `await`; returning the coroutine un-awaited yields a 200 text
response containing the coroutine's repr.

### Why did my websocket handler crash on disconnect?

`await ws.receive()` returns `("text", str)`, `("binary", bytes)`,
`("pong", bytes)`, or **`("close", code, reason)` — a 3-tuple**. Unpacking
into two variables (`kind, data = await ws.receive()`) raises `ValueError`
on every clean close. Unpack defensively:

```python
while True:
    msg = await ws.receive()
    if msg[0] == "close":
        break
    kind, data = msg
    ...
```

Also: the framework accepts the handshake before your handler runs, so
`await ws.accept()` is a no-op and there is no subprotocol selection or
reject-before-accept on the handler facade. `ws.pause()`/`ws.unpause()`
give flow control (sends keep flowing while paused); `ws.join(room)` +
`await app.broadcast(room, msg)` give rooms (broadcast includes the
sender; there is no `exclude` on `App.broadcast`).

### Do sessions survive restarts or span workers?

No. `app.sessions` is an in-memory, per-process event log
(`darter.sessions.SessionStore`). The `persist` callable is a write hook
only — there is no load/replay-from-backend — so sessions do not survive
worker death or deploys and do not span `workers > 1`. Resume after a
*client* drop works within one worker: reconnect with `?after=N`
(websocket) or `Last-Event-ID` (SSE) and replay
`app.sessions.events(sid, after_seq=N)`. There is no TTL; call
`trim_before` to bound growth.

### How do workers and load shedding work?

`app.run("0.0.0.0", 8000, workers=4)` forks 4 SO_REUSEPORT worker
processes on one port, on both engines. Workers are shared-nothing: rooms,
sessions, app-scope DI instances, and scheduled jobs are per-worker (a
scheduled job runs once per worker). The Python-engine children are
daemons with no graceful-shutdown handling, and on spawn platforms the
`App` must be picklable. Load shedding (`app.shedder`, defaults
soft 50,000 / hard 100,000 connections) applies on the Python engine;
limits are set by mutating `app.shedder.soft_limit`/`hard_limit` before
serving — there are no `App(...)` parameters for them, and the shedder is
not passed to the Rust core from Python.

### Is there CORS / auth / OpenAPI / a shutdown hook?

OpenAPI yes: 3.1 schema at `/openapi.json`, Swagger UI at `/docs`,
ReDoc at `/redoc` (on by default, `App(docs=False)` disables). But there
is no built-in middleware at all (no CORS, auth, session-cookie,
or gzip), and no `on_shutdown`/lifespan hook
(only `@app.on_start`), no `app.url_for` (use `app.router.url_for`), and no
wildcard/catch-all routes. Middleware you write yourself runs only for
dispatched HTTP routes — not websockets, static routes, or 404/405s.

### How do I test an app?

Serve on an ephemeral port with the Python engine and make real requests,
as the test suite does (`await app.serve("127.0.0.1", 0)`, then
`server.close()` / `await server.wait_closed()`). Swap dependencies with
`app.override(Type, factory)` and restore with
`app.providers.reset_overrides()` (there is no `app.reset_overrides()`).
Run the suite with `python -m pytest -q`.

## Migrating from FastAPI

| FastAPI | darter |
|---|---|
| `FastAPI()` | `darter.App()` |
| `@app.get("/users/{user_id}")` | Same. `{user_id}` capture; no `{user_id:int}` converter syntax — the annotation converts. |
| `user_id: int` path param, `limit: int = 10` query param | Same, including 400 on bad conversion. |
| `Depends(get_db)` | Register once with `app.provide(Database, factory, scope="app"\|"request"\|"transient")`, then inject by annotation (`db: Database`) or marker (`db: Database = darter.DI(Database)`). Factories take zero arguments; there is no dependency graph or yield-teardown. |
| Pydantic body model parameter | **Not available.** `data = await request.json()` and validate manually (catch `json.JSONDecodeError` for a 400). |
| `Header(...)` / `Cookie(...)` / `Form(...)` params | **Not available.** `request.header("x-...")`, `request.cookies.get(...)`, `await request.form()` (urlencoded only). |
| `APIRouter` + `include_router(prefix=...)` | **Not yet.** Register every route on the one `App`; factor route registration into functions that take `app`. |
| `BackgroundTasks` | `app.spawn(coro)` — fire-and-forget coroutine object; exceptions are logged, never raised; no cancellation management. |
| `@app.on_event("startup")` / lifespan | `@app.on_start` (sync or async, zero-arg). **No shutdown hook.** |
| `HTTPException(status_code=404, detail=...)` | `raise darter.NotFound("...")` or `darter.HTTPError("...", status=410)`; error body is `{"error": message}`. Custom mapping via `@app.error(ExcType)` with handler `(exc) -> response` (no request argument). |
| `response_model=...` | **Not available.** Return a dict/list (JSON 200), a `(status, payload)` tuple, or a `darter.Response`. |
| `CORSMiddleware` etc. | **No built-in middleware.** `@app.middleware` with `async def mw(request, next_call)`; first registered is outermost; does not run for websockets/static/404/405. |
| `UploadFile` / `File(...)` | Route options `max_size="10MB"`, `types=[...]` (enforced when buffered) + manual `MultipartParser`/`UploadGuard` from `darter.files` when streaming. No `request.files`. |
| `FileResponse(path)` | `return await darter.send_file(request, path, filename=..., download=True)` — streaming, single-Range/206; must be awaited. |
| `StreamingResponse(gen())` | Return an async generator from the handler (coerced to an SSE stream), `darter.Response.stream(source)`, or `@app.sse(...)` / `darter.sse_response(request, source, retry=..., keepalive=...)` for real SSE. |
| `@app.websocket("/ws")`, `await ws.accept()`, `receive_text()` | `@app.websocket("/ws")`, handler `(request, ws)` positional only — no path/query/DI injection (use `request.path_params`/`request.query`). Handshake is pre-accepted (`ws.accept()` is a no-op); `msg = await ws.receive()` returns tuples, close is a 3-tuple; `ws.send_json(...)`, `ws.pause()`/`ws.unpause()`, `ws.join(room)` + `await app.broadcast(room, msg)`. |
| `uvicorn main:app --workers 4` | `app.run("0.0.0.0", 8000, workers=4)` — built-in SO_REUSEPORT workers; no ASGI server, no `uvicorn` in the loop. |
| OpenAPI UI at `/docs` | **Not available.** Hand-written docs only. |
| `app.dependency_overrides[...]` in tests | `app.override(Type, factory)`; restore with `app.providers.reset_overrides()`. |
| Settings via pydantic-settings | `App(config="settings.toml", config_schema=AppConfig)` (dataclass tree) or schema-less `app.config.db.url`; `DARTER_DB__URL` env overrides. No value coercion. |

## Migrating from Litestar

| Litestar | darter |
|---|---|
| `Litestar([handler])` | `darter.App()` + decorators; there is no handler-list constructor. |
| `@get("/users/{user_id:int}")` | `@app.get("/users/{user_id}")` with `user_id: int` — converters in the path are not supported. |
| `Provide(get_db)` / `dependencies={...}` | `app.provide(Database, factory, scope=...)` + annotation or `darter.DI(Database)` injection. Zero-arg factories; no nested dependency graph, no teardown. |
| DTOs / dataclass body params | **Not available.** `await request.json()` + manual validation. |
| `Router` / `Controller` | **Not yet.** One flat `App`; group by registering routes from helper functions. |
| `background_tasks` / `BackgroundTask` | `app.spawn(coro)`; recurring jobs via `@app.schedule(seconds)` (first run after `seconds`, drifts by job duration). |
| `on_startup` / `on_shutdown` / lifespan | `@app.on_start` only; **no shutdown hook**. |
| Exception handlers dict | `@app.error(ExcType)` decorator; most specific MRO class wins; returning `None` falls through to the default mapping. |
| Middleware classes (CORS, compression, sessions…) | **None built in.** One function form: `@app.middleware`, `mw(request, next_call)`. |
| `UploadFile` multipart | Declarative `max_size`/`types` when buffered; manual `MultipartParser` + `UploadGuard` (`darter.files`) when `stream_body=True`. |
| `File` / `Stream` responses | `await darter.send_file(...)` (Range/206); async-generator return or `Response.stream(...)`; `@app.sse` for SSE. |
| Websocket handlers with injected params | Handler is `(request, ws)` only; read `request.path_params`/`request.query`. Pre-accepted handshake; tuple messages; rooms via `ws.join` + `app.broadcast`. |
| Guards | **Not available.** Check auth in middleware or at the top of the handler; raise `darter.Unauthorized`/`Forbidden`. |
| OpenAPI generation | **Not available.** |
| `app.run` via uvicorn/granian | `app.run(host, port, workers=N)` built in (Rust core when the wheel is present, Python engine otherwise). |

## When NOT to use darter

- **You need OpenAPI/Swagger, generated clients, or interactive docs.**
  Darter generates none of it; the API reference is hand-written.
- **You rely on declarative body validation** (pydantic models, DTOs,
  response models) as your correctness boundary. Darter validates path/
  query scalar conversion only; bodies are `await request.json()` and your
  own checks.
- **You need the middleware ecosystem** — CORS, auth/session, gzip,
  rate-limiting packages. Darter ships no built-in middleware and is not
  ASGI, so Starlette/FastAPI/Litestar middleware does not plug in.
- **You need route grouping at scale** (`APIRouter`, controllers, mounted
  sub-apps), wildcard/catch-all routes, or regex routes. None exist yet;
  one flat `App` with `{param}` segments is the whole routing model.
- **You need graceful shutdown hooks / lifespan teardown** (closing pools,
  flushing queues on SIGTERM). There is `@app.on_start` and nothing on the
  way down; Python-engine worker children have no graceful shutdown.
- **You need durable or cross-worker sessions/state.** Sessions, rooms,
  and app-scope DI are per-process memory; `workers > 1` shards them.
  Anything that must survive a deploy needs your own backend.
- **You need TLS or HTTP/2 termination in-process, or an ASGI deployment**
  behind your existing uvicorn/gunicorn setup. Darter serves HTTP/1.1
  itself; put a proxy in front for TLS.
- **You need a mature, battle-tested framework today.** Darter is v0.1.0
  alpha: the Python-handler path is FastAPI-class, not Litestar-class, in
  the recorded benchmark; several features are partial per engine (see
  [Status](status.md)); and the headline scale numbers are unproven. If
  correctness-under-load matters more than the websocket/SSE/resume
  ergonomics and the Rust fast path, stay on FastAPI/Litestar and revisit.
