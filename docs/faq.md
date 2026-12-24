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

uv first, then Poetry, then pip:

```bash
uv add darter                  # or: poetry add darter / pip install darter
uv add 'darter[yaml]'          # + YAML config support
uv run app.py                  # or: poetry run python app.py / python app.py
```

Pin the alpha range (`darter>=0.1,<0.2`, i.e. `~=0.1.0`; Poetry
`^0.1.0`), or declare it in `pyproject.toml`:
`dependencies = ["darter>=0.1,<0.2"]` (PEP 621) /
`darter = { version = "^0.1.0", extras = ["yaml"] }` (Poetry).
PyPI publication is pending; until it lands, from a checkout:
`uv sync --extra dev` then `uv run python examples/chat/app.py`.

The Rust core ships in the wheel where a manylinux (glibc) build matches
your platform; on **Alpine/musl** it cannot load and Darter falls back to
the pure-Python engine — same API, slower. Check which engine you have
with `app.has_rust_core()` (build from source with
`maturin build -m crates/darter-py/Cargo.toml` if you need Rust on an
exotic platform). `app.run(host, port)` uses the Rust engine when the
wheel is importable and the Python engine otherwise; `await app.serve(...)`
is **always** the Python engine (that is what the tests use).

### Does it have dependencies?

Almost none: `msgspec` for hot-path JSON (stdlib fallback if absent),
`tomli` on Python 3.10 only, YAML config needs the `yaml` extra
(`uv add 'darter[yaml]'`), Jinja2 templates the `templates` extra.

### How fast is it, honestly?

Measured 2026-12-23 (Phase 4 run) on a 4-core VM, hello-JSON,
keep-alive, access log off, 50 connections, 10s × 3 repeats,
workers=1, 0 errors, same-box asyncio client (full method, p99s and
caveats in [Benchmarks](benchmarks.md)):

| Case | darter | Litestar | FastAPI |
|---|---|---|---|
| `GET /` | **23.5–25.0k req/s** · p99 15.7–16.1ms | 14.7–15.7k · **p99 5.9–7.9ms** | 8.0–8.7k · p99 9.1–16.2ms |
| `GET /users/42` | **22.8–23.8k** · p99 12.0–12.8ms | 11.4–12.5k · **p99 8.1–11.7ms** | — (not measured) |
| `POST /echo` | **22.4–23.0k** · **p99 12.3–13.2ms** | 9.2–9.6k · p99 17.2–25.9ms | 5.8–6.9k · p99 11.5–30.9ms |

Honest read: darter leads throughput in every case (~1.6×/1.9×/2.4×
Litestar); Litestar still wins hello/param p99 at 50 connections. At
a fixed ~5k req/s darter used 24.9% of one core vs Litestar 43.1% /
FastAPI 62.6%, at about half the RSS (`benchmarks/resources.py`);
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

Annotate a parameter with a model type — dataclass, TypedDict, pydantic
or msgspec Struct — and Darter validates the JSON body into it before
your handler runs (`422` with a readable message on bad input). See
[Depends & validation](tutorial/depends-validation.md). For untyped
bodies, `data = await request.json()` and check fields yourself —
catch `json.JSONDecodeError` if you want a 400 instead of the default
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

Path and query parameters are converted by annotation
(`user_id: int`, `limit: int = 10`; bad conversion → 400), headers and
cookies inject via `darter.Header()` / `darter.Cookie()`, and bodies
via model parameters.

### How do uploads work — declarative or manual?

Both, depending on the route:

- **Buffered (default):** `max_size="10MB"` and `types=["image/*", ".pdf"]`
  on the route are enforced by the framework (413/415 before your handler
  runs); the handler reads the parsed files with `request.parts()`
  (`.name`/`.filename`/`.content_type`/`.data` per part) or
  `async for ... in request.multipart()`.
- **`stream_body=True`:** the declarative limits are **not** enforced; you
  wire `UploadGuard` into `MultipartParser` yourself while consuming
  `request.body_stream()`, writing chunks to disk. That is the only way to
  stream a large upload without holding it in memory.

There is no `request.files` dict or `request.save_files()` helper.
Downloads are `return await darter.send_file(...)`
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
ReDoc at `/redoc` (on by default, `App(docs=False)` disables), with
security schemes (api-key/bearer/oauth2) + per-route `security=`. CORS
is built in (`app.add_cors(...)`), as are request-id/gzip/rate-limit
middleware and auth *enforcement* helpers
(`darter.api_key_dependency` / `bearer_dependency` — schemes document,
helpers enforce; there is no user/session/JWT system). Lifespan
(`App(lifespan=...)`) plus `@app.on_startup`/`@app.on_shutdown` hooks
wrap the built-in SIGTERM/SIGINT graceful drain. No `app.url_for`
(use `app.router.url_for`); final-segment `{name:path}` catch-all
routes exist (that is how `app.static_files` works). Middleware runs
only for dispatched HTTP routes — not websockets, static fast-path
routes, or 404/405s. See [Battle-ready](tutorial/battle-ready.md) and
[Modern apps](tutorial/modern-apps.md).

### How do I test an app?

Use `darter.testing.TestClient` — sync, real sockets, ephemeral port:
`with TestClient(app) as client: client.get("/users/42")`. Swap
dependencies with `app.override(Type, factory)` and restore with
`app.providers.reset_overrides()` (there is no `app.reset_overrides()`).
See [Testing](tutorial/testing.md). Run the suite with
`python -m pytest -q`.

### How do I run it in production / Docker?

Build the example image and run it; workers, log format and environment
come from env vars, TLS terminates at your proxy:

```bash
docker build -f examples/Dockerfile -t my-darter-app .
docker run -p 8000:8000 -e DARTER_WORKERS=4 -e DARTER_ENV=prod my-darter-app
curl localhost:8000/healthz   # {"status":"ok"}
```

Without Docker it is the same shape: `app.run("0.0.0.0", 8000, workers=4)`
behind a reverse proxy (which owns TLS), JSON logs to stdout, `/healthz`
for liveness and `/readyz` for readiness, SIGTERM drains in-flight
requests. Full guides: [Docker](docker.md), [ECS Fargate](ecs.md) and the
[Battle-ready checklist](tutorial/battle-ready.md#checklist). Or skip
`main.py`: `darter run app:app --host 0.0.0.0 --port 8000 --workers 2`.

### How do I configure dev vs prod (and keep secrets out of git)?

One file per environment, selected by `env=` or `DARTER_ENV`, with
`{env}` in the path; secrets only as `DARTER_*` overrides, which
deep-merge over the file key by key:

```python
app = darter.App(env="prod", config="config/{env}.toml")   # Phase 4 API
# or: DARTER_ENV=prod DARTER_DB__URL=postgres://prod/db python app.py
print(app.config.db.url)
```

`env=` beats `DARTER_ENV`; a missing file (or `{env}` with no env
selected) fails at startup instead of silently using dev settings. See
[Config & environments](tutorial/config.md#environment-wise-config-files).

### How do I protect a route?

Two halves: *document* auth with a security scheme + `security=` (Swagger
UI gets an Authorize button), *enforce* it with a `Depends` factory that
raises `darter.Unauthorized` (401) — the handler never runs for a bad
token. Complete worked example:
[Protecting a route, end to end](tutorial/battle-ready.md#protecting-a-route-end-to-end).

### How do I upload a big file, and show progress?

Use a streaming route (`stream_body=True`), wire `MultipartParser` +
`UploadGuard` yourself, and write chunks to disk as they arrive — memory
stays flat at any file size. There is no built-in progress callback: the
browser knows bytes *sent* itself (`XMLHttpRequest.upload.onprogress`);
for bytes *received*, count in the handler (`guard.total`) and publish on
a status endpoint/SSE/websocket keyed by an upload id. Worked example:
[Uploads & downloads](tutorial/uploads-downloads.md#uploads-streaming-large-files).

### How do I pause a websocket for user approval?

`answer = await ws.gate("approve_plan", timeout=120)` (Phase 4, both
engines): your handler suspends exactly at that line, the client gets a
gate frame (`{"type": "gate", "name": ..., "id": ..., "data": ...,
"timeout": ...}`), shows its approval UI, and replies
`{"type": "gate_response", "name": ..., "id": ..., "value": ...}`
(echoing `name`+`id`; `action` is accepted as an alias for `value`); the
handler resumes there with the answer. Timeout raises
`darter.GateTimeout`, disconnect raises `darter.GateClosed` — catch both
and default to "no". Don't confuse it with
`ws.pause()`, which is flow control ("slow down, I'm behind"), not
approval. See
[Pause for user approval](tutorial/websockets.md#pause-for-user-approval-wsgate).

### How do I run a background job?

Depends what "background" means: one-off after the response →
`app.spawn(coro)`; every N seconds → `@app.schedule(seconds)` (runs once
*per worker*); retry a flaky call → `retry(...)` from `darter.runtime`;
fail fast when a dependency is down → `CircuitBreaker`. All in-process:
work dies with the process, so anything that must not be lost needs a
real queue. Decision table:
[Background jobs](tutorial/background-jobs.md#which-tool-do-i-use).

### How do I debug with logs?

Locally: `DARTER_LOG_FORMAT=pretty DARTER_LOG_LEVEL=debug
DARTER_ACCESS_LOG=1 python app.py`, reproduce, then grep for the
`request_id` — handler, DI and spawned background lines all carry it.
In production keep JSON + `info` + sampled access log
(`App(access_log=0.1)`) and filter by `request_id` in your log pipeline.
Add your own fields with `app.logger.bind_context(user_id=...)`. See
[Logging](tutorial/logging.md).

### I'm coming from FastAPI — what will bite me?

The shape is familiar (decorators, type-hint params, `Depends`, `/docs`),
so the bites are the differences: no `APIRouter`/response models, no
ASGI/uvicorn (Darter serves itself), websocket handlers are `(request,
ws)` with tuple messages and a 3-tuple close, uploads are declarative
route limits + `request.parts()` rather than `UploadFile`, background
work is `app.spawn(coro)`, and there is no shutdown/lifespan hook. The
full mapping is the next section.

## Migrating from FastAPI

| FastAPI | darter |
|---|---|
| `FastAPI()` | `darter.App()` |
| `@app.get("/users/{user_id}")` | Same. `{user_id}` capture; no `{user_id:int}` converter syntax — the annotation converts. |
| `user_id: int` path param, `limit: int = 10` query param | Same, including 400 on bad conversion. |
| `Depends(get_db)` | Same name: `db=darter.Depends(get_db)`, with nesting and (async) generator yield-teardown, cached per request. Or register once with `app.provide(Database, factory, scope=...)` and inject by annotation / `darter.DI(Database)`. |
| Pydantic body model parameter | Available — dataclass/TypedDict/pydantic/msgspec parameter, validated, `422` on bad input. |
| `Header(...)` / `Cookie(...)` / `Form(...)` params | `darter.Header()` / `darter.Cookie()` available; no `Form(...)` injection (`await request.form()`, urlencoded only). |
| `APIRouter` + `include_router(prefix=...)` | **Not yet.** Register every route on the one `App`; factor route registration into functions that take `app`. |
| `BackgroundTasks` | `app.spawn(coro)` — fire-and-forget coroutine object; exceptions are logged, never raised; no cancellation management. |
| `@app.on_event("startup")` / lifespan | `@app.on_start` (sync or async, zero-arg). **No shutdown hook.** |
| `HTTPException(status_code=404, detail=...)` | `raise darter.NotFound("...")` or `darter.HTTPError("...", status=410)`; error body is RFC 7807 problem details by default (`App(problem_details=False)` for legacy `{"error": message}`). Custom mapping via `@app.error(ExcType)`, handler `(exc) -> response`. |
| `response_model=...` | **Not available.** Return a dict/list (JSON 200), a `(status, payload)` tuple, or a `darter.Response`. |
| `CORSMiddleware` etc. | `app.add_cors(allow_origins=[...])` built in. Custom: `@app.middleware`, `async def mw(request, next_call)`; first registered is outermost; does not run for websockets/static/404/405. |
| `UploadFile` / `File(...)` | Route options `max_size="10MB"`, `types=[...]` (enforced when buffered), files via `request.parts()`; manual `MultipartParser`/`UploadGuard` from `darter.files` when streaming. No `request.files`. |
| `FileResponse(path)` | `return await darter.send_file(request, path, filename=..., download=True)` — streaming, single-Range/206; must be awaited. |
| `StreamingResponse(gen())` | Return an async generator from the handler (coerced to an SSE stream), `darter.Response.stream(source)`, or `@app.sse(...)` / `darter.sse_response(request, source, retry=..., keepalive=...)` for real SSE. |
| `@app.websocket("/ws")`, `await ws.accept()`, `receive_text()` | `@app.websocket("/ws")`, handler `(request, ws)` positional only — no path/query/DI injection (use `request.path_params`/`request.query`). Handshake is pre-accepted (`ws.accept()` is a no-op); `msg = await ws.receive()` returns tuples, close is a 3-tuple; `ws.send_json(...)`, `ws.pause()`/`ws.unpause()`, `ws.join(room)` + `await app.broadcast(room, msg)`. |
| `uvicorn main:app --workers 4` | `app.run("0.0.0.0", 8000, workers=4)` — built-in SO_REUSEPORT workers; no ASGI server, no `uvicorn` in the loop. |
| OpenAPI UI at `/docs` | Available: OpenAPI 3.1 + Swagger UI `/docs`, ReDoc `/redoc`, on by default. |
| `app.dependency_overrides[...]` in tests | `app.override(Type, factory)`; restore with `app.providers.reset_overrides()`. |
| Settings via pydantic-settings | `App(config="settings.toml", config_schema=AppConfig)` (dataclass tree) or schema-less `app.config.db.url`; `DARTER_DB__URL` env overrides. No value coercion. |

## Migrating from Litestar

| Litestar | darter |
|---|---|
| `Litestar([handler])` | `darter.App()` + decorators; there is no handler-list constructor. |
| `@get("/users/{user_id:int}")` | `@app.get("/users/{user_id}")` with `user_id: int` — converters in the path are not supported. |
| `Provide(get_db)` / `dependencies={...}` | `app.provide(Database, factory, scope=...)` + annotation/`darter.DI(Database)`, or `darter.Depends(factory)` with nesting + yield-teardown. |
| DTOs / dataclass body params | Dataclass/TypedDict/pydantic/msgspec body params validated (`422`); no DTO layer. |
| `Router` / `Controller` | **Not yet.** One flat `App`; group by registering routes from helper functions. |
| `background_tasks` / `BackgroundTask` | `app.spawn(coro)`; recurring jobs via `@app.schedule(seconds)` (first run after `seconds`, drifts by job duration). |
| `on_startup` / `on_shutdown` / lifespan | `@app.on_start` only; **no shutdown hook**. |
| Exception handlers dict | `@app.error(ExcType)` decorator; most specific MRO class wins; returning `None` falls through to the default mapping. |
| Middleware classes (CORS, compression, sessions…) | CORS built in (`app.add_cors`); otherwise one function form: `@app.middleware`, `mw(request, next_call)`. |
| `UploadFile` multipart | Declarative `max_size`/`types` when buffered, files via `request.parts()`; manual `MultipartParser` + `UploadGuard` (`darter.files`) when `stream_body=True`. |
| `File` / `Stream` responses | `await darter.send_file(...)` (Range/206); async-generator return or `Response.stream(...)`; `@app.sse` for SSE. |
| Websocket handlers with injected params | Handler is `(request, ws)` only; read `request.path_params`/`request.query`. Pre-accepted handshake; tuple messages; rooms via `ws.join` + `app.broadcast`. |
| Guards | **Not available.** Check auth in middleware or at the top of the handler; raise `darter.Unauthorized`/`Forbidden`. |
| OpenAPI generation | Available: 3.1 + Swagger/ReDoc + security schemes. |
| `app.run` via uvicorn/granian | `app.run(host, port, workers=N)` built in (Rust core when the wheel is present, Python engine otherwise). |

## When NOT to use darter

- **You need a DTO layer, response models, or generated clients** as
  your correctness boundary. Darter validates body-model parameters
  (dataclass/TypedDict/pydantic/msgspec) and generates OpenAPI 3.1, but
  has no DTO/response-model layer.
- **You need the middleware ecosystem** — auth/session, gzip,
  rate-limiting packages. CORS is built in, but Darter is not ASGI, so
  Starlette/FastAPI/Litestar middleware does not plug in.
- **You need route grouping at scale** (`APIRouter`, controllers, mounted
  sub-apps), wildcard/catch-all routes, or regex routes. None exist yet;
  one flat `App` with `{param}` segments is the whole routing model.
- **You need lifespan hooks** (custom teardown code on SIGTERM beyond
  request draining). Graceful drain is built in, but there is no
  `on_shutdown` hook; close pools via DI teardown / process exit.
- **You need durable or cross-worker sessions/state.** Sessions, rooms,
  and app-scope DI are per-process memory; `workers > 1` shards them.
  Anything that must survive a deploy needs your own backend.
- **You need TLS or HTTP/2 termination in-process, or an ASGI deployment**
  behind your existing uvicorn/gunicorn setup. Darter serves HTTP/1.1
  itself; put a proxy in front for TLS.
- **You need a mature, battle-tested framework today.** Darter is v0.1.0
  alpha: several features are partial per engine (see
  [Status](status.md)); and the headline scale numbers are unproven. If
  correctness-under-load matters more than the websocket/SSE/resume
  ergonomics and the Rust fast path, stay on FastAPI/Litestar and revisit.
