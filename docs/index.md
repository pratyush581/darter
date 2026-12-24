# Darter

**A small, fast, dead-easy async web framework for Python.** FastAPI/Litestar
ergonomics, a Rust core, and websockets / SSE / uploads as first-class
citizens. Handlers stay plain async Python; routing, parsing and static
routes run in Rust when the wheel is installed — and everything still works,
same API, on the pure-Python engine when it isn't.

!!! tip "What this means"
    You write normal Python functions. Darter handles sockets, parsing,
    routing and streaming. If the Rust wheel is missing, nothing breaks —
    it just runs the Python engine instead.

## 5-minute quickstart

=== "Install"

    ```bash
    pip install darter            # when published; today: pip install -e .
    pip install "darter[yaml]"    # + YAML config support
    ```

    Python ≥3.10. Zero runtime dependencies on ≥3.11.

=== "Write it"

    ```python
    import darter

    app = darter.App()
    app.health_route()  # GET /healthz, served by the Rust fast path

    @app.get("/users/{user_id}")
    async def get_user(user_id: int, limit: int = 10):
        return {"user_id": user_id, "limit": limit}

    @app.post("/echo")
    async def echo(request):
        return {"got": await request.json()}

    app.run("127.0.0.1", 8000)
    ```

=== "Run it"

    ```bash
    python app.py
    curl localhost:8000/users/42?limit=5
    # {"user_id": 42, "limit": 5}
    curl -X POST localhost:8000/echo -d '{"hi": 1}'
    # {"got": {"hi": 1}}
    curl localhost:8000/healthz
    # {"status": "ok"}
    ```

That's the whole model: `{user_id}` in the path becomes the argument,
converted by its type hint; `limit` comes from the query string; returning
a `dict` sends JSON. No classes to subclass, no request/response plumbing.

## Pick your path

| You are… | Start here |
|---|---|
| New to web frameworks | [Routes & parameters](tutorial/routes.md), then follow the tutorial in order |
| Coming from FastAPI/Litestar | [FAQ & migration](faq.md) — mapping tables, what's missing |
| Building chat / agents / streaming | [Websockets](tutorial/websockets.md) + [SSE](tutorial/sse.md) |
| Chasing performance | [Static fast path](tutorial/static-fast-path.md), [Workers & scaling](tutorial/workers-scaling.md), [Benchmarks](benchmarks.md) |
| A coding agent | [`llms.txt`](llms.txt) for the compact API, [`llms-full.txt`](llms-full.txt) for everything in one file |
| Evaluating honestly | [Status](status.md) — shipped vs planned, with evidence |

## Why Darter?

- **Rust where it counts, Python where it matters.** Parsing, routing and
  static routes never touch Python. Your handlers are ordinary async Python.
- **Long-lived connections are the point.** Websocket `pause()`/`unpause()`
  flow control, rooms, SSE with resume — built for chat/agent workloads,
  not bolted on.
- **Dead-easy by design.** Declarative upload limits, type-hint DI, config
  files with env overrides. If it needs a paragraph to explain, it's wrong.
- **Honest numbers.** [Benchmarks](benchmarks.md) publish method, hardware
  and caveats — including where we still lose (Litestar's p99, TLS/HTTP2, maturity).

!!! warning "Honest limits (v0.1, alpha)"
    OpenAPI 3.1 + Swagger UI at `/docs` and body-model validation are built in; no TLS/HTTP2 yet.
    Sessions are in-memory per worker. If you need those today, FastAPI or
    Litestar is the right call — see [FAQ](faq.md#when-not-to-use-darter).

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
