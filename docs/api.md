# API reference

## Package exports

`import darter` exports:

`App`, `DI`, `Depends`, `load_config`, `apply_env_overrides`, `validate`,
`ConfigError`, `ProviderError`, `HTTPError`, `BadRequest`, `Unauthorized`,
`Forbidden`, `NotFound`, `MethodNotAllowed`, `PayloadTooLarge`,
`UnsupportedMediaType`, `ServiceUnavailable`, `SSEEvent`, `sse_response`,
`parse_size`, `send_file`, `validate_type`, `Request`, `Response`, `retry`,
`CircuitBreaker`, `Upstream`, `run_blocking`.

## App

```python
darter.App(
    config: str | dict | None = None,
    config_schema: Any = None,
    *,
    max_body: int = 1_048_576,
    log_level: str | None = None,
    io_uring: bool = False,
)
```

| member | description |
|---|---|
| `route(path, methods=("GET",), **opts)` | register a handler for one or more methods; options include `stream_body`, `max_size`, `types`, `name` |
| `get/post/put/patch/delete/head/options(path, **opts)` | method helpers |
| `websocket(path, **opts)` | websocket handler `async def handler(request, ws)` |
| `sse(path, *, retry=None, keepalive=None)` | SSE handler returning an async source |
| `middleware(handler)` | `async def mw(request, call_next)` |
| `error(exc_type)` | register an exception→response handler |
| `provide(type_, factory, scope="app")` | DI provider; scopes are `app`, `request`, `transient` |
| `override(type_, factory)` | replace a provider for this app (tests) |
| `on_start(handler)` | startup hook (sync or async) |
| `schedule(seconds)` | decorator for a periodic job (sync or async) |
| `spawn(coro)` | fire-and-forget background task; errors are logged |
| `broadcast(room, message, *, skip_slow=False)` | send to all websocket members of a room |
| `has_rust_core()` | whether `darter._core` is importable |
| `serve(host="127.0.0.1", port=8000, reuse_port=False)` | async, pure-Python engine; returns the asyncio server |
| `run(host="127.0.0.1", port=8000, workers=1)` | blocking entry point; `workers > 1` runs the SO_REUSEPORT supervisor, otherwise one worker |
| `run_single(host="127.0.0.1", port=8000, engine=None)` | one worker body: SO_REUSEPORT bind, serve, drain on SIGTERM; `engine` is `"rust"` or `"python"` |
| `drain(grace=10.0)` | stop accepting and wait (bounded) for in-flight connections |
| `translate_error(exc)` | sync exception→`Response` mapping |

Attributes: `router`, `providers`, `error_handlers`, `logger`, `shedder`,
`sessions`, `scheduler`, `max_body`, `config`, `load_level`, `io_uring`,
`rooms` (set at serve time).

## Request

Attributes: `method`, `path`, `raw_query`, `version`, `headers` (`Headers`),
`query` (`dict[str, str]`), `cookies` (`dict[str, str]`), `path_params`,
`body` (`bytes` for buffered requests), `client_addr`, `state` (`dict`),
`load_level` (0/1/2), `app`.

Properties: `host`, `content_type`.

Methods: `header(name, default=None)`, `last_event_id()`,
`body_stream()` (async iterator of `bytes`), `text(encoding="utf-8")` (async),
`json()` (async), `form()` (async, urlencoded forms).

## Response

```python
darter.Response(body=b"", status=200, headers=None, content_type=None)
```

Class methods: `Response.json(data, status=200, headers=None)`,
`Response.text(value, status=200, headers=None)`,
`Response.html(value, status=200, headers=None)`,
`Response.redirect(location, status=302)`,
`Response.stream(source, status=200, headers=None, content_type=None)`,
`Response.empty(status=204, headers=None)`.

Methods: `set_cookie(name, value, *, path="/", max_age=None, http_only=True,
secure=False, same_site=None)`, `header(name)`. Attributes: `status`,
`headers` (list of `(name, value)`), `body`, `stream`.

## Headers

`Headers(items=())` is case-insensitive and multi-value: `add(name, value)`,
`get(name, default=None)`, `get_all(name)`, `items()`, `name in headers`,
iteration over names, `len(headers)`.

## Errors

`HTTPError(message=None, *, status=None, headers=None)` with `status` and
`message`. Subclasses: `BadRequest` (400), `Unauthorized` (401), `Forbidden`
(403), `NotFound` (404), `MethodNotAllowed` (405; pass
`headers={"allow": ...}`), `RequestTimeout` (408), `PayloadTooLarge` (413),
`UnsupportedMediaType` (415), `ServiceUnavailable` (503). `HTTPException` is
an alias of `HTTPError`.

## Dependency injection

`darter.DI(type_, *, lazy=False)` is an alias for
`darter.di.Depends(type_, lazy=False)`. Register providers with
`app.provide`; resolve lazily by awaiting the injected proxy. A missing
provider raises `ProviderError`.

## Config

`load_config(path)` loads `.json`, `.toml` or `.yaml`/`.yml`.
`apply_env_overrides(raw, prefix="DARTER")` returns a deep copy with
`PREFIX_A__B` overrides applied. `validate(raw, schema=None)` builds a
dataclass tree or wraps the mapping in `Node` (read-only attribute and
mapping access). Errors raise `ConfigError`.

## SSE

`SSEEvent(data="", event=None, id=None, retry=None)` with `format()`.
`sse_response(request, source, *, retry=None, keepalive=None)` builds the
`text/event-stream` response from an async source of `SSEEvent`, `str` or
`dict` items.

## Files

`parse_size("10MB") -> int`; `validate_type(content_type, filename, rules)
-> bool`; `MultipartParser(boundary, on_part, on_data, on_end)` with
`feed(chunk)` and `finish()`; `UploadGuard(max_size, rules)` with
`check_part_start(...)` and `check_bytes(count)`; `send_file(request, path,
*, filename=None, media_type=None, download=False, chunk_size=262144)`.

## Websocket

`WebSocket(reader, writer, request)`: `accept(subprotocol=None)`,
`reject(status=400, message=...)`, `send(data)`, `send_json(value)`,
`ping(data=b"")`, `receive()` (messages: `("text", str)`,
`("binary", bytes)`, `("pong", bytes)`, `("close", code, reason)`),
`pause()`, `unpause()`, `continue_flow()`, `close(code=1000, reason="")`.
Attributes: `state`, `close_code`, `close_reason`, `max_message`.

`Rooms`: `join(room, ws)`, `leave(room, ws)`, `leave_all(ws)`,
`members(room)`, `broadcast(room, message, *, exclude=None, skip_slow=False)`.
`websocket_accept_key(client_key)` computes the RFC 6455 accept key.

## Runtime

`retry(func, *args, retries=3, backoff=0.1, max_backoff=10.0, jitter=True,
exceptions=(Exception,), **kwargs)`.

`CircuitBreaker(failure_threshold=5, reset_timeout=10.0)` with `state` and
`call(func, *args, **kwargs)`.

`run_blocking(func, *args, **kwargs)`.

`Scheduler(logger)`: `every(seconds, job)`, `start()`, `start_on(loop)`,
`stop()`.

`Shedder(soft_limit=50_000, hard_limit=100_000, queue_ttl=2.0)` with
`level`, `admit()` (async), `release()`.

`Upstream(base_url, *, pool_size=16, connect_timeout=10.0, breaker=None,
retry_options=None)`: `request(method, path, *, body=None, headers=None,
timeout=120.0)` returns `(status, headers, reader_or_None, buffered)`;
`request_stream(method, path, *, body=None, headers=None)` returns
`(status, headers, reader)`.

## Sessions

`SessionEvent(seq, type, data, ts)` with `as_dict()`.
`SessionStore(persist=None)`: `append(session_id, type_, data)`,
`events(session_id, after_seq=0)`, `last_seq(session_id)`,
`trim_before(session_id, seq)`.

`persist(session_id, event)` is called on every append; it is the hook for
durable backends shared across workers.

## Workers

`darter.workers.Supervisor(app, host="127.0.0.1", port=8000, workers=0, *,
engine=None, restart_backoff=1.0, poll_interval=0.1)`:

| member | description |
|---|---|
| `start()` | fork the first generation of SO_REUSEPORT workers and start the monitor |
| `stop(grace=10.0)` | SIGTERM workers (drain in-flight), wait within grace, SIGKILL stragglers |
| `handover(count=None, grace=10.0, settle=0.3)` | start a successor generation sharing the port, then drain the old generation |
| `run_forever()` | run the supervisor in the foreground; SIGTERM/SIGINT drain and exit |
| `all_alive()` | number of live workers |
| `workers` / `crashes` / `generation` | worker slots, crash records and current generation |

`Supervisor` requires a fork-capable POSIX OS with `SO_REUSEPORT`; it joins
the worker processes with `SO_REUSEPORT` so the kernel load-balances accepts.

## Logging

`Logger(name="darter", level=20, sink=None)` with `bind(**fields)`,
`set_level(level)`, `enabled_for(level)`, `log(level, event, **fields)`,
`debug/info/warning/error(event, **fields)`. `level_from_env(default="info")`
reads `DARTER_LOG_LEVEL`.
