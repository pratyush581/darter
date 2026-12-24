---
title: Darter — fast async Python, Rust core
description: >-
  A small, fast, dead-easy async web framework for Python. FastAPI/Litestar
  ergonomics, a Rust core, websockets/SSE/uploads first-class, OpenAPI 3.1,
  honest benchmarks.
hide:
  - toc
---

<div class="darter-hero" markdown>

<img class="darter-hero__logo" src="assets/logo.svg" alt="Darter logo" width="112" height="112">

# Darter

<p class="darter-hero__tagline">
A small, fast, dead-easy async web framework for Python.<br>
FastAPI/Litestar ergonomics, a <strong>Rust core</strong>, and websockets /
SSE / uploads as first-class citizens.
</p>

[Get started in 5 minutes](#5-minute-quickstart){ .md-button .md-button--primary }
[Benchmarks](benchmarks.md){ .md-button }
[Honest status](status.md){ .md-button }

<p class="darter-hero__badges">
Python 3.10–3.13 · MIT · alpha · <a href="https://pypi.org/project/darter/">PyPI</a> · <a href="https://github.com/pratyush581/darter">GitHub</a>
</p>

</div>

Handlers stay plain async Python. Routing, parsing and static routes run in
Rust when the wheel is installed — and everything still works, same API, on
the pure-Python engine when it isn't.

<div class="darter-stats" markdown>
<div class="darter-stat"><span class="darter-stat__num">23.5–25.0k</span><span class="darter-stat__label">req/s hello JSON<br>(Litestar 14.7–15.7k, same box)</span></div>
<div class="darter-stat"><span class="darter-stat__num">22.8–23.8k</span><span class="darter-stat__label">req/s param route<br>(Litestar 11.4–12.5k)</span></div>
<div class="darter-stat"><span class="darter-stat__num">22.4–23.0k</span><span class="darter-stat__label">req/s JSON echo<br>(Litestar 9.2–9.6k)</span></div>
<div class="darter-stat"><span class="darter-stat__num">49,104</span><span class="darter-stat__label">req/s static /healthz<br>(Rust fast path, client-bound floor)</span></div>
</div>

Method, hardware and caveats — including where we still lose:
[Benchmarks](benchmarks.md). Numbers without method are marketing; ours
ship with both.

!!! tip "What this means"
    You write normal Python functions. Darter handles sockets, parsing,
    routing and streaming. If the Rust wheel is missing, nothing breaks —
    it just runs the Python engine instead.

## 5-minute quickstart

=== "uv (recommended)"

    ```bash
    uv add darter
    uv add 'darter[yaml]'     # + YAML config support
    ```

    `uv add` writes the dependency into `pyproject.toml` and locks it in
    `uv.lock`. Pin the alpha range with `uv add 'darter>=0.1,<0.2'`
    (same as `~=0.1.0`). No project yet? `uv init myapp && cd myapp`
    first. Just want it in an existing venv, pip-style:
    `uv pip install darter`.

=== "Poetry"

    ```bash
    poetry add darter
    poetry add 'darter[yaml]' # + YAML config support
    ```

    Or declare it in `pyproject.toml`:
    `darter = { version = "^0.1.0", extras = ["yaml"] }` under
    `[tool.poetry.dependencies]`, then `poetry install`.

=== "pip"

    ```bash
    pip install darter
    pip install 'darter[yaml]'  # + YAML config support
    ```

    Or declare it PEP 621-style in `pyproject.toml` —
    `dependencies = ["darter>=0.1,<0.2"]` under `[project]` — and
    `pip install .` (this is also the form uv reads).

    Python ≥3.10. Runtime deps: `msgspec`, `tomli` on 3.10. Wheels for
    Linux x86_64/aarch64, macOS arm64, Windows x86_64. On Alpine/musl
    the manylinux Rust wheel cannot load and Darter falls back to the
    pure-Python engine — check `app.has_rust_core()`; Debian slim images
    get the Rust core.

=== "Write it"

    ```python
    from dataclasses import dataclass

    import darter

    app = darter.App()
    app.health_route()  # GET /healthz, served by the Rust fast path


    @dataclass
    class CreateUser:          # payload class — validated, 422 on bad input
        name: str
        age: int


    @dataclass
    class UserOut:             # response class — serialized + documented
        id: int
        name: str


    @app.post("/users")
    async def create_user(payload: CreateUser) -> UserOut:
        return UserOut(id=1, name=payload.name)


    @app.get("/users/{user_id}")
    async def get_user(user_id: int, limit: int = 10) -> UserOut:
        return UserOut(id=user_id, name="Ada")


    app.run("127.0.0.1", 8000)
    ```

    Payload/response classes can be `dataclass`, `TypedDict`, pydantic
    models, or msgspec `Struct` (fastest). The class *is* the schema:
    validation, OpenAPI `requestBody`/response, and serialization all
    come from the type hint — like FastAPI's `response_model`, without
    the extra argument.

=== "Run it"

    ```bash
    uv run app.py            # or: poetry run python app.py / python app.py
    curl localhost:8000/users/42?limit=5
    # {"id": 42, "name": "Ada"}
    curl -X POST localhost:8000/users -d '{"name": "Ada", "age": 36}'
    # {"id": 1, "name": "Ada"}
    curl -X POST localhost:8000/users -d '{"name": "Ada"}'
    # 422 — age is required, handler never runs
    curl localhost:8000/healthz
    # {"status": "ok"}
    curl localhost:8000/docs        # Swagger UI; schema at /openapi.json
    ```

That's the whole model: `{user_id}` in the path becomes the argument,
converted by its type hint; `limit` comes from the query string; a typed
payload class is validated for you; returning a response class (or a
`dict`) sends JSON. Raw `request` exists for advanced cases — headers,
cookies, streaming — see [Routes](tutorial/routes.md#advanced-the-raw-request).

## How do I…?

Every feature in one table: [How do I…? (feature map)](how-do-i.md). The most-asked:

| Question | Page |
|---|---|
| Run it in production / Docker? | [Docker](docker.md) + [Battle-ready checklist](tutorial/battle-ready.md#checklist) |
| Configure dev vs prod, keep secrets out of git? | [Config & environments](tutorial/config.md) |
| Protect a route with a token? | [Battle-ready: protecting a route](tutorial/battle-ready.md#protecting-a-route-end-to-end) |
| Upload a big file / show progress / limit types? | [Uploads & downloads](tutorial/uploads-downloads.md) |
| Pause a websocket for user approval? | [`ws.gate`](tutorial/websockets.md#pause-for-user-approval-wsgate) (flow control is [`ws.pause()`](tutorial/websockets.md#flow-control-pause-and-unpause)) |
| Run a background job / retry a flaky API? | [Background jobs & resilience](tutorial/background-jobs.md) |
| Resume a dropped chat/stream? | [Websocket resume](tutorial/websockets.md#resume-after-a-drop-the-session-log) / [SSE Last-Event-ID](tutorial/sse.md#resume-with-last-event-id) |
| Debug with logs / follow one request? | [Logging](tutorial/logging.md) |
| Accept/return a typed class? | Model parameter + `-> UserOut` — [Depends & validation](tutorial/depends-validation.md#body-model-validation) |
| Migrate from FastAPI / Litestar? | [FAQ & migration](faq.md) |

## Pick your path

<div class="grid cards" markdown>

-   :material-rocket-launch: **New here**

    ---

    [Routes & parameters](tutorial/routes.md), then follow the tutorial
    in order — DI, config, OpenAPI, logging, testing.

-   :material-swap-horizontal: **Coming from FastAPI / Litestar**

    ---

    [FAQ & migration](faq.md) — mapping tables, what's equivalent,
    what's honestly missing.

-   :material-shield-check: **Shipping to production**

    ---

    [Battle-ready](tutorial/battle-ready.md) — CORS, security schemes,
    problem details, readiness, timeouts, graceful shutdown, prefix
    mounting.

-   :material-chat-processing: **Chat / agents / streaming**

    ---

    [Websockets](tutorial/websockets.md) flow control + rooms,
    [SSE](tutorial/sse.md) with resume, declarative
    [upload limits](tutorial/uploads-downloads.md).

-   :material-speedometer: **Chasing performance**

    ---

    [Static fast path](tutorial/static-fast-path.md),
    [Workers & scaling](tutorial/workers-scaling.md),
    [Benchmarks](benchmarks.md) with method attached.

-   :material-robot: **Coding agent**

    ---

    [`llms.txt`](llms.txt) for the compact API,
    [`llms-full.txt`](llms-full.txt) for everything in one file.

</div>

## Why Darter?

- **Rust where it counts, Python where it matters.** Parsing, routing and
  static routes never touch Python. Your handlers are ordinary async Python.
- **Long-lived connections are the point.** Websocket `pause()`/`unpause()`
  flow control, `ws.gate()` approval pauses, rooms, SSE with resume —
  built for chat/agent workloads, not bolted on.
- **Dead-easy by design.** Declarative upload limits, type-hint DI,
  `Depends()` with teardown, config files with env-wise variants and env
  overrides, structured logging with request context. If it needs a
  paragraph to explain, it's wrong.
- **Battle-ready defaults.** CORS, OpenAPI security schemes, RFC 7807
  problem details, `/healthz` vs `/readyz`, request timeouts, body limits,
  graceful drain — see [battle-ready](tutorial/battle-ready.md).
- **Honest numbers.** [Benchmarks](benchmarks.md) publish method, hardware
  and caveats — including where we still lose (Litestar's p99, TLS/HTTP2,
  maturity).

!!! warning "Honest limits (v0.1, alpha)"
    OpenAPI 3.1 + Swagger UI at `/docs` and body-model validation are built
    in; no TLS/HTTP2 yet. Sessions are in-memory per worker. If you need
    those today, FastAPI or Litestar is the right call — see
    [FAQ](faq.md#when-not-to-use-darter) and the full
    [status ledger](status.md).

## The one-paragraph architecture

```mermaid
flowchart LR
    C[Client] --> R[Rust core<br/>parse · route · static fast path]
    R -->|static/health route| C
    R -->|route_id + params| P[Python handler<br/>async, your code]
    P --> R
    R -.->|no wheel installed| F[Pure-Python engine<br/>same API]
```

Details: [Concepts & architecture](concepts.md).
